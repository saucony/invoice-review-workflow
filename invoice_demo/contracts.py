from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import re


class ParseError(ValueError):
    """The source could not be interpreted without guessing."""


@dataclass(frozen=True)
class LineItem:
    name: str
    quantity: int
    unit_cents: int
    reported_cents: int | None = None


@dataclass(frozen=True)
class Invoice:
    number: str
    vendor: str
    due_date: str
    currency: str
    lines: tuple[LineItem, ...]
    total_cents: int
    subtotal_cents: int | None = None
    tax_cents: int = 0
    shipping_cents: int = 0
    revision: str = ""
    source_warnings: tuple[str, ...] = ()
    purchase_order: str = ""
    vendor_address: str = ""


@dataclass(frozen=True)
class Finding:
    code: str
    detail: str
    level: str = "block"


def cents(value: object) -> int:
    raw = str(value).strip()
    if not re.fullmatch(r"\$?-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?", raw):
        raise ParseError(f"Invalid money value: {value!r}")
    raw = raw.removeprefix("$").replace(",", "")
    try:
        amount = Decimal(raw) * 100
        if not amount.is_finite() or amount != amount.to_integral_value():
            raise ParseError(f"Invalid money value: {value!r}")
        if abs(amount) > 10**12:
            raise ParseError("Money exceeds demo bounds")
        return int(amount)
    except InvalidOperation as exc:
        raise ParseError(f"Invalid money value: {value!r}") from exc


def quantity(value: object) -> int:
    raw = str(value).strip()
    if not re.fullmatch(r"-?[0-9]{1,8}", raw):
        raise ParseError(f"Expected an integer quantity: {value!r}")
    return int(raw)


def date_text(value: object) -> str:
    if value is None or not str(value).strip():
        return ""
    raw = str(value).strip()
    for pattern in ("%Y-%m-%d", "%m/%d/%Y", "%d-%b-%Y", "%b %d %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(raw, pattern).date().isoformat()
        except ValueError:
            pass
    return raw


def is_dated(value: str) -> bool:
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def sku(value: str) -> str:
    clean = re.sub(r"(?i)\s+\(rush order\)$", "", value.strip())
    return "".join(clean.lower().split())


def invoice_number(value: object) -> str:
    text = str(value or "").strip().upper()
    numeric = re.fullmatch(r"(?:INV[-\s]*)?([0-9]+)", text)
    return f"INV-{numeric[1]}" if numeric else text


def vendor_key(value: str) -> str:
    return " ".join(value.lower().split())
