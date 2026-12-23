from __future__ import annotations

from dataclasses import replace
import csv
from decimal import Decimal, InvalidOperation
from .safeguards import POLICY, guard, unique_fields
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
from xml.etree import ElementTree

from .contracts import Invoice, LineItem, ParseError, cents, date_text, invoice_number, quantity


MAX_DOCUMENT_BYTES = 2_000_000
MONEY = r"\$[0-9O][0-9O,]*(?:\.[0-9O]{1,2})?"
LINE_PATTERNS = (
    re.compile(rf"^\s*(.+?)\s+qty:?\s*(-?\d+)\s+(?:unit price:\s*|@\s*)({MONEY})(?:\s+ea)?\s*$", re.I),
    re.compile(rf"^\s*-\s*(.+?)\s+x(-?\d+)\s+({MONEY})(?:\s+each)?\s*$", re.I),
    re.compile(rf"^\s*(.+?)\s{{2,}}(-?\d+)\s+({MONEY})\s+({MONEY})(?:\s+.*)?$", re.I),
)


def read_document(path: Path) -> tuple[bytes, str]:
    with path.open("rb") as stream:
        raw = stream.read(MAX_DOCUMENT_BYTES + 1)
    if not raw or len(raw) > MAX_DOCUMENT_BYTES:
        raise ParseError("Empty document or document above the size limit")
    return raw, hashlib.sha256(raw).hexdigest()


def run_local(args, data: bytes, limit: int = MAX_DOCUMENT_BYTES) -> bytes:
    env = {k: os.environ[k] for k in ("PATH", "TESSDATA_PREFIX") if k in os.environ}
    env["LC_ALL"] = "C"
    result = subprocess.run(args, input=data, capture_output=True, timeout=20, check=True, env=env)
    if len(result.stdout) > limit:
        raise ParseError("Extracted content exceeds the size limit")
    return result.stdout


def raster(data: bytes, page: int = 1) -> bytes:
    return run_local(["pdftoppm", "-f", str(page), "-l", str(page), "-scale-to", "2400",
                      "-singlefile", "-png", "-"], data, 16 << 20)


def recognize(image: bytes) -> bytes:
    return run_local(["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "4",
                      "-c", "preserve_interword_spaces=1"], image)


def source_text(path: Path, raw: bytes) -> tuple[str, bool]:
    if path.suffix.lower() != ".pdf":
        return raw.decode("utf-8-sig"), False
    pages = run_local(["pdftotext", "-layout", "-", "-"], raw).removesuffix(b"\f").split(b"\f")
    if len(pages) > 4:
        raise ParseError("PDF exceeds four-page review limit")
    scanned = False
    for index, page in enumerate(pages):
        if not page.strip():
            if len(pages) > 4:
                raise ParseError("Scan exceeds four-page review limit")
            pages[index] = recognize(raster(raw, index + 1))
            scanned = True
    merged = b"\n".join(pages)
    if len(merged) > MAX_DOCUMENT_BYTES:
        raise ParseError("Extracted text exceeds the size limit")
    return merged.decode(), scanned


def parse(path: Path, raw: bytes) -> Invoice:
    try:
        suffix = path.suffix.casefold()
        if suffix == ".pdf":
            text, scanned = source_text(path, raw)
            invoice = parse_text(text)
            if scanned:
                return replace(invoice, source_warnings=invoice.source_warnings + (
                    "Image-only source. Confirm fields against the scan",))
            if len(run_local(["pdfimages", "-list", "-"], raw).splitlines()) > 2:
                return replace(invoice, source_warnings=invoice.source_warnings + (POLICY["mixed"],))
            return invoice
        text = raw.decode("utf-8-sig")
        if suffix == ".txt":
            return parse_text(text)
        if suffix == ".json":
            return parse_json(text)
        if suffix == ".csv":
            return parse_csv(text)
        if suffix == ".xml":
            return parse_xml(text)
        raise ParseError(f"Unsupported document format: {suffix}")
    except ParseError:
        raise
    except (KeyError, TypeError, AttributeError, IndexError, ValueError, RecursionError, InvalidOperation, OverflowError,
            csv.Error, ElementTree.ParseError, subprocess.SubprocessError, FileNotFoundError) as exc:
        raise ParseError(f"Could not extract this {path.suffix or 'input'} document ({type(exc).__name__})") from exc


def parse_json(text: str) -> Invoice:
    doc = json.loads(text, parse_float=Decimal, object_pairs_hook=unique_fields)
    known = {"invoice_number", "vendor", "date", "due_date", "currency", "line_items", "total",
             "subtotal", "tax_amount", "tax_rate", "shipping", "revision", "notes", "payment_terms", "purchase_order"}
    if not isinstance(doc, dict) or doc.keys() - known or not isinstance(doc["line_items"], list):
        raise ParseError("Unknown JSON fields or invoice structure. Verify source.")
    for key in ("subtotal", "tax_rate", "tax_amount", "shipping", "revision"):
        if key in doc and doc[key] is None:
            raise ParseError("Null financial or revision field")
    for key in ("revision", "notes", "payment_terms", "purchase_order"):
        if key in doc and not isinstance(doc[key], str):
            raise ParseError("Malformed reference or note")
    address = ""
    vendor = doc.get("vendor")
    if isinstance(vendor, dict):
        if vendor.keys() - {"name", "address"}:
            raise ParseError("Unsupported supplier fields")
        address = vendor.get("address")
        if address is not None and not isinstance(address, str):
            raise ParseError("Malformed supplier address")
        vendor = vendor.get("name")
    if not isinstance(vendor, str) or not isinstance(doc.get("invoice_number"), str):
        raise ParseError("Malformed supplier or invoice number")
    lines = []
    for item in doc["line_items"]:
        if not isinstance(item, dict) or not isinstance(item.get("item"), str) or (
            item.keys() - {"item", "quantity", "unit_price", "amount", "note"}
        ) or ("amount" in item and item["amount"] is None):
            raise ParseError("Missing or malformed line item")
        total = item.get("amount")
        lines.append(LineItem(
            item["item"], quantity(item["quantity"]), cents(item["unit_price"]),
            cents(total) if total is not None else None,
        ))
    subtotal = doc.get("subtotal")
    inv = Invoice(
        number=invoice_number(doc.get("invoice_number")), vendor=str(vendor or "").strip(),
        due_date=date_text(doc.get("due_date")), currency=str(doc.get("currency") or "").upper(),
        lines=tuple(lines), total_cents=cents(doc["total"]),
        subtotal_cents=cents(subtotal) if subtotal is not None else None,
        tax_cents=cents(doc.get("tax_amount", 0)), shipping_cents=cents(doc.get("shipping", 0)),
        revision=doc.get("revision", ""), purchase_order=doc.get("purchase_order", ""),
    )


    return guard(inv, json.dumps(doc, default=str, ensure_ascii=False), doc.get("date"), doc.get("tax_rate"), address)


def parse_csv(text: str) -> Invoice:
    rows = list(csv.reader(io.StringIO(text)))
    if rows[0] == ["field", "value"]:
        fields: dict[str, str] = {}
        lines = []
        for name, value in rows[1:]:
            if name in fields or name != name.strip().lower():
                raise ParseError("Duplicate CSV field")
            if name == "item":
                fields["item"] = value
            elif name == "unit_price":
                lines.append(LineItem(fields.pop("item"), quantity(fields.pop("quantity")), cents(value)))
            else:
                fields[name] = value
        if "item" in fields or "quantity" in fields:
            raise ParseError("Unfinished CSV line item")
    else:
        expected = ["Invoice Number", "Vendor", "Date", "Due Date", "Item", "Qty", "Unit Price", "Line Total"]
        if rows[0] != expected:
            raise ParseError("Unrecognized CSV columns")
        first = rows[1]
        fields = {"invoice_number": first[0], "vendor": first[1], "date": first[2], "due_date": first[3]}
        lines = []
        for row in rows[1:]:
            if not row:
                continue
            if len(row) != 8:
                raise ParseError("Incomplete CSV row")
            if row[0]:
                if row[:4] != first[:4]:
                    raise ParseError("CSV contains multiple invoice headers")
                lines.append(LineItem(row[4], quantity(row[5]), cents(row[6]), cents(row[7])))
            else:
                name = row[6].split(maxsplit=1)[0].strip(":").casefold()
                if name in fields or name not in {"subtotal", "total", "tax", "shipping"} or any(row[:6]):
                    raise ParseError("Unknown or duplicate summary field")
                fields[name] = row[7]
    if fields.keys() - {"invoice_number", "vendor", "date", "due_date", "subtotal", "tax", "shipping", "total", "payment_terms", "currency", "purchase_order"}:
        raise ParseError("Unrecognized CSV field")
    inv = Invoice(
        purchase_order=fields.get("purchase_order", ""),
        number=invoice_number(fields.get("invoice_number")), vendor=fields.get("vendor", "").strip(),
        due_date=date_text(fields.get("due_date")), currency=fields.get("currency", "USD").upper(), lines=tuple(lines),
        total_cents=cents(fields["total"]), subtotal_cents=cents(fields["subtotal"]),
        tax_cents=cents(fields.get("tax", 0)), shipping_cents=cents(fields.get("shipping", 0)),
    )


    return guard(inv, text, fields.get("date"))


def parse_xml(text: str) -> Invoice:
    if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", text, re.I):
        raise ParseError("External or custom XML definitions are unsupported")
    doc = ElementTree.fromstring(text)
    for parent in doc.iter():
        allowed = POLICY["xml"].get(parent.tag, [])
        names = [node.tag for node in parent]
        if (parent.attrib or any(name not in allowed for name in names)
                or (allowed and (parent.text or "").strip()) or (parent.tail or "").strip()):
            raise ParseError("Unsupported XML field, attribute or mixed content")
        if not allowed and not (parent.text or "").strip():
            raise ParseError("Empty XML invoice field")
        if parent.tag != "line_items" and len(set(names)) != len(names):
            raise ParseError("Duplicate XML field")
    if doc.tag != "invoice":
        raise ParseError("Unknown XML invoice schema")
    lines = tuple(
        LineItem(item.findtext("name", ""), quantity(item.findtext("quantity")), cents(item.findtext("unit_price")),
                 cents(item.findtext("amount")) if item.find("amount") is not None else None)
        for item in doc.findall("./line_items/item")
    )
    inv = Invoice(
        number=invoice_number(doc.findtext("header/invoice_number")), vendor=doc.findtext("header/vendor", "").strip(),
        due_date=date_text(doc.findtext("header/due_date")), currency=doc.findtext("header/currency", "").upper(),
        lines=lines, total_cents=cents(doc.findtext("totals/total")),
        subtotal_cents=cents(doc.findtext("totals/subtotal")), tax_cents=cents(doc.findtext("totals/tax_amount", "0")), shipping_cents=cents(doc.findtext("totals/shipping", "0")),
        revision=doc.findtext("header/revision", ""), purchase_order=doc.findtext("header/purchase_order", ""),
    )


    return guard(inv, "\n".join(doc.itertext()), doc.findtext("header/date"), doc.findtext("totals/tax_rate"))


def first_match(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.I | re.M)
    return match[1].strip() if match else ""


def parse_text(text: str) -> Invoice:
    vendor = first_match(r"^\s*(?:vendor|vndr|supplier|from):[ \t]*(.+)$", text)
    vendor_label = first_match(r"^\s*(?:vendor|vndr|supplier):[ \t]*(.+?)(?=[ \t]{2,}due:|$)", text)
    number = first_match(r"^\s*(?:invoice(?: +number)?|inv +no|inv *#)\s*[:#]?[ \t]*(INV[ -]?\d+|\d+)(?:[ \t]{2,}Date:[^\r\n]+)?[ \t]*\r?$", text)
    due = first_match(r"\b(?:due +date|due +dt|due):[ \t]*([^\r\n]+)", text)
    totals = re.findall(rf"^[ \t]*(?:(?:corrected|amended|revised) +)?(?:grand +total|total(?: +amount)?|amt|balance +payable|amount +due|amount +payable):[ \t]*({MONEY})", text, re.I | re.M)
    total = totals[0] if totals else ""
    currencies = re.findall(r"^[ \t]*(?:currency(?: code)?|invoice currency)[ \t]*:[ \t]*([A-Z]{3})\b", text.upper(), re.I | re.M)
    subtotal = first_match(rf"^\s*subtotal:[ \t]*({MONEY})", text)
    tax = first_match(rf"^\s*(?:sales +)?tax(?:\s*\([0-9.]+%\))?:[ \t]*({MONEY})", text)
    shipping = first_match(rf"^\s*shipping:[ \t]*({MONEY})", text)
    warnings = set()
    items = []

    def money(value: str) -> int:
        if "O" in value.upper():
            warnings.add(f"Possible OCR substitution in money field {value!r}")
        return cents(value.upper().replace("O", "0"))

    for row in text.splitlines():
        if re.match(r"\s*(subtotal|tax|sales tax|shipping|total|grand total)\b", row, re.I):
            continue
        for pattern in LINE_PATTERNS:
            match = pattern.match(row)
            if match:
                item, qty, unit, *reported = match.groups()
                items.append(LineItem(
                    item.strip(), quantity(qty), money(unit), money(reported[0]) if reported else None,
                ))
                break
    if len(set(currencies)) > 1:
        warnings.add("Conflicting currency declarations")
    if len({money(value) for value in totals}) > 1:
        warnings.add("Conflicting totals. Verify the effective revision with the issuer")
    if not total:
        raise ParseError("Declared invoice total was not found")
    inv = Invoice(
        number=invoice_number(number), vendor=vendor_label or vendor, due_date=date_text(due),
        currency=currencies[0] if currencies else "USD", lines=tuple(items), total_cents=money(total),
        subtotal_cents=money(subtotal) if subtotal else None, tax_cents=money(tax) if tax else 0,
        shipping_cents=money(shipping) if shipping else 0, source_warnings=tuple(sorted(warnings)),
    )
    return guard(inv, text, text=True)
