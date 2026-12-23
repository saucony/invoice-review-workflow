"""Python capability host for the shared LangGraph. No Go runtime is required."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import re
import subprocess
from time import monotonic
from uuid import uuid4

from agents.document import TOOLKIT, reconstruct
from .contracts import Finding, ParseError, cents, date_text
from .investigation import SEMANTIC, investigate
from .fixtures import fixtures, verified
from .ingest import read_document, LINE_PATTERNS, parse, parse_text, run_local, source_text
from .providers import ROLES, JEV, Unavailable, prompt, schema, review_context
from .store import business_key, payment_version, now
from .validation import VP_REVIEW_THRESHOLD_CENTS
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
        self.recovered = None
        self.referral = None
        self.deadline = monotonic() + 900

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

    def choose(self, instructions, messages, tools):
        if monotonic() > self.deadline:
            raise Unavailable("Review deadline reached")
        answer, call = self.provider.choose(instructions, messages, tools,
            retry=lambda delay: self.log("workflow", "rate_limited", {"wait_seconds": delay}))
        if call["call_id"] in self.calls:
            raise Unavailable("Repeated provider call")
        self.calls.add(call["call_id"])
        return answer, call

    def extract(self, previous=None):
        inv = self.doc.invoice
        fix = repair_candidate(self.text, inv)
        rows = self.text.split("\n")
        if (not previous and self.provider and JEV in self.provider.keys
                and (fix or self.recovered or inv.source_warnings or SEMANTIC.search(self.original))):
            self.signals = self.provider.screen(self.text, inv, fix)
            self.log("screening", "semantic_checks", self.signals)
        state = {"source": [f"{n} | {line}" for n, line in enumerate(rows, 1)], "candidate": asdict(inv),
                 "allowed_change": fix}
        if self.recovered and not previous:
            self.extraction = self.recovered
            if self.signals.get("total_supported", 1) < .8:
                self.extraction = dict(self.recovered, status="repair",
                                       reason="Recheck the total on the original line after the independent objection.")
            return self.extraction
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
        elif self.recovered and any(sel[k] != self.recovered["selection"][k]
                                    for k in ("vendor_line", "due_line", "total_line")):
            feedback = "The second reading changed the source references."
        elif self.provider and not (self.recovered or grounded(rows, sel, inv)):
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
        answer, stats, call, evidence, findings, extra, observations = investigate(self, feedback)
        if self.challenge:
            dismissed = (answer["resolution"] == "dismissed" and answer["status"] == "clear"
                         and answer["quote"].strip() in self.original
                         and re.search(r"(?i)unchanged|no change|same|original|duplicate|copy|another|different invoice|remains payable",
                                       answer["quote"]) is not None)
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
        report = dict(stats, **evidence, **answer, observations=observations, source_call=self.extraction["call_id"], lookup_id=call["call_id"])
        self.log("validation", "report_findings", report)
        return report

    def approve(self, report):
        inv = self.doc.invoice
        if report["version"] != payment_version(inv) or report["source_call"] != self.extraction["call_id"]:
            raise Unavailable("Unbound report")
        # Each model sees its own evidence. Compare after the initial VP decision.
        if (self.counter is None and self.provider and JEV in self.provider.keys
                and (SEMANTIC.search(self.original) or self.extraction["status"] == "hold")):
            self.counter = self.provider.countercheck(self.original, inv)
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
        if self.referral:
            snapshot["prior_challenge"] = self.referral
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
        self.snapshot, self.vp_call = snapshot, call["call_id"]
        return decision

    def critique(self, decision):
        if not self.provider:
            return decision
        snapshot = self.snapshot
        report, policy = snapshot["report"], snapshot["policy"]
        inv = self.doc.invoice
        blocked = report["findings"] or policy or report["status"] != "clear"
        first = dict(decision)
        review, stats = self.choose(ROLES["critic"], prompt({
            "proposal": first, "snapshot": snapshot, "independent_check": self.counter,
            "can_refresh": not self.refreshed}), [TOOLKIT["critic"]])
        if not review["reason"].strip():
            raise Unavailable("Missing critique")
        self.log("approval", "critique_decision", dict(stats, **review, proposal=first,
                 vp_call=self.vp_call, report_call=report["call_id"], version=report["version"]))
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
        high = policy == ["vp_review"] and not report["findings"] and report["status"] == "clear"
        # Preserve an explicit hold, even if a threshold would otherwise trigger a refresh.
        if first["recommendation"] == "hold":
            return first
        if review["verdict"] == "hold":
            return dict(recommendation="hold", reason=review["reason"])
        if not self.refreshed and (high or review["verdict"] == "recheck" or decision["recommendation"] == "recheck"):
            reasons = [decision["reason"]]
            if review["verdict"] == "recheck":
                reasons.append(review["reason"])
            if high:
                reasons.append("Recompute the high-value total and confirm stock and order terms.")
                self.log("approval", "vp_scrutiny", dict(version=report["version"], amount_cents=inv.total_cents))
            self.referral = {"proposal": first, "critic": review, "previous_report_id": report["call_id"]}
            decision = dict(recommendation="recheck", reason=" ".join(reasons))
            self.log("approval", "analyst_requested", decision)
        elif review["verdict"] == "recheck":
            return dict(recommendation="hold", reason=review["reason"])
        elif decision["recommendation"] == "approve" and blocked:
            revised, metrics = self.model("approve", prompt({"initial": decision, "snapshot": snapshot, "critic": review}),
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
        if op == "critique":
            return self.critique(data)
        raise Unavailable("Invalid graph transition")

    def recover(self, path, scanned):
        from agents.layout import relabel
        if path.suffix.lower() in (".txt", ".pdf"):
            request = {"source": [f"{i} | {s}" for i, s in enumerate(self.original.split("\n"), 1)]}
            for attempt in range(2):
                fields, call = self.choose(ROLES["document"], prompt(request), [TOOLKIT["document"]])
                try:
                    inv = reconstruct(self.original, fields, scanned)
                except (ParseError, ValueError) as error:
                    request.update(previous=fields, feedback=str(error))
                    self.log("extraction", "extract_invoice", dict(call, status="hold" if attempt or fields["action"] == "hold" else "repair",
                             reason=str(error), fields=fields, sha256=self.doc.digest))
                    if fields["action"] == "hold" or attempt:
                        return None, fields["reason"] if fields["action"] == "hold" else str(error)
                    continue
                citations = {k: fields[k] for k in ("vendor_line", "total_line", "due_line", "reason")}
                self.recovered = dict(call, selection=dict(action="accept", **citations), status="verified",
                    reason=fields["reason"], invoice=asdict(inv), version=payment_version(inv), sha256=self.doc.digest)
                self.log("extraction", "extract_invoice", dict(self.recovered, fields=fields))
                return inv, fields["reason"]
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
        token = review_context.set((self.deadline, self.log))
        try:
            return self._run(path, review_only, run_id=run_id)
        finally:
            review_context.reset(token)

    def _run(self, path, review_only, *, run_id):
        # The desk resolves registered fixtures. The CLI can also name a new invoice.
        path = path.absolute()
        pinned = path in fixtures()
        flow = Workflow(self.store, self)
        try:
            raw, digest = verified(path) if pinned else read_document(path)
            self.text, scanned = source_text(path, raw)
            self.original = self.text
            inv = parse(path, raw)
            if (self.provider and not pinned and path.suffix.lower() in {".txt", ".pdf"}
                    and not (inv.vendor and inv.number and inv.due_date and inv.lines)):
                raise ParseError("Incomplete text fields. Extract directly from the source")
        except (ParseError, OSError, UnicodeError, subprocess.SubprocessError) as exc:
            reason = str(exc) if isinstance(exc, ParseError) else "Cannot read the requested invoice"
            self.doc = Document(run_id or uuid4().hex, path.name, locals().get("digest", ""), None, reason)
            with self.store.atomic():
                flow.register(self.doc)
            inv = None
            if (self.provider and not pinned and path.suffix.lower() in {".json", ".txt", ".pdf"}
                    and getattr(self, "text", "") and len(self.text.encode()) <= 16000):
                try:
                    if path.suffix.lower() == ".pdf" and not scanned:
                        scanned = len(run_local(["pdfimages", "-list", "-"], raw).splitlines()) > 2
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
