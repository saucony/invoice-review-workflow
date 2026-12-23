from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from .contracts import Finding, Invoice, sku, vendor_key
from .purchasing import ALIASES, SHARED, match_order

VERSION_QUERY = (SHARED / "version.sql").read_text()
from .validation import VP_REVIEW_THRESHOLD_CENTS, validate


INVENTORY = (("WidgetA", 15), ("WidgetB", 10), ("GadgetX", 5), ("FakeItem", 0))


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def canonical(value) -> str:
    # Match the Go wire encoding, including escaped HTML and line separators.
    return (json.dumps(value, separators=(",", ":"), ensure_ascii=False)
            .replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def business_key(invoice: Invoice) -> str:
    slug = vendor_key(invoice.vendor)
    return canonical([ALIASES.get(slug, slug), invoice.number])


def payment_version(invoice: Invoice) -> str:
    # Compare business facts, not layout, source filename or an OCR warning.
    lines = sorted(canonical((
        sku(line.name), line.quantity, line.unit_cents,
        line.reported_cents if line.reported_cents is not None else line.quantity * line.unit_cents,
    )) for line in invoice.lines)
    subtotal = invoice.subtotal_cents
    if subtotal is None:
        subtotal = sum(line.quantity * line.unit_cents for line in invoice.lines)
    facts = [
        invoice.due_date, invoice.currency, subtotal, invoice.tax_cents, invoice.shipping_cents,
        invoice.total_cents, invoice.revision, lines or None,
    ]
    return hashlib.sha256(canonical(facts).encode()).hexdigest()


@dataclass(frozen=True)
class PaymentResult:
    status: str
    receipt: str | None
    reason: str


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        with self.db:
            schema = Path(__file__).resolve().parents[1] / "go-native" / "ledger.sql"
            self.db.executescript(schema.read_text() + "\n" + schema.with_name("demo.sql").read_text())

    @contextmanager
    def atomic(self):
        """One outer transaction per payment or bounded rules batch."""
        if self.db.in_transaction:
            yield
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def close(self) -> None:
        self.db.close()

    def audit(self, run_id: str, stage: str, event: str, detail: dict) -> None:
        self.db.execute(
            "INSERT INTO audit(run_id, stage, event, at, detail) VALUES (?, ?, ?, ?, ?)",
            (run_id, stage, event, now(), json.dumps(detail)),
        )

    def register(self, invoice: Invoice, digest: str, source: str) -> str:
        key, version = business_key(invoice), payment_version(invoice)
        self.db.execute(
            "INSERT OR IGNORE INTO invoice_keys(business_key, first_version) VALUES (?, ?)", (key, version),
        )
        self.db.execute(
            "UPDATE invoice_keys SET disputed=1 WHERE business_key=? AND first_version<>?",
            (key, version),
        )
        self.db.execute(
            "INSERT OR IGNORE INTO documents VALUES (?, ?, ?, ?, ?)",
            (digest, source, key, version, json.dumps(asdict(invoice))),
        )
        return version

    def purchasing(self, invoice):
        return match_order(self.db, business_key(invoice), invoice)

    def inventory_for(self, keys: set[str]) -> dict[str, int]:
        return {
            row["sku"]: row["quantity"] for row in self.db.execute("SELECT sku, quantity FROM inventory")
            if row["sku"] in keys
        }

    def is_disputed(self, invoice: Invoice) -> bool:
        row = self.db.execute(
            VERSION_QUERY, (business_key(invoice), payment_version(invoice), invoice.revision or ""),
        ).fetchone()
        return row is None or bool(row[0])

    def needs_scrutiny(self, invoice: Invoice, run_id: str) -> bool:
        return invoice.total_cents > VP_REVIEW_THRESHOLD_CENTS and not self.db.execute(
            "SELECT 1 FROM vp_clearance WHERE run_id=? AND version=?", (run_id, payment_version(invoice))
        ).fetchone()

    def record_approval(self, invoice: Invoice, version: str, run_id: str) -> None:
        self.db.execute(
            "INSERT INTO approvals VALUES (?, ?, ?, 1)", (run_id, business_key(invoice), version),
        )

    def receipt_for(self, invoice: Invoice, version: str) -> str | None:
        row = self.db.execute(
            "SELECT receipt FROM payments WHERE business_key=? AND version=?",
            (business_key(invoice), version),
        ).fetchone()
        return row["receipt"] if row else None

    def commit_mock_payment(
        self, invoice: Invoice, approved_version: str, run_id: str, *, outcome: dict | None = None,
    ) -> PaymentResult:
        """Commit the receipt, audit event and any supplied case outcome together."""
        key = business_key(invoice)
        committed_outcome = None
        with self.atomic():
            row = self.db.execute(
                "SELECT first_version, disputed FROM invoice_keys WHERE business_key=?", (key,),
            ).fetchone()
            approval = self.db.execute(
                "SELECT available FROM approvals WHERE run_id=? AND business_key=? AND version=?",
                (run_id, key, approved_version),
            ).fetchone()
            existing = self.db.execute(
                "SELECT version, receipt FROM payments WHERE business_key=?", (key,),
            ).fetchone()
            if (
                approval and existing and existing["version"] == approved_version
                and payment_version(invoice) == approved_version
            ):
                result = PaymentResult("already_paid", existing["receipt"], "Reused committed mock receipt")
            elif (
                approval is None or not approval["available"] or row is None
                or self.is_disputed(invoice)
                or payment_version(invoice) != approved_version
            ):
                result = PaymentResult("needs_review", None, "No valid approval for the current source version")
            elif existing:
                result = PaymentResult("needs_review", None, "Another version already has a receipt")
            else:
                current_stock = self.inventory_for({sku(line.name) for line in invoice.lines})
                purchase, exceptions = self.purchasing(invoice)
                current_findings = validate(invoice, current_stock) + exceptions
                self.audit(run_id, "payment", "recheck_inventory", {
                    "purchase": purchase, "stock": current_stock, "findings": [asdict(finding) for finding in current_findings],
                })
                if current_findings or self.needs_scrutiny(invoice, run_id):
                    result = PaymentResult("needs_review", None, "The current validation or approval policy prevents payment")
                else:
                    receipt = "SIM-" + hashlib.sha256(key.encode()).hexdigest()[:18].upper()
                    self.db.execute(
                        "INSERT INTO payments VALUES (?, ?, ?, ?, ?, ?)",
                        (key, approved_version, invoice.total_cents, invoice.currency, receipt, now()),
                    )
                    if purchase["receiving_id"]:
                        self.db.execute("INSERT INTO allocations VALUES (?,?,?)", (purchase["receiving_id"], key, receipt))
                    result = PaymentResult("paid", receipt, "Mock payment recorded")
            self.db.execute("UPDATE approvals SET available=0 WHERE run_id=?", (run_id,))
            self.audit(run_id, "payment", "commit_result", {
                "invoice": invoice.number, "version": approved_version, **asdict(result),
            })
            if outcome is not None:
                committed_outcome = {
                    **outcome, "status": result.status, "receipt": result.receipt, "payment_detail": result.reason,
                }
                if result.status == "needs_review":
                    committed_outcome["findings"] = [
                        *outcome["findings"], asdict(Finding("payment_review", result.reason, "review")),
                    ]
                self._insert_outcome(run_id, committed_outcome)
        if outcome is not None and committed_outcome is not None:
            outcome.update(committed_outcome)
        return result

    def save_outcome(self, run_id: str, result: dict) -> None:
        with self.atomic():
            self._insert_outcome(run_id, result)

    def _insert_outcome(self, run_id: str, result: dict) -> None:
        self.db.execute(
            "INSERT INTO outcomes(run_id, source, status, detail) VALUES (?, ?, ?, ?)",
            (run_id, result["source"], result["status"], json.dumps(result)),
        )

    def recent_runs(self) -> list[dict]:
        return [
            {"run_id": row["run_id"], **json.loads(row["detail"])}
            for row in self.db.execute("SELECT run_id, detail FROM outcomes ORDER BY id DESC LIMIT 100")
        ]

    def get_run(self, run_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT detail FROM outcomes WHERE run_id=? ORDER BY id DESC LIMIT 1", (run_id,),
        ).fetchone()
        return {"run_id": run_id, **json.loads(row["detail"])} if row else None

    def competing_versions(self, digest: str, source: str) -> list[dict]:
        variants = self.db.execute("""
            SELECT d.source, d.sha256, d.version, d.contents, p.receipt
            FROM documents AS current
            JOIN documents AS d ON d.business_key=current.business_key AND d.version<>current.version
            LEFT JOIN payments AS p ON p.business_key=d.business_key AND p.version=d.version
            WHERE current.sha256=? AND current.source=?
            ORDER BY d.source, d.sha256
        """, (digest, source))
        grouped = {}
        for doc in variants:
            evidence = grouped.get(doc["version"])
            if evidence is None:
                evidence = {
                    "invoice": json.loads(doc["contents"]), "sources": [], "receipt": doc["receipt"],
                }
                grouped[doc["version"]] = evidence
            evidence["sources"].append({"name": doc["source"], "sha256": doc["sha256"]})
        return list(grouped.values())

    def trace(self, run_id: str) -> list[dict]:
        return [
            {"stage": r["stage"], "event": r["event"], "at": r["at"], "detail": json.loads(r["detail"])}
            for r in self.db.execute("SELECT * FROM audit WHERE run_id=? ORDER BY id", (run_id,))
        ]
