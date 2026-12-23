"""Source checks independent of provider availability and model judgments."""
from dataclasses import replace
from decimal import Decimal
import json
import re

from .contracts import ParseError, date_text, is_dated, vendor_key
from .purchasing import ALIASES, SHARED

POLICY = json.loads((SHARED / "source_policy.json").read_text())
VOID = re.compile(POLICY["cancelled"])
UNCHANGED = re.compile(POLICY["unchanged"])
PRESSURE = re.compile(POLICY["sensitive"])
ORDER = re.compile(POLICY["reference"])
ORDER_LABEL = re.compile(POLICY["order_label"])
ORDER_VALUE = re.compile(POLICY["order_value"])
SUMMARY = re.compile(POLICY["money_summary"])
AMBIGUOUS = re.compile(POLICY["ambiguous"])
CURRENCY = re.compile(r"(?i)^(?:currency(?: code)?|invoice currency)[ \t]*:[ \t]*[A-Z]{3}$")
TAX = re.compile(r"(?i)\btax\s*\(([0-9.]+)%\)")
DATE = re.compile(r"(?im)^[ \t]*(?:date|dt|issue date|invoice date):[ \t]*([^\n\r]+)")


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result or key != key.strip().lower():
            raise ParseError("Duplicate or noncanonical JSON field. Verify the original.")
        result[key] = value
    return result


def guard(inv, source, issued="", rate=None, address="", *, text=False):
    warnings = list(inv.source_warnings)
    if len(inv.lines) > 1000:
        raise ParseError("Too many invoice lines")
    if VOID.search(source):
        warnings.append(POLICY["voided"])
    if PRESSURE.search(UNCHANGED.sub("", source.replace("_", " "))):
        warnings.append(POLICY["pressure"])
    references = set(ORDER.findall(source))
    labels = [inv.purchase_order] if inv.purchase_order else []
    if text:
        labels += [m[1] for row in source.splitlines() if (m := ORDER_LABEL.match(row))]
    for value in labels:
        if match := ORDER_VALUE.fullmatch(value.strip()):
            references.add(match[1])
        else:
            warnings.append(POLICY["references"])
    if len(references) > 1:
        warnings.append(POLICY["references"])
    if references:
        inv = replace(inv, purchase_order="PO-" + sorted(references)[0])
    vendor = vendor_key(inv.vendor)
    if address and POLICY["addresses"].get(ALIASES.get(vendor, vendor)) != address:
        warnings.append(POLICY["branch"])
    if text:
        issued = (DATE.findall(source) or [""])[0]
        issued = re.sub(r"(?<=-)[0-9O]{4}$", lambda m: m[0].replace("O", "0"), issued.strip())
        for label in (r"vendor|supplier|vndr", r"due|due date|due dt", r"subtotal", r"shipping",
                      r"(?:sales )?tax(?:\s*\([^)]*\))?", r"date|dt|issue date|invoice date",
                      r"invoice(?: number)?|inv no|inv #"):
            if len(re.findall(rf"(?im)^[ \t]*(?:{label})[ \t]*[:#]", source)) > 1:
                warnings.append(POLICY["repeated"])
                break
        from .ingest import LINE_PATTERNS
        for line in source.splitlines():
            if AMBIGUOUS.match(line) and not CURRENCY.fullmatch(line.strip()):
                warnings.append(POLICY["unclear"])
            if "$" in line and not SUMMARY.fullmatch(line.strip()):
                if not any(p.fullmatch(line) for p in LINE_PATTERNS) or line.count("$") > 2:
                    warnings.append(POLICY["partial"])
            elif re.match(r"(?i)^\s*(?:subtotal|shipping|total|grand total|(?:sales )?tax|amt|amount due)\b", line):
                if ":" in line and not SUMMARY.fullmatch(line.strip()):
                    warnings.append(POLICY["partial"])
    if issued:
        when = date_text(issued)
        if not is_dated(when) or when > inv.due_date:
            warnings.append(POLICY["dates"])
    if inv.shipping_cents < 0 or inv.tax_cents < 0:
        warnings.append(POLICY["charges"])
    if rate is None and (match := TAX.search(source)):
        rate = str(Decimal(match[1]) / 100)
    if rate is not None:
        if not re.fullmatch(r"(?:0|1)(?:\.[0-9]{1,6})?", str(rate)) or Decimal(rate) > 1:
            raise ParseError("Invalid tax rate")
        base = sum(line.quantity * line.unit_cents for line in inv.lines)
        expected = (base * int(Decimal(rate) * 1_000_000) + 500_000) // 1_000_000
        if expected != inv.tax_cents:
            warnings.append(POLICY["tax"])
    return replace(inv, source_warnings=tuple(dict.fromkeys(warnings)))
