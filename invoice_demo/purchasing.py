"""Match independent purchasing and receiving records for the single demo buyer."""
from collections import Counter
import json
from pathlib import Path

from .contracts import Finding, sku

SHARED = Path(__file__).resolve().parents[1] / "go-native"
QUERY = (SHARED / "commerce.sql").read_text()
CONTROLS = json.loads((SHARED / "controls.json").read_text())
ALIASES = json.loads((SHARED / "aliases.json").read_text())


def match_order(db, key, invoice):
    row = db.execute(QUERY, (key, invoice.currency, invoice.due_date,
                             invoice.tax_cents, invoice.shipping_cents, invoice.purchase_order, invoice.vendor_address)).fetchone()
    evidence = {}
    issue = "unknown_supplier"
    if row:
        supplier, payee, po, delivery, terms, received, issue = row
        evidence = dict(supplier_id=supplier, payee_id=payee, po=po, receiving_id=delivery,
                        ordered=json.loads(terms), received=json.loads(received))
        if issue == "inventory":
            evidence.update(status=issue, business_key=key)
            return evidence, []
        if issue in ("", "ordered"):
            priced, units = Counter(), Counter()
            for item in invoice.lines:
                product = sku(item.name)
                option = ":rush" if item.name.lower().strip().endswith(" (rush order)") else ""
                priced[product + option, item.unit_cents] += item.quantity
                units[product] += item.quantity
            expected = sorted((p, c, q) for p, c, q in evidence["ordered"])
            if sorted((p, c, q) for (p, c), q in priced.items()) != expected:
                issue = "order_lines"
            elif issue == "ordered":
                evidence.update(status=issue,business_key=key)
                return evidence, []
            elif dict(units) != evidence["received"]:
                issue = "delivery_mismatch"
    evidence["status"] = issue or "matched"
    return evidence, [Finding(issue, CONTROLS[issue], "review")] if issue else []
