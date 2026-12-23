"""Exercise the real graph with a deterministic local Responses adapter."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from queue import Queue
from threading import Event, Thread
from unittest.mock import patch

from invoice_demo.agents import AgentRun
from invoice_demo.fixtures import ROOT, verified
from invoice_demo.ingest import parse
from invoice_demo.providers import Provider, Unavailable, credential
from invoice_demo.store import Store
from invoice_demo.workflow import Workflow

SAMPLES = ROOT / "data/invoices"


class Scripted(Provider):
    def __init__(self, action="approve"):
        self.keys = {}
        self.model = "local-stub"
        self.body = []
        self.action = action
        self.calls = []

    def request(self, endpoint, body, retry=None):
        self.body.append(body)
        reply = {"model": self.model, "status": "completed", "output": []}
        if "tools" in body:
            if body["tool_choice"] == "required":
                menu = [t["name"] for t in body["tools"]]
                name = "report_findings" if "report_findings" in menu else menu[0]
            else:
                name = body["tool_choice"]["name"]
            self.calls.append(name)
            args = {}
            if name == "select_fields":
                args = dict(action="accept", vendor_line=3, total_line=14, due_line=6, reason="Source lines match")
            elif name == "read_inventory":
                args = dict(sku="all")
            elif name == "critique_decision":
                args = dict(verdict="concur", focus="none", reason="Supported by the report")
            elif name == "report_findings":
                args = dict(status="clear", reason="Within stock")
            if self.action == "badtool":
                name = "unexpected"
            reply["output"].append(dict(type="function_call", call_id=f"id{len(self.body)}",
                                        name=name, arguments=json.dumps(args)))
        else:
            action = "recheck" if self.action == "refresh" and len(self.body) == 5 else "approve"
            text = json.dumps({"recommendation": action, "reason": "Confirm the stock snapshot"})
            reply["output"].append(dict(type="message", content=[{"type": "output_text", "text": text}]))
        return reply


class Agents(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.store = Store(Path(self.work.name) / "test.db")
        self.addCleanup(self.store.close)

    def test_independent_live_requests_overlap_and_cannot_repeat_a_file(self):
        from invoice_demo import dashboard

        servers, arrived, release = Queue(), Queue(), Event()

        class Delayed(Scripted):
            def request(self, endpoint, body, retry=None):
                arrived.put(True)
                release.wait(8)
                raise Unavailable("Controlled provider interruption")

        def bind(*args):
            server = ThreadingHTTPServer(*args)
            servers.put(server)
            return server

        with patch.object(dashboard, "ThreadingHTTPServer", bind), patch.dict(
                os.environ, INVOICE_INBOX=self.work.name + "/inbox"):
            desk = Thread(target=dashboard.serve, args=(Path(self.work.name) / "test.db", 0, Delayed()), daemon=True)
            desk.start()
            server = servers.get(timeout=5)

            def request(file, progress=False):
                conn = HTTPConnection(*server.server_address, timeout=6)
                try:
                    if progress:
                        conn.request("GET", "/api/progress?fixture=" + file)
                    else:
                        conn.request("POST", "/api/runs/grok", json.dumps(dict(fixture=file)),
                                     {"Content-Type": "application/json"})
                    response = conn.getresponse()
                    return response.status, response.read()
                finally:
                    conn.close()

            files = ("invoice_1001.txt", "invoice_1002.txt")
            try:
                with ThreadPoolExecutor(2) as pool:
                    runs = [pool.submit(request, name) for name in files]
                    try:
                        for _ in runs:
                            arrived.get(timeout=4)
                        self.assertEqual(request(files[0])[0], 409)
                        for file in files:
                            self.assertIn("document_registered", json.loads(request(file, True)[1]))
                        self.assertEqual(json.loads(request("", True)[1]), [])
                    finally:
                        release.set()
                    for run, expected in zip(runs, ("needs_review", "rejected")):
                        status, body = run.result()
                        self.assertEqual(status, 201, body)
                        self.assertEqual(json.loads(body)["status"], expected)
                        self.assertIsNone(json.loads(body)["receipt"])
                    self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0], 0)
            finally:
                server.shutdown()
                desk.join(4)

    def test_model_requests_scoped_refresh(self):
        fake = Scripted("refresh")
        row = AgentRun(self.store, fake).run(SAMPLES / "invoice_1001.txt")
        self.assertEqual(row["status"], "paid")
        self.assertEqual([b["reasoning"]["effort"] for b in fake.body[:6]],
                         ["low", "low", "low", "low", "medium", "medium"])
        calls = fake.calls
        self.assertEqual({t["name"] for t in fake.body[1]["tools"]},
                         {"read_inventory", "read_receipts", "read_source", "read_purchase_order"})
        self.assertEqual(calls, ["select_fields", "read_inventory", "report_findings", "get_validation_snapshot", "critique_decision",
                                 "read_inventory", "report_findings", "get_validation_snapshot", "critique_decision"])
        for request in fake.body:
            self.assertTrue(all(t["type"] == "function" for t in request.get("tools", [])))
            self.assertFalse(request["store"])
            self.assertFalse(request["parallel_tool_calls"])
        for request in fake.body[1:]:
            self.assertNotIn("Payment Terms: Net 15", json.dumps(request))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM payments").fetchone()[0], 1)

    def test_ambiguous_approval_cannot_pay(self):
        class DuplicateRecommendation(Scripted):
            def request(self, endpoint, body, retry=None):
                reply = super().request(endpoint, body, retry)
                if "tools" not in body:
                    reply["output"][0]["content"][0]["text"] = (
                        '{"recommendation":"hold","recommendation":"approve","reason":"Conflict"}'
                    )
                return reply

        row = AgentRun(self.store, DuplicateRecommendation()).run(SAMPLES / "invoice_1001.txt")
        self.assertEqual(row["status"], "needs_review")
        self.assertFalse(row["receipt"])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM payments").fetchone()[0], 0)

    def test_equal_subtotal_requires_new_citation(self):
        class SubtotalFirst(Scripted):
            def request(self, endpoint, body, retry=None):
                reply = super().request(endpoint, body, retry)
                if len(self.body) == 1:
                    tool = reply["output"][0]
                    args = json.loads(tool["arguments"])
                    args["total_line"] = 12
                    tool["arguments"] = json.dumps(args)
                return reply

        row = AgentRun(self.store, SubtotalFirst()).run(SAMPLES / "invoice_1001.txt")
        selections = [t["detail"] for t in self.store.trace(row["run_id"]) if t["event"] == "select_fields"]
        self.assertEqual([t["status"] for t in selections], ["repair", "verified"])
        self.assertEqual([t["selection"]["total_line"] for t in selections], [12, 14])
        self.assertEqual(row["status"], "paid")

    def test_new_invoice_reaches_agent_and_checks_order(self):
        for po, expected in (("PO-99", "needs_review"), ("PO-41", "paid")):
            path = Path(self.work.name) / (po + ".txt")
            path.write_bytes(verified(SAMPLES / "invoice_1001.txt")[0] + f"\nPurchase order: {po}".encode())
            fake = Scripted()
            row = AgentRun(self.store, fake).run(path)
            self.assertIn(po, json.dumps(fake.body[0]))
            self.assertEqual(row["status"], expected)
            self.assertEqual(bool(row["receipt"]), expected == "paid")

    def test_bad_tool_and_unsupported_source(self):
        fake = Scripted("badtool")
        invalid = AgentRun(self.store, fake).run(ROOT / "issuer/README.md")
        self.assertIsNone(invalid["invoice"])
        self.assertIsNone(invalid["receipt"])
        self.assertFalse(fake.body)
        row = AgentRun(self.store, fake).run(SAMPLES / "invoice_1001.txt")
        self.assertEqual(row["status"], "needs_review")
        self.assertEqual(row["findings"][0]["code"], "reasoner_unavailable")
        self.assertIsNone(row["receipt"])

    def test_repair_then_revalidate(self):
        with self.store.atomic():
            self.store.db.execute("UPDATE inventory SET quantity=1 WHERE sku='widgetb'")
        run = AgentRun(self.store)
        row = run.run(SAMPLES / "invoice_1012.txt")
        self.assertEqual(run.extraction["change"]["after"], "$3,500.00")
        self.assertEqual([f["code"] for f in row["findings"]], ["insufficient_stock"])
        self.assertEqual(row["status"], "rejected")
        self.assertIsNone(row["receipt"])

    def test_second_total_currency_and_supplier(self):
        path = SAMPLES / "invoice_1001.txt"
        raw = verified(path)[0].replace(b"Vendor:", b"Supplier:").replace(b"Total Amount:", b"Balance payable:")
        self.assertEqual(parse(path, raw).vendor, "Widgets Inc.")
        self.assertEqual(parse(path, raw + b"\nCurrency: CAD").currency, "CAD")
        self.assertTrue(parse(path, raw + b"\nCorrected Total: $5,100.00").source_warnings)

    def test_secret_boundary(self):
        key = Path(self.work.name) / "test"
        key.write_text("sample")
        key.chmod(0o600)
        with patch.dict(os.environ, {"FIXTURE_FILE": str(key)}):
            self.assertEqual(credential("FIXTURE"), "sample")
            key.chmod(0o644)
            with self.assertRaises(Unavailable):
                credential("FIXTURE")

    def test_private_file_errors_expose_no_values_or_paths(self):
        path = Path(self.work.name) / "private-example"
        link = path.with_name("linked-example")
        link.symlink_to(path)
        for bad in (b"bad-fixture-\xff", b"X" * 4097, b"bad-fixture-\x00", b"bad-fixture-\nsecond"):
            path.write_bytes(bad)
            path.chmod(0o600)
            with self.subTest(length=len(bad)), patch.dict(os.environ, {
                "XAI_API_KEY_FILE": str(path), "XAI_API_KEY": ""
            }):
                with self.assertRaises(Unavailable) as caught:
                    credential("XAI_API_KEY")
                self.assertNotIn(str(path), str(caught.exception))
                self.assertNotIn("bad-fixture", str(caught.exception))
        path.write_text("local-fixture")
        with patch.dict(os.environ, {"FIXTURE_FILE": str(link)}):
            with self.assertRaises(Unavailable):
                credential("FIXTURE")
        with patch.dict(os.environ, {"FIXTURE_FILE": str(path), "FIXTURE": "conflict"}):
            with self.assertRaises(Unavailable):
                credential("FIXTURE")

    def test_atomic_payment_recovery(self):
        flow = Workflow(self.store)
        self.store.db.execute("""CREATE TRIGGER simulate_storage_error BEFORE INSERT ON outcomes
            BEGIN SELECT RAISE(ABORT, 'simulated storage error'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated storage error"):
            flow.run([SAMPLES / "invoice_1001.txt"])
        for table in ("payments", "approvals", "outcomes"):
            self.assertEqual(self.store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.store.db.execute("DROP TRIGGER simulate_storage_error")
        self.assertEqual(flow.run([SAMPLES / "invoice_1001.txt"])[0]["status"], "paid")

class IntakeAgentTests(unittest.TestCase):
    """Inject controlled model answers. All parsing, storage, graph edges and payments run normally."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.store = Store(self.folder / "agent.db")
        self.addCleanup(self.store.close)

    def review(self, number, amount, notes="", mapping=None, dispute=None, quote=None, confidence=.99):
        from invoice_demo.providers import JEV
        class Answers(Scripted):
            def request(self, endpoint, body, retry=None):
                if endpoint == JEV:
                    values = {"unambiguous":.96, "identified":.95, "cancelled":.96 if dispute else .01,
                              "redirect":.01, "total":confidence, "pressure":.01}
                    return dict(model="jev-fixture", answers={k:dict(type="noul", noul=values[k]) for k in body["questions"]})
                result = super().request(endpoint,body,retry)
                call = result["output"][0]
                args = None
                if call.get("name") == "map_layout":
                    args = dict(action="map", labels=json.dumps(mapping),reason="The extra label is metadata")
                elif call.get("name") == "select_fields":
                    args = dict(action="accept",vendor_line=1,total_line=1,due_line=1,reason="Exact fields")
                elif call.get("name") == "report_findings" and "resolution" in body["tools"][-1]["parameters"]["properties"]:
                    args = dict(status="clear",resolution=dispute,quote=quote,reason="Inspected the original notes")
                if args:
                    call["arguments"] = json.dumps(args)
                return result
        fake=Answers()
        fake.keys={JEV:None}
        data=dict(invoice_number=f"INV-{number}",vendor="A new supplier",currency="USD",due_date="2027-01-30",
                  notes=notes,total=amount,line_items=[dict(item="WidgetA",quantity=1,unit_price=amount)])
        if mapping:
            data[next(iter(mapping))]="Office"
        path=self.folder / f"{number}.json"
        path.write_text(json.dumps(data))
        row=AgentRun(self.store,fake).run(path)
        trace=self.store.trace(row["run_id"])
        first=next((p for p in fake.body if p.get("tool_choice")=={"type":"function","name":"select_fields"}),None)
        if first:
            self.assertNotIn("total_supported",json.dumps(first["input"]))
        return row, [e["event"] for e in trace]

    def test_mapping_only_changes_labels(self):
        row,events=self.review(8400,250,mapping={"team":"metadata"})
        self.assertEqual(row["status"],"paid",row["findings"])
        self.assertIn("map_layout",events)
        self.assertEqual(row["invoice"]["total_cents"],25000)
        row,events=self.review(8401,250,mapping={"balance_due":"total"})
        self.assertIsNone(row["receipt"])
        self.assertNotIn("layout_check",events)
        self.assertNotIn("read_inventory",events)

    def test_threshold_extra_read_and_single_receipt(self):
        for n,amount,reads in [(8402,10000,1),(8403,10000.01,2)]:
            row,events=self.review(n,amount)
            self.assertEqual(events.count("read_inventory"),reads,events)
            self.assertEqual(row["status"],"paid",row["findings"])
            self.assertEqual(events.count("vp_scrutiny"),reads-1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM payments").fetchone()[0],2)

    def test_independent_challenge_must_use_the_actual_source(self):
        legitimate="Only the duplicate copy was cancelled. The original remains payable."
        for n,note,quote,expected in [(8404,legitimate,legitimate,"paid"),
                                      (8405,"This amount was settled yesterday.",legitimate,"needs_review")]:
            row,events=self.review(n,250,note,dispute="dismissed",quote=quote)
            self.assertEqual(row["status"],expected,row["findings"])
            self.assertEqual(events.count("challenge_routed"),1)
            self.assertEqual(events.count("challenge_resolved"),1)
            self.assertEqual(events.count("read_inventory"),2)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM payments").fetchone()[0],1)

    def test_reconciled_total_does_not_keep_the_original_objection(self):
        row,events=self.review(8406,250,"Bank details unchanged.",confidence=.15)
        self.assertEqual(row["status"],"paid",row["findings"])
        self.assertEqual(events.count("select_fields"),2)
        self.assertIn("total_rechecked",events)
