"""Python capability host for the shared LangGraph. No Go runtime is required."""
from collections import Counter
from dataclasses import asdict, replace
import json
from pathlib import Path
import re
import subprocess
from time import monotonic
from uuid import uuid4

from .contracts import Finding, ParseError, cents, date_text, sku
from .fixtures import fixtures, verified
from .ingest import read_document, LINE_PATTERNS, parse, parse_text, source_text
from .providers import ROLES, JEV, Unavailable, prompt, schema
from .store import business_key, payment_version, now
from .validation import validate, VP_REVIEW_THRESHOLD_CENTS
from .workflow import Document, DraftDecision, Workflow


def repair_candidate(text, invoice):
    if len(invoice.source_warnings) != 1 or not invoice.source_warnings[0].startswith("Possible OCR"):
        return None
    for line, row in enumerate(text.split("\n"), 1):
        match = LINE_PATTERNS[2].match(row)
        if not match or "O" not in match[4].upper() or row.count(match[4]) != 1:
            continue
        after = match[4].upper().replace("O", "0")
        if "O" not in match[3].upper() and cents(after) == int(match[2]) * cents(match[3]) > 0:
            return {"line": line, "before": match[4], "after": after}


def grounded(rows, selection, invoice):
    def row(key):
        index = selection[key + "_line"]
        return rows[index - 1] if 0 < index <= len(rows) else ""

    # A subtotal can equal the total. Require the final field's label too.
    if not re.search(r"(?i)\b(?:total|amt|amount +due|amount +payable|balance +payable)\b", row("total")):
        return False
    amounts = re.findall(r"-?\d+(?:\.\d{1,2})?", row("total").replace(",", ""))
    dates = re.findall(r"\b(?:\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{4}|\d{1,2}-[a-z]{3}-\d{4}|[a-z]+ \d{1,2}, \d{4})\b",
                       row("due"), re.I)
    return (bool(invoice.vendor) and invoice.vendor.lower() in row("vendor").lower()
            and any(cents(a) == invoice.total_cents for a in amounts)
            and any(date_text(d) == invoice.due_date for d in dates))


def readback(call, evidence):
    return [{"type": "function_call", "name": call["tool"], "call_id": call["call_id"], "arguments": "{}"},
            {"type": "function_call_output", "call_id": call["call_id"], "output": json.dumps(evidence)}]


class AgentRun:
    def __init__(self, store, provider=None, progress=None, on_event=None):
        self.on_event = on_event
        self.progress = progress
        self.store, self.provider = store, provider
        self.name = "grok_agents" if provider else "langgraph_simulation"
        self.calls = set()
        self.signals = {}
        self.extra = []
        self.total_rechecked = False
        self.challenge = []
        self.counter = None
        self.refreshed = False
        self.failed = False
        self.deadline = monotonic() + 420

    def log(self, stage, event, detail):
        with self.store.atomic():
            self.store.audit(self.doc.run_id, stage, event, detail)
        if self.on_event:
            self.on_event(stage,event,detail)

    def model(self, role, messages, fields, *, tool=None, local=None, instructions=None):
        if monotonic() > self.deadline:
            raise Unavailable("Review deadline reached")
        if self.provider:
            answer, stats = self.provider.grok(
                instructions or ROLES[role], messages, tool=tool, fields=fields,
                retry=lambda delay: self.log(role, "rate_limited", {"wait_seconds": delay}))
        else:
            answer = local or {}
            stats = {"model": "simulation"}
            if tool:
                cid = f"local_{self.doc.run_id[:10]}_{len(self.calls) + 1}"
                stats.update(tool=tool, call_id=cid, result_id=cid)
        if tool:
            if stats["call_id"] in self.calls:
                raise Unavailable("Repeated provider call")
            self.calls.add(stats["call_id"])
        return answer, stats

    def extract(self, previous=None):
        inv = self.doc.invoice
        fix = repair_candidate(self.text, inv)
        rows = self.text.split("\n")
        if not previous and self.provider and JEV in self.provider.keys:
            self.signals = self.provider.screen(self.text, inv, fix)
            self.log("screening", "semantic_checks", self.signals)
        state = {"source": [f"{n} | {line}" for n, line in enumerate(rows, 1)], "candidate": asdict(inv),
                 "allowed_change": fix}
        if previous:
            state.update(screen=self.signals, feedback=previous["reason"], previous_selection=previous["selection"], last_attempt=True)
        spec = schema(action=["accept", "correct", "inspect", "hold"], vendor_line="integer",
                      total_line="integer", due_line="integer", reason="string")
        sel, stats = self.model("extract", prompt(state), spec, tool="select_fields",
                                local={"action": "correct" if fix else "accept", "reason": "Local source check."})
        action, reason = sel["action"], sel["reason"]
        feedback, change, status = "", None, "verified"
        if action == "hold":
            status = "hold"
        elif action == "inspect":
            feedback = "Inspect the numbered source. " + reason
        elif self.provider and not grounded(rows, sel, inv):
            feedback = "Re-read and cite the vendor, payable total and due date, or hold."
        elif not previous and self.signals.get("total_supported", 1) < .8:
            feedback = "The independent total check disagrees. Inspect the final amount, excluding tax and subtotals as separate candidates."
        elif action == "correct" and not fix:
            feedback = "No grounded correction is available. Accept the original or hold."
        elif fix and not previous and (action != "correct" or self.signals.get("correction_supported", 0) < .95):
            feedback = f"Re-read line {fix['line']}. Check {fix['after']} against quantity and unit price."
        elif action == "correct":
            at = fix["line"] - 1
            rows[at] = rows[at].replace(fix["before"], fix["after"], 1)
            amended = parse_text("\n".join(rows))
            if (amended.source_warnings or business_key(amended) != business_key(inv)
                    or payment_version(amended) != payment_version(inv)):
                feedback = "Amendment did not reconcile. Keep the original."
            else:
                inv, status, change = amended, "corrected", fix
                self.doc = replace(self.doc, invoice=inv)
        if feedback:
            status, reason = ("hold" if previous else "repair"), feedback
        if previous and status in ("corrected", "verified") and self.signals.get("total_supported", 1) < .8:
            self.total_rechecked = True
            self.log("extraction", "total_rechecked", {"line": sel["total_line"], "total_cents": inv.total_cents,
                                                        "reason": reason, "call_id": stats["call_id"]})
        self.extraction = dict(stats, selection=sel, status=status, reason=reason, invoice=asdict(inv),
                               version=payment_version(inv), sha256=self.doc.digest, change=change)
        self.log("extraction", "select_fields", self.extraction)
        return self.extraction

    def check(self, feedback=None):
        if feedback:
            if self.refreshed:
                raise Unavailable("Revalidation budget exhausted")
            self.refreshed = True
        state = {"extraction": self.extraction, "previous_conflict": feedback}
        if self.challenge:
            state.update(source=self.text, independent_check=self.counter)
        messages = prompt(state)
        _, call = self.model("validate", messages, schema(), tool="read_inventory")
        inv = self.doc.invoice
        requested = Counter()
        for line in inv.lines:
            requested[sku(line.name)] += line.quantity
        stock = self.store.inventory_for(set(requested))
        extra = []
        if self.extraction["status"] == "hold":
            extra.append(Finding("extraction_hold", self.extraction["reason"], "review"))
        if self.signals.get("payment_pressure", 0) >= .7:
            extra.append(Finding("payment_pressure", "Independently verify payment instructions", "review"))
        if not self.total_rechecked and self.signals.get("total_supported", 1) < .8:
            extra.append(Finding("total_evidence", "Check the payable amount against the source", "review"))
        purchase, commercial = self.store.purchasing(inv)
        findings = validate(inv, stock) + commercial + extra
        evidence = {"purchase": purchase, "version": payment_version(inv), "findings": [asdict(f) for f in findings],
                    "stock": [dict(sku=k, requested=requested[k], available=stock.get(k)) for k in sorted(requested)]}
        self.log("validation", "read_inventory", dict(call, evidence=evidence))
        required = "reject" if any(f.level == "block" for f in findings) else ("hold" if findings else "clear")
        spec = dict(status=["clear", "hold", "reject"], reason="string")
        instructions = ROLES["validate"]
        if self.challenge:
            spec.update(resolution=["dismissed", "unresolved"], quote="string")
            instructions += " " + ROLES["challenge"]
        answer, stats = self.model("validate", messages + readback(call, evidence),
                                   schema(**spec), tool="report_findings", instructions=instructions,
                                   local={"status": required, "reason": findings[0].detail if findings else "Stock and amounts reconcile."})
        if self.challenge:
            dismissed = (answer["resolution"] == "dismissed" and answer["status"] == "clear"
                         and answer["quote"].strip() in self.text)
            if not dismissed:
                extra.extend(self.challenge)
                findings.extend(self.challenge)
                evidence["findings"].extend(map(asdict, self.challenge))
                if answer["status"] == "clear":
                    answer["status"] = "hold"
            self.log("validation", "challenge_resolved", dict(dismissed=dismissed, quote=answer["quote"],
                     reason=answer["reason"], call_id=stats["call_id"]))
        if answer["status"] == "clear" and findings and not self.refreshed:
            answer.update(status="recheck", reason="Refresh stock and reconsider the local findings.")
        elif not findings and (answer["status"] != "clear" or any(f not in self.challenge for f in self.extra)):
            extra.append(Finding("analyst_hold", answer["reason"] if not self.extra else "Verify the earlier exception", "review"))
            evidence["findings"].append(asdict(extra[-1]))
        self.extra = extra
        report = dict(stats, **evidence, **answer, source_call=self.extraction["call_id"], lookup_id=call["call_id"])
        self.log("validation", "report_findings", report)
        return report

    def approve(self, report):
        inv = self.doc.invoice
        if report["version"] != payment_version(inv) or report["source_call"] != self.extraction["call_id"]:
            raise Unavailable("Unbound report")
        # Each model sees its own evidence. Compare after the initial VP decision.
        if self.counter is None and self.provider and JEV in self.provider.keys:
            self.counter = self.provider.countercheck(self.text, inv)
            self.log("approval", "source_challenge", dict(self.counter, version=report["version"]))
        messages = prompt({"task": "Read the bounded validation snapshot."})
        _, call = self.model("approve", messages, schema(), tool="get_validation_snapshot")
        policy = []
        if self.store.is_disputed(inv):
            policy.append("invoice_revision")
        high = inv.total_cents > VP_REVIEW_THRESHOLD_CENTS
        if high and not (self.provider and self.refreshed):
            policy.append("vp_review")
        alternatives = self.store.competing_versions(self.doc.digest, self.doc.source)
        snapshot = dict(report=report, amount_cents=inv.total_cents, currency=inv.currency, policy=policy,
                        vp_limit_cents=VP_REVIEW_THRESHOLD_CENTS, refreshed=self.refreshed,
                        other_versions=[v["invoice"]["total_cents"] for v in alternatives[:4]])
        choices = ["approve", "hold"]
        instructions = ROLES["approve"]
        if not self.refreshed:
            choices.append("recheck")
            instructions += " Use recheck for missing evidence, a first pass above the VP limit, or an internal contradiction."
        blocked = report["findings"] or policy or report["status"] != "clear"
        decision, stats = self.model("approve", messages + readback(call, snapshot),
                                     schema(recommendation=choices, reason="string"), instructions=instructions,
                                     local={"recommendation": "hold" if blocked else "approve",
                                            "reason": "Resolve the flagged evidence." if blocked else "Checks passed."})
        for key in ("elapsed_ms", "input_tokens", "output_tokens"):
            if key in stats:
                call[key] += stats[key]
        self.log("approval", "get_validation_snapshot", dict(call, evidence=snapshot, decision=decision))
        if self.counter and not self.challenge:
            for key, code, detail in [
                ("cancelled", "settlement_conflict", "The source appears to withdraw this bill or say it is already settled."),
                ("redirect", "remittance_change", "The source appears to invalidate existing remittance instructions."),
            ]:
                if self.counter[key] >= .70 and not (key == "cancelled" and any(
                        f["code"] == "invoice_cancelled" for f in report["findings"])):
                    self.challenge.append(Finding(code, detail, "review"))
            if self.challenge:
                self.extra.extend(self.challenge)
                if decision["recommendation"] == "approve":
                    decision = dict(recommendation="hold" if self.refreshed else "recheck",
                                    reason=self.challenge[0].detail + " Compare the original notes.")
                    self.log("approval", "challenge_routed", decision)
        if self.provider and high and not self.refreshed and policy == ["vp_review"] and not report["findings"] and report["status"] == "clear":
            decision = dict(recommendation="recheck", reason="Above $10,000. Recompute the total and recheck stock and any order terms.")
            self.log("approval", "vp_scrutiny", dict(decision, version=report["version"], amount_cents=inv.total_cents))
        if decision["recommendation"] == "recheck":
            self.log("approval", "analyst_requested", decision)
        elif decision["recommendation"] == "approve" and blocked:
            revised, metrics = self.model("approve", prompt({"initial": decision, "snapshot": snapshot}),
                                          schema(recommendation=["approve", "hold"], reason="string"),
                                          instructions="Reconsider. Any policy flag or unresolved finding requires hold.")
            self.log("approval", "grok_reconsideration", dict(revised, **metrics))
            decision = revised if revised["recommendation"] == "hold" else dict(recommendation="hold", reason="Approval still conflicts with verified evidence.")
        return decision

    def handle(self, op, data):
        if op == "extract":
            return self.extract()
        if op == "repair":
            return self.extract(data)
        if op in ("validate", "refresh", "recheck"):
            return self.check(None if op == "validate" else data)
        if op == "approve":
            return self.approve(data)
        raise Unavailable("Invalid graph transition")

    def recover(self, path, scanned):
        from agents.layout import relabel
        if JEV in self.provider.keys:
            signals = self.provider.layout_check(self.text)
            self.log("screening", "layout_check", signals)
        answer, stats = self.model("layout", prompt({"source": self.text, "parse_error": self.doc.error}),
                                   schema(action=["map", "unresolved"], labels="string", reason="string"),
                                   tool="map_layout")
        recovered = None
        if answer["action"] == "map":
            try:
                text = relabel(self.text, path.suffix.lower(), answer["labels"])
                recovered = parse_text(text) if path.suffix.lower() == ".pdf" else parse(path, text.encode())
                if scanned:
                    recovered = replace(recovered, source_warnings=recovered.source_warnings + (
                        "Image content requires comparison with the original page",))
                self.text = text
            except (ParseError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                recovered = None
        self.log("extraction", "map_layout", dict(stats, **answer, sha256=self.doc.digest,
                 status="recovered" if recovered else "unresolved"))
        return recovered, answer["reason"]

    def run(self, path: Path, review_only=False, *, run_id=None):
        # The desk resolves registered fixtures. The CLI can also name a new invoice.
        path = path.absolute()
        pinned = path in fixtures()
        flow = Workflow(self.store, self)
        try:
            raw, digest = verified(path) if pinned else read_document(path)
            self.text, scanned = source_text(path, raw)
            inv = parse(path, raw)
        except (ParseError, OSError, UnicodeError, subprocess.SubprocessError) as exc:
            reason = str(exc) if isinstance(exc, ParseError) else "Cannot read the requested invoice"
            self.doc = Document(run_id or uuid4().hex, path.name, locals().get("digest", ""), None, reason)
            with self.store.atomic():
                flow.register(self.doc)
            inv = None
            if (self.provider and not pinned and path.suffix.lower() in {".json", ".txt", ".pdf"}
                    and getattr(self, "text", "") and len(self.text.encode()) <= 16000):
                try:
                    inv, detail = self.recover(path, scanned)
                    if not inv:
                        self.doc = replace(self.doc, error=f"{reason} {detail}")
                except Exception as error:
                    self.log("extraction", "recovery_interrupted", {"reason": type(error).__name__})
                    self.extra.append(Finding("reasoner_unavailable", "Layout check interrupted", "review"))
            if not inv:
                self.failed = True
                return flow.review(self.doc, review_only=True, extra=self.extra)
            self.doc = replace(self.doc, invoice=inv, error="")
        else:
            self.doc = Document(run_id or uuid4().hex, path.name, digest, inv)
        if self.progress is not None:
            self.progress["id"] = self.doc.run_id
        related = []
        if pinned:
            from .fixtures import alternatives
            for other in alternatives(path):
                body, sha = verified(other)
                variant = parse(other, body)
                if business_key(variant) != business_key(inv):
                    raise ParseError("Revision index does not match the source")
                related.append((variant, sha, other.name))
        with self.store.atomic():
            flow.register(self.doc)
            self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)",
                (self.doc.run_id, path.name, digest, self.name, int(review_only), "intake", now()))
            for record in related:
                self.store.register(*record)
        try:
            from agents.graph import run_native
            if len(self.text.encode()) > 16000:
                raise Unavailable("Source exceeds model limit")
            decision = run_native(self.handle)
            if decision["recommendation"] not in ("hold", "approve") or monotonic() > self.deadline:
                raise Unavailable("No timely final decision")
            proposal = DraftDecision(**decision, tools_used=("get_validation_snapshot",))
        except Exception as exc:
            # Do not surface a transport's URL, body or request headers.
            message = str(exc) if isinstance(exc, Unavailable) else f"Agent workflow stopped ({type(exc).__name__})"
            self.failed = True
            self.extra.append(Finding("reasoner_unavailable", message, "review"))
            self.log("workflow", "stopped", {"reason": message})
            proposal = DraftDecision("hold", message)
        return flow.review(self.doc, review_only=review_only, extra=self.extra, decision=proposal)
