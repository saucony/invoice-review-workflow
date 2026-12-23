from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from .contracts import Finding, Invoice, ParseError, sku
from .ingest import parse, read_document
from .store import Store, payment_version, now
from .validation import validate


@dataclass(frozen=True)
class DraftDecision:
    recommendation: str
    reason: str
    tools_used: tuple[str, ...] = ()


class Reasoner(Protocol):
    name: str

    def recommend(self, invoice: Invoice, findings: list[Finding]) -> DraftDecision: ...


class RulesReviewer:
    name = "rules_baseline"

    def recommend(self, invoice: Invoice, findings: list[Finding]) -> DraftDecision:
        if findings:
            return DraftDecision("hold", "Resolve the flagged evidence before releasing payment")
        return DraftDecision("approve", "Invoice reconciles against the supplied data and stock snapshot")


@dataclass(frozen=True)
class Document:
    run_id: str
    source: str
    digest: str
    invoice: Invoice | None
    error: str = ""


class Workflow:
    def __init__(self, store: Store, reasoner: Reasoner | None = None):
        self.store = store
        self.reasoner = reasoner or RulesReviewer()

    def read(self, path: Path, allowed_digest: str | None = None) -> Document:
        run_id = uuid4().hex
        digest = ""
        try:
            raw, digest = read_document(path)
            if allowed_digest is not None and digest != allowed_digest:
                raise ParseError("Source differs from the pinned synthetic fixture")
            invoice = parse(path, raw)
        except (OSError, ParseError) as exc:
            message = str(exc) if isinstance(exc, ParseError) else f"Local source could not be read ({type(exc).__name__})"
            return Document(run_id, path.name, digest, None, message)
        return Document(run_id, path.name, digest, invoice)

    def register(self, doc: Document) -> None:
        if doc.invoice is None:
            self.store.audit(doc.run_id, "ingestion", "parse_failed", {"source": doc.source, "reason": doc.error})
            return
        version = self.store.register(doc.invoice, doc.digest, doc.source)
        self.store.audit(doc.run_id, "ingestion", "document_registered", {
            "source": doc.source, "sha256": doc.digest, "invoice": doc.invoice.number,
            "version": version, "format": Path(doc.source).suffix.lower(),
        })

    def ingest(self, path: Path, allowed_digest: str | None = None) -> Document:
        doc = self.read(path, allowed_digest)
        with self.store.atomic():
            self.register(doc)
        return doc

    def run(
        self, paths: list[Path], *, review_only: bool = False, fixture_digests: dict[Path, str] | None = None,
    ) -> list[dict]:
        return list(self.stream(paths, review_only=review_only, fixture_digests=fixture_digests))

    def stream(self, paths, *, review_only=False, fixture_digests=None):
        # Spool normalized inputs privately. No second read of mutable files and no
        # payment until the entire source set has been registered.
        from itertools import islice
        import json
        import tempfile
        from .contracts import LineItem
        iterator = iter(paths)
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as spool:
            while chunk := list(islice(iterator, 64)):
                docs = [self.read(p, fixture_digests[p] if fixture_digests else None) for p in chunk]
                if fixture_digests and any(d.digest != fixture_digests[p] for p,d in zip(chunk, docs)):
                    docs = [Document(d.run_id, d.source, d.digest, None, "Sample set failed digest verification") for d in docs]
                with self.store.atomic():
                    for doc in docs:
                        self.register(doc)
                        spool.write(json.dumps(asdict(doc)) + "\n")
            spool.seek(0)
            while rows := list(islice(spool, 64)):
                docs = []
                for row in rows:
                    item = json.loads(row)
                    if inv := item["invoice"]:
                        inv["lines"] = tuple(LineItem(**line) for line in inv["lines"])
                        inv["source_warnings"] = tuple(inv["source_warnings"])
                        item["invoice"] = Invoice(**inv)
                    docs.append(Document(**item))
                if type(self.reasoner) is not RulesReviewer:
                    for doc in docs:
                        yield self.review(doc, review_only=review_only)
                else:
                    with self.store.atomic():
                        results = [self.review(doc, review_only=review_only) for doc in docs]
                    yield from results

    def review(self, document: Document, *, review_only: bool, extra=(), decision=None) -> dict:
        invoice = document.invoice
        result = {
            "runtime": "Python", "recorded_at": now(), "run_id": document.run_id, "source": document.source,
            "source_sha256": document.digest, "invoice": asdict(invoice) if invoice else None,
            "receipt": None, "reviewer": self.reasoner.name,
        }
        if invoice is None:
            result.update(status="rejected" if self.reasoner.name == "grok_agents" else "needs_review", findings=[asdict(Finding("parse_failed", document.error, "review")), *map(asdict, extra)])
            self.store.save_outcome(document.run_id, result)
            return result

        stock = self.store.inventory_for({sku(line.name) for line in invoice.lines})
        purchase, exceptions = self.store.purchasing(invoice)
        findings = validate(invoice, stock) + exceptions + list(extra)
        result["purchase"] = purchase
        demand = {}
        for item in invoice.lines:
            key = sku(item.name)
            demand[key] = demand.get(key,0) + item.quantity
        with self.store.atomic():
            self.store.audit(document.run_id, "validation", "lookup_inventory", {
                "purchase": purchase, "stock": stock,
                "demand": [dict(sku=k,requested=n,available=stock.get(k)) for k,n in sorted(demand.items())],
                "findings": [asdict(item) for item in findings],
            })

        # The reviewer proposes a decision. The separate critique can veto it.
        # The critic is auditable policy and can never approve failed validation.
        proposal = decision or self.reasoner.recommend(invoice, findings)
        review_items = list(findings)
        if self.store.needs_scrutiny(invoice, document.run_id):
            review_items.append(Finding("vp_review", "Amounts above $10,000 require additional review", "review"))
        if self.store.is_disputed(invoice):
            review_items.append(Finding("invoice_revision", "Multiple versions or an explicit revision require reconciliation", "review"))
        if proposal.recommendation != "approve" and not review_items:
            review_items.append(Finding("reasoner_hold", proposal.reason, "review"))

        if any(item.level == "block" for item in review_items):
            status = "rejected"
        elif review_items:
            status = "needs_review"
        else:
            status = "approved"
        version = payment_version(invoice)
        revision = None
        if decision is None and proposal.recommendation == "approve" and review_items != findings:
            revision = self.reasoner.recommend(invoice, review_items)
        with self.store.atomic():
            if status=="approved" and self.store.db.execute("SELECT 1 FROM superseded_input WHERE run_id=?", (document.run_id,)).fetchone():
                status="needs_review"
                review_items.append(Finding("input_replaced","The invoice changed during review. This decision applies only to the earlier copy.", "review"))
            if status=="approved" and not self.store.db.execute("SELECT 1 FROM release_basis WHERE run_id=?",(document.run_id,)).fetchone():
                status="needs_review"
                review_items.append(Finding("stock_changed","Inventory, payee or delivery changed. Revalidate the evidence.", "review"))
            if status == "needs_review" and self.reasoner.name == "grok_agents" and not review_only and not any(
                f.code == "reasoner_unavailable" for f in review_items
            ):
                status = "rejected"
            self.store.audit(document.run_id, "approval", "proposal", {"reasoner": self.reasoner.name, **asdict(proposal)})
            self.store.audit(document.run_id, "approval", "critique", {
                "simulated_reviewer": "acme_approval_policy",
                "outcome": status, "version": version,
                "findings": [asdict(item) for item in review_items],
            })
            if revision is not None:
                self.store.audit(document.run_id, "approval", "revised_proposal", asdict(revision))
            if status == "approved" and not review_only:
                self.store.record_approval(invoice, version, document.run_id)
            result.update(status=status, findings=[asdict(item) for item in review_items], version=version)
            if status == "approved" and not review_only:
                self.store.commit_mock_payment(invoice, version, document.run_id, outcome=result)
                return result

        receipt = None
        if status == "approved":
            receipt = self.store.receipt_for(invoice, version)
            if receipt:
                result.update(status="already_paid", receipt=receipt, payment_detail="Found committed mock receipt")
            else:
                result["payment_detail"] = "Awaiting mock payment"
        with self.store.atomic():
            self.store.audit(
                document.run_id, "payment", "receipt_readback" if receipt else "not_released",
                {"approval_status": status, "review_only": review_only, "receipt": receipt},
            )
        self.store.save_outcome(document.run_id, result)
        return result
