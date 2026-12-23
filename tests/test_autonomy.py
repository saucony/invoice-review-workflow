"""Exercise model choices at the Responses API boundary without network calls."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from invoice_demo.agents import AgentRun
from invoice_demo.providers import GROK, JEV, Provider
from invoice_demo.store import Store

ROOT = Path(__file__).resolve().parents[1]
MESSAGE = ROOT / "examples/distill.txt"
HIGH = ROOT / "examples/equipment.json"
ARCHIVE = json.loads((ROOT / "docs/traces/python-9182.json").read_bytes())
SOURCE = next(e["detail"]["fields"] for e in ARCHIVE["trace"] if e["event"] == "extract_invoice")


class Choices(Provider):
    """Sequence of local model outputs. The application must actually offer each requested tool."""

    def __init__(self, actions, signal=None):
        self.keys = {JEV: True} if signal is not None else {}
        self.model = "controlled"
        self.actions = iter(actions)
        self.requests = []
        self.judgments = []
        self.signal = signal

    def request(self, endpoint, body, retry=None):
        if endpoint == JEV:
            self.judgments.append(body)
            return {"model": "jev-controlled", "answers": {
                key: {"type": "noul", "noul": {"total": .99, "redirect": self.signal}.get(key, .02)}
                for key in body["questions"]}}
        assert endpoint == GROK and not body["store"]
        self.requests.append(body)
        name, args = next(self.actions)
        if name == "decision":
            assert not body.get("tools")
            item = dict(type="message", content=[dict(type="output_text", text=json.dumps(args))])
        else:
            assert name in [tool["name"] for tool in body["tools"]]
            item = dict(type="function_call", call_id=f"choice-{len(self.requests)}", name=name,
                        arguments=json.dumps(args))
        return {"model": self.model, "status": "completed", "output": [item]}


def vp(action, reason):
    return [("get_validation_snapshot", {}), ("decision", dict(recommendation=action, reason=reason))]


def critic(verdict="concur", focus="none", reason="Consistent with the evidence"):
    return ("critique_decision", dict(verdict=verdict, focus=focus, reason=reason))


EXTRACT = ("extract_invoice", SOURCE)
INVENTORY = ("read_inventory", {"sku": "all"})
REPORT = ("report_findings", {"status": "clear", "reason": "Sufficient stock"})
APPROVE = vp("approve", "Units and payment evidence reconciled")
SELECT = ("select_fields", dict(action="accept", vendor_line=3, total_line=9, due_line=4, reason="Cited"))


class AutonomyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "review.db")
        self.addCleanup(self.store.close)

    def run_case(self, actions, path=MESSAGE, signal=None):
        agent = Choices(actions, signal)
        row = AgentRun(self.store, agent).run(path)
        self.assertEqual(list(agent.actions), [])
        events = self.store.trace(row["run_id"])
        self.assertFalse(any(e["event"] == "stopped" for e in events), row["findings"])
        return row, agent, events

    def test_grok_extracts_again_after_arithmetic_feedback(self):
        wrong = deepcopy(SOURCE)
        # Ground a wrong line price on the real line to exercise arithmetic separately.
        wrong["lines"][0].update(quantity="2", unit_price="2")
        row, agent, events = self.run_case([("extract_invoice", wrong), EXTRACT, INVENTORY, REPORT, *APPROVE, critic()])
        self.assertEqual(row["status"], "paid")
        self.assertIn("400 cents", json.loads(agent.requests[1]["input"][0]["content"])["feedback"])
        self.assertEqual([e["detail"]["status"] for e in events if e["event"] == "extract_invoice"],
                         ["repair", "verified"])

    def test_currency_prefix_must_match_the_original(self):
        from agents.document import verify

        fields = deepcopy(SOURCE)
        fields["lines"][0]["unit_price"] = "USD 125.00"
        fields["total"] = "USD 250.00"
        text = MESSAGE.read_text()
        self.assertEqual(verify(text, fields)["invoice"]["total_cents"], 25000)
        self.assertIsNone(verify(text.replace("USD 125.00", "-USD 125.00"), fields)["invoice"])
        fields["total"] = "$250.00"
        self.assertIsNone(verify(text, fields)["invoice"])

    def test_prospective_terms_never_hide_current_charges(self):
        from agents.document import verify

        text = MESSAGE.read_text()
        for note in ("Free shipping over $500.", "Free shipping on orders above USD 1,000",
                     "$50 late fee if paid after the due date."):
            with self.subTest(note=note):
                checked = verify(text + note, SOURCE)
                self.assertEqual(checked["invoice"]["total_cents"], 25000, checked["feedback"])
        for note in ("$50 late fee", "Late fee $125", "Free shipping over $500. Balance due $125",
                     "Extra charge $ 50", "Balance due USD 125.00", "Total $250.001"):
            with self.subTest(note=note):
                self.assertIsNone(verify(text + note, SOURCE)["invoice"])

    def test_invented_amount_never_reaches_payment(self):
        wrong = dict(SOURCE, total="998.50")
        row, _, events = self.run_case([("extract_invoice", wrong)] * 2)
        self.assertFalse(row["receipt"])
        self.assertFalse(any(e["event"] == "read_inventory" for e in events))

    def test_critic_requests_receipt_evidence_and_vp_revises(self):
        first = [EXTRACT, INVENTORY, REPORT, *APPROVE]
        previous, _, _ = self.run_case([*first, critic()])
        challenge = critic("recheck", "receipts", "Look up any earlier receipt for this exact version")
        row, agent, events = self.run_case([*first, challenge, ("read_receipts", {"invoice_number":"INV-9182"}),
                                            INVENTORY, REPORT, *vp("approve", "Reuse the existing receipt"), critic()])
        self.assertEqual(row["status"], "already_paid")
        self.assertEqual(row["receipt"], previous["receipt"])
        self.assertIn(challenge[1]["reason"], json.dumps(agent.requests[6]["input"]))
        self.assertIn(previous["receipt"], json.dumps(agent.requests[7]["input"]))
        self.assertIn(challenge[1]["reason"], json.dumps(agent.requests[-2]["input"]))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM payments").fetchone()[0], 1)
        self.assertEqual([e["detail"]["verdict"] for e in events if e["event"] == "critique_decision"],
                         ["recheck", "concur"])

    def test_high_value_hold_preserves_specific_objection(self):
        objection = "Verify the earlier unpaid invoice"
        row, agent, events = self.run_case([SELECT, INVENTORY, REPORT, *vp("hold", objection), critic()], HIGH, .01)
        self.assertEqual(row["status"], "needs_review")
        self.assertFalse(row["receipt"])
        self.assertFalse(agent.judgments)
        self.assertNotIn("vp_scrutiny", [e["event"] for e in events])
        self.assertEqual(next(e["detail"]["reason"] for e in events if e["event"] == "proposal"), objection)

    def test_jev_challenge_changes_the_evidence_request(self):
        first = [EXTRACT, INVENTORY, REPORT, *APPROVE, critic()]
        neutral, _, _ = self.run_case(first, signal=.02)
        self.assertEqual(neutral["status"], "paid")
        row, agent, events = self.run_case([*first, ("read_source", {"start_line": 5, "end_line": 6}), INVENTORY,
            ("report_findings", dict(status="clear", reason="Insufficient quotation", resolution="dismissed", quote="WidgetA")),
            *vp("hold", "Unresolved change"), critic()], signal=.96)
        self.assertFalse(row["receipt"])
        self.assertEqual(len(agent.judgments), 2)
        self.assertFalse(next(e["detail"]["dismissed"] for e in events if e["event"] == "challenge_resolved"))

    def test_unrelated_receipt_access_cannot_pay(self):
        model = Choices([EXTRACT, ("read_receipts", {"invoice_number":"INV-1001"})])
        row = AgentRun(self.store, model).run(MESSAGE)
        self.assertFalse(row["receipt"])
        self.assertIn("reasoner_unavailable", [f["code"] for f in row["findings"]])
