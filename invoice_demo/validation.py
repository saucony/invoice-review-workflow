from __future__ import annotations

from collections import Counter

from .safeguards import POLICY
from .contracts import Finding, Invoice, is_dated, sku


VP_REVIEW_THRESHOLD_CENTS = 1_000_000


def validate(invoice: Invoice, stock: dict[str, int]) -> list[Finding]:
    findings = []
    if not invoice.vendor or not invoice.number:
        findings.append(Finding("missing_identity", "Missing vendor or invoice number"))
    if not is_dated(invoice.due_date):
        findings.append(Finding("invalid_due_date", f"Missing or ambiguous due date: {invoice.due_date or 'absent'}"))
    if invoice.currency != "USD":
        findings.append(Finding("currency_review", f"USD demo has no authority for {invoice.currency or 'unknown currency'}", "review"))
    if not invoice.lines or invoice.total_cents <= 0:
        findings.append(Finding("invalid_total", "A positive total and at least one line are required"))

    ordered = Counter()
    labels = {}
    for line in invoice.lines:
        key = sku(line.name)
        labels[key] = line.name
        if line.quantity <= 0 or line.unit_cents < 0 or not key:
            findings.append(Finding("invalid_line", f"Invalid quantity, price or product on {line.name or 'unnamed line'}"))
            continue
        ordered[key] += line.quantity
        if line.reported_cents is not None and line.reported_cents != line.quantity * line.unit_cents:
            findings.append(Finding("line_amount_mismatch", f"Unit price × quantity does not match the line amount for {line.name}"))
    for key, requested in ordered.items():
        if key not in stock:
            findings.append(Finding("unknown_product", f"{labels[key]} is absent from the inventory snapshot"))
        elif requested > stock[key]:
            findings.append(Finding(
                "insufficient_stock", f"{labels[key]} needs {requested}; inventory snapshot has {stock[key]}",
            ))

    calculated_subtotal = sum(line.quantity * line.unit_cents for line in invoice.lines)
    if invoice.subtotal_cents is not None and calculated_subtotal != invoice.subtotal_cents:
        findings.append(Finding("subtotal_mismatch", "Reported subtotal differs from the sum of the invoice lines"))
    expected = calculated_subtotal + invoice.tax_cents + invoice.shipping_cents
    if (
        expected != invoice.total_cents or
        (invoice.subtotal_cents is not None and invoice.subtotal_cents + invoice.tax_cents + invoice.shipping_cents != invoice.total_cents)
    ):
        findings.append(Finding("total_mismatch", f"Invoice reports {invoice.total_cents} cents; lines plus tax and shipping give {expected} cents"))
    for warning in invoice.source_warnings:
        if warning == POLICY["voided"]:
            findings.append(Finding("invoice_cancelled", warning))
        else:
            findings.append(Finding("source_uncertainty", warning, "review"))
    return findings
