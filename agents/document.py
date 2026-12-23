"""Verify Grok's literal invoice fields against the original text in both hosts."""
from dataclasses import asdict, replace
from pathlib import Path
import json
import re
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from invoice_demo.contracts import (Invoice, LineItem, ParseError, cents, date_text, invoice_number,
                                    is_dated, quantity)
from invoice_demo.safeguards import guard, unique_fields

TOOLKIT = json.loads((Path(__file__).resolve().parents[1] / "go-native/toolkit.json").read_bytes())


# A standalone price condition is not a charge on this invoice. Only exempt
# the exact clause, so a second amount or balance on the same line still counts.
_USD = r"(?:\$[ \t]*|\bUSD[ \t]+)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?"
_PRICE = re.compile(_USD, re.I)
_CONDITION = re.compile(
    rf"(?:free shipping (?:on orders )?(?:over|above|of at least) {_USD}"
    rf"|(?:a )?{_USD} late fee (?:applies |will apply )?"
    r"(?:if (?:paid|received) (?:late|after (?:the )?due date)|after (?:the )?due date))\.?", re.I)
_FEE = re.compile(r"\blate fee\b", re.I)


def check_amounts(source, amounts):
    for row in source.splitlines():
        if _CONDITION.fullmatch(" ".join(row.split())):
            continue
        for match in _PRICE.finditer(row):
            # Reject partial matches, e.g. $25.001, $1,20 or $5k.
            if re.match(r"(?:[.,]\d|\w)", row[match.end():]):
                raise ParseError("Check amount formatting")
            value = cents(match[1] + "." + (match[2] or "00"))
            if value not in amounts or _FEE.search(row):
                raise ParseError("Unaccounted monetary amount. Check the source for competing totals")


def check_shape(obj, spec):
    """Check nested content as well as the strict schema sent to the provider."""
    if spec["type"] == "object":
        keys = spec["properties"]
        if not isinstance(obj, dict) or obj.keys() != keys.keys():
            raise ParseError("Expected exact source fields")
        for name, sub in keys.items():
            check_shape(obj[name], sub)
    elif spec["type"] == "array":
        if not isinstance(obj, list) or len(obj) > 1000:
            raise ParseError("Invalid line items")
        for row in obj:
            check_shape(row, spec["items"])
    elif spec["type"] == "integer":
        if type(obj) is not int:
            raise ParseError("Expected an integer line number")
    elif not isinstance(obj, str) or len(obj) > 500 or ("enum" in spec and obj not in spec["enum"]):
        raise ParseError("Invalid extracted field")


def reconstruct(source, fields, scanned=False):
    check_shape(fields, TOOLKIT["document"]["parameters"])
    if fields["action"] != "extract" or not fields["lines"]:
        raise ParseError("Unresolved document")
    rows = source.split("\n")

    def literal(key, value, n=None):
        value = value.strip()
        row = source if n is None else rows[n-1] if 1 <= n <= len(rows) else ""
        if not value or not re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", row, re.I):
            raise ParseError(f"Missing source support for {key} on line {n or 'unknown'}")
        return value

    def money(value, key, n=None):
        text = literal(key, value, n)
        # Keep the exact citation, then normalize a printed currency prefix.
        number = re.sub(r"^(?:USD[ \t]+|\$[ \t]*)", "", text, flags=re.I)
        if not re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?", number):
            raise ParseError(f"Check {key} formatting")
        if re.search(r"(?<!\w)-\s*(?:USD\s*|\$\s*)?" + re.escape(number) + r"(?!\d)", source, re.I):
            raise ParseError("Negative amount requires review")
        return cents(number)

    vendor = literal("vendor", fields["vendor"], fields["vendor_line"])
    number = invoice_number(literal("invoice number", fields["invoice_number"], fields["number_line"]))
    due = date_text(literal("due date", fields["due_date"], fields["due_line"]))
    if not is_dated(due):
        raise ParseError("Check the due date format")
    currency = fields["currency"].upper()
    if currency in ("$", "USD") and "$" in source:
        currency = "USD"
    else:
        currency = literal("currency", currency)
    tags = set(re.findall(r"\b(?:USD|EUR|CAD|GBP|AUD|JPY|CHF|CNY|NZD|INR)\b", source.upper()))
    if tags - {currency} or (any(c in source for c in "€£¥") and currency == "USD"):
        raise ParseError("Conflicting currency evidence")
    items = []
    amounts = []
    for line in fields["lines"]:
        n = line["source_line"]
        name = literal("product", line["item"], n)
        units = quantity(literal("quantity", line["quantity"], n))
        if re.search(r"(?<!\w)-\s*" + re.escape(line["quantity"]) + r"(?!\w)", rows[n-1]):
            raise ParseError(f"Negative quantity on line {n}")
        unit = money(line["unit_price"], "unit price", n)
        amount = money(line["line_amount"], "extension", n) if line["line_amount"] else None
        if units <= 0 or (amount is not None and amount != unit * units):
            raise ParseError(f"Check quantity × unit price on line {n} against the printed amount")
        items.append(LineItem(name, units, unit, amount))
        amounts.extend([unit, units * unit])
    total = money(fields["total"], "payable total", fields["total_line"])
    tax = money(fields["tax"], "tax") if fields["tax"] else 0
    freight = money(fields["shipping"], "shipping") if fields["shipping"] else 0
    base = sum(i.unit_cents * i.quantity for i in items)
    if base + tax + freight != total:
        raise ParseError(f"Recheck lines, tax and freight. Their sum is {base + tax + freight} cents, printed total {total}")
    # A model cannot silently discard a conflicting dollar amount or another balance.
    amounts.extend([base, tax, freight, total])
    check_amounts(source, amounts)
    for token in re.findall(r"(?i)\b(?:total(?: due)?|balance(?: due)?|amount due)\s*(?:is|:|=)?\s*(?:USD\s*|\$)?([0-9][0-9,]*(?:\.\d{1,2})?)", source):
        if cents(token) != total:
            raise ParseError("Conflicting payable totals")
    order = literal("purchase order", fields["purchase_order"]) if fields["purchase_order"] else ""
    inv = Invoice(number, vendor, due, currency, tuple(items), total, tax_cents=tax,
                  shipping_cents=freight, purchase_order=order)
    inv = guard(inv, source)
    if scanned:
        inv = replace(inv, source_warnings=inv.source_warnings + ("Confirm the image-only original",))
    return inv


def verify(source, fields, scanned=False):
    try:
        return {"invoice": asdict(reconstruct(source, fields, scanned)), "feedback": ""}
    except (ParseError, ValueError, OverflowError) as exc:
        return {"invoice": None, "feedback": str(exc)}


if __name__ == "__main__":
    print(json.dumps(verify(**json.load(sys.stdin, object_pairs_hook=unique_fields))))
