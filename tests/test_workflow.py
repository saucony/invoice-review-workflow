from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from invoice_demo.contracts import cents, ParseError
from invoice_demo.dashboard import detail, queue
from invoice_demo.reasoning import GrokReasoner
from invoice_demo.store import Store
from invoice_demo.workflow import DraftDecision, Workflow


FIXTURES = Path(__file__).resolve().parents[1] / "data" / "invoices"


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "test.sqlite3"
        self.store = Store(self.path)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.store.close)
        self.workflow = Workflow(self.store)

    def test_only_empty_ledgers_receive_demo_suppliers(self):
        path = Path(self.temp.name) / "buyer.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript((FIXTURES.parents[1] / "go-native/ledger.sql").read_text())
            db.execute("INSERT INTO suppliers VALUES ('custom','A','B',1)")
        with closing(Store(path)) as buyer:
            self.assertEqual([x[0] for x in buyer.db.execute("SELECT slug FROM suppliers")], ["custom"])
            for table in ("purchase_orders", "deliveries", "supplier_addresses"):
                self.assertEqual(buyer.db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)
        with self.store.db as db:
            db.execute("UPDATE supplier_addresses SET address='Updated' WHERE supplier_id='ACME/S01'")
            db.execute("DELETE FROM deliveries WHERE po='PO-41'")
        with closing(Store(self.path)) as again:
            address = again.db.execute("SELECT address FROM supplier_addresses WHERE supplier_id='ACME/S01'")
            self.assertEqual(address.fetchone()[0], "Updated")
            self.assertIsNone(again.db.execute("SELECT 1 FROM deliveries WHERE po='PO-41'").fetchone())

    def test_payment_consumes_delivery_once_without_shipping_inventory(self):
        before = self.store.inventory_for({"widgeta", "widgetb"})
        paid = self.workflow.run([FIXTURES / "invoice_1001.txt"])[0]
        self.assertEqual(paid["status"], "paid")
        with self.store.db as db:
            # A later import maps the paid goods receipt to a different order.
            db.execute("UPDATE deliveries SET receiving_id='GR-new' WHERE po='PO-41'")
            db.execute("UPDATE deliveries SET receiving_id='GR-61' WHERE po='PO-46'")
        other = self.workflow.run([FIXTURES / "invoice_1006.csv"])[0]
        self.assertIn("delivery_allocated", [f["code"] for f in other["findings"]])
        self.assertEqual(other["status"], "needs_review")
        self.assertIsNone(other["receipt"])
        self.assertEqual(self.store.inventory_for({"widgeta", "widgetb"}), before)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM payments").fetchone()[0], 1)

    def test_batch_is_reconciled_before_payment(self):
        rows = self.workflow.run(sorted(FIXTURES.iterdir()))
        actual = {row["source"]: row["status"] for row in rows}
        expected = {
            "invoice_1001.txt": "paid", "invoice_1002.txt": "rejected",
            "invoice_1003.txt": "rejected", "invoice_1004.json": "needs_review",
            "invoice_1004_revised.json": "needs_review", "invoice_1005.json": "rejected",
            "invoice_1006.csv": "paid", "invoice_1007.csv": "rejected",
            "invoice_1008.txt": "rejected", "invoice_1009.json": "rejected",
            "invoice_1010.txt": "paid", "invoice_1011.pdf": "paid",
            "invoice_1011.txt": "already_paid", "invoice_1012.pdf": "needs_review",
            "invoice_1012.txt": "needs_review", "invoice_1013.json": "rejected",
            "invoice_1013.pdf": "rejected", "invoice_1014.xml": "needs_review",
            "invoice_1015.csv": "paid", "invoice_1016.json": "rejected",
        }
        self.assertEqual(actual, expected)
        receipts = self.store.db.execute("SELECT count(*) FROM payments").fetchone()[0]
        self.assertEqual(receipts, 5)
        by_source = {row["source"]: row for row in rows}
        pdf, text = by_source["invoice_1011.pdf"], by_source["invoice_1011.txt"]
        self.assertNotEqual(pdf["source_sha256"], text["source_sha256"])
        self.assertEqual(pdf["receipt"], text["receipt"])
        self.assertIn("total_mismatch", [f["code"] for f in by_source["invoice_1007.csv"]["findings"]])

    def test_retried_payment_after_committed_receipt(self):
        doc = self.workflow.ingest(FIXTURES / "invoice_1001.txt")
        original = self.workflow.review(doc, review_only=False)
        replay = self.store.commit_mock_payment(doc.invoice, original["version"], doc.run_id)
        self.assertEqual(replay.status, "already_paid")
        self.assertEqual(replay.receipt, original["receipt"])
        review = self.workflow.run([FIXTURES / "invoice_1001.txt"], review_only=True)[0]
        self.assertEqual((review["status"], review["receipt"]), ("already_paid", original["receipt"]))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM payments").fetchone()[0], 1)

    def test_payment_and_review_outcome_commit_together(self):
        source = FIXTURES / "invoice_1001.txt"
        self.store.db.execute("""
            CREATE TRIGGER fixture_reject_outcome
            BEFORE INSERT ON outcomes
            BEGIN
                SELECT RAISE(ABORT, 'synthetic outcome storage failure');
            END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic outcome storage failure"):
            self.workflow.run([source])

        with closing(Store(self.path)) as reader:
            self.assertEqual(reader.db.execute("SELECT count(*) FROM payments").fetchone()[0], 0)
            self.assertIsNone(reader.db.execute("SELECT 1 FROM audit WHERE event='commit_result'").fetchone())
            self.assertEqual(reader.recent_runs(), [])

        self.store.db.execute("DROP TRIGGER fixture_reject_outcome")
        paid, = self.workflow.run([source])
        replay, = self.workflow.run([source])
        self.assertEqual((paid["status"], replay["status"]), ("paid", "already_paid"))
        self.assertEqual(paid["receipt"], replay["receipt"])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM payments").fetchone()[0], 1)
        self.assertEqual(len(self.store.recent_runs()), 2)

    def test_version_without_approval_is_refused(self):
        doc = self.workflow.ingest(FIXTURES / "invoice_1001.txt")
        review = self.workflow.review(doc, review_only=True)
        self.assertEqual(review["status"], "approved")
        self.assertIsNone(review["receipt"])
        rendered = queue([review], "")
        self.assertIn("Awaiting mock payment", rendered)
        self.assertNotIn('class="status success"', rendered)
        denied = self.store.commit_mock_payment(doc.invoice, review["version"], doc.run_id)
        self.assertIsNone(denied.receipt)
        self.assertEqual(denied.status, "needs_review")

    def test_disputed_order_cannot_pay_even_before_second_copy_arrives(self):
        original = self.workflow.run([FIXTURES / "invoice_1004.json"])[0]
        revised = self.workflow.run([FIXTURES / "invoice_1004_revised.json"])[0]
        self.assertEqual(original["status"], "needs_review")
        self.assertIn("order_disputed", [f["code"] for f in original["findings"]])
        self.assertEqual(revised["status"], "needs_review")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM payments").fetchone()[0], 0)

    def test_current_case_exposes_competing_document_amounts_and_lines(self):
        original, revision = self.workflow.run([
            FIXTURES / "invoice_1004.json", FIXTURES / "invoice_1004_revised.json",
        ])
        versions = self.store.competing_versions(original["source_sha256"], original["source"])
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["sources"], [{
            "name": revision["source"], "sha256": revision["source_sha256"],
        }])
        page = detail(original, self.store.trace(original["run_id"]), versions)
        for evidence in ("Competing invoice versions", revision["source"], "$1,890.00",
                         "$5,940.00", "GadgetX · 5 × $750.00", "Revision label"):
            self.assertIn(evidence, page)
        self.assertIsNone(original["receipt"])
        self.assertIsNone(revision["receipt"])

        duplicate, = self.workflow.run([FIXTURES / "invoice_1001.txt"], review_only=True)
        self.assertEqual(self.store.competing_versions(duplicate["source_sha256"], duplicate["source"]), [])

    def test_old_case_can_be_opened_by_run_id_after_leaving_queue_window(self):
        source = FIXTURES / "invoice_1001.txt"
        first, = self.workflow.run([source])
        for _ in range(100):
            self.workflow.run([source], review_only=True)
        self.assertNotIn(first["run_id"], {row["run_id"] for row in self.store.recent_runs()})
        case = self.store.get_run(first["run_id"])
        self.assertEqual((case["run_id"], case["receipt"]), (first["run_id"], first["receipt"]))

    def test_concurrent_replay_uses_one_receipt(self):
        source = FIXTURES / "invoice_1001.txt"

        def process():
            with closing(Store(self.path)) as worker_store:
                return Workflow(worker_store).run([source])[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [job.result() for job in (pool.submit(process), pool.submit(process))]
        self.assertCountEqual([row["status"] for row in results], ["paid", "already_paid"])
        self.assertEqual(results[0]["receipt"], results[1]["receipt"])

    def test_recommender_cannot_override_blockers(self):
        class PermissiveReasoner:
            name = "test_adapter"

            def recommend(self, invoice, findings):
                return DraftDecision("approve", "Test proposal approves irrespective of the findings")

        workflow = Workflow(self.store, PermissiveReasoner())
        rejected, held = workflow.run([FIXTURES / "invoice_1002.txt", FIXTURES / "invoice_1014.xml"])
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(held["status"], "needs_review")
        self.assertIsNone(rejected["receipt"])
        self.assertIsNone(held["receipt"])
        events = [item["event"] for item in self.store.trace(rejected["run_id"])]
        self.assertIn("revised_proposal", events)
        self.assertIn("not_released", events)

    def test_approval_rechecks_after_conflicting_version_arrives(self):
        doc = self.workflow.ingest(FIXTURES / "invoice_1004.json")
        version = self.workflow.review(doc, review_only=True)["version"]
        with self.store.db:
            self.store.record_approval(doc.invoice, version, doc.run_id)
        self.workflow.ingest(FIXTURES / "invoice_1004_revised.json")
        result = self.store.commit_mock_payment(doc.invoice, version, doc.run_id)
        self.assertEqual(result.status, "needs_review")
        self.assertIsNone(result.receipt)

    def test_approval_rechecks_stock_inside_payment_transaction(self):
        doc = self.workflow.ingest(FIXTURES / "invoice_1001.txt")
        version = self.workflow.review(doc, review_only=True)["version"]
        with self.store.db:
            self.store.record_approval(doc.invoice, version, doc.run_id)
            self.store.db.execute("UPDATE inventory SET quantity=0 WHERE sku=?", ("widgeta",))
        declined = self.store.commit_mock_payment(doc.invoice, version, doc.run_id)
        self.assertEqual(declined.status, "needs_review")
        self.assertIsNone(declined.receipt)
        recheck = next(item for item in self.store.trace(doc.run_id) if item["event"] == "recheck_inventory")
        self.assertIn("insufficient_stock", [finding["code"] for finding in recheck["detail"]["findings"]])
        with self.store.db:
            self.store.db.execute("UPDATE inventory SET quantity=15 WHERE sku=?", ("widgeta",))
        replay = self.store.commit_mock_payment(doc.invoice, version, doc.run_id)
        self.assertEqual(replay.status, "needs_review")
        self.assertIsNone(replay.receipt)

    def test_bad_input_is_preserved_as_a_review_item(self):
        bad = Path(self.temp.name) / "malformed.json"
        bad.write_text("{")
        result = self.workflow.run([bad])[0]
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["findings"][0]["code"], "parse_failed")
        self.assertIsNone(result["receipt"])
        with self.assertRaises(ParseError):
            cents("1,2.34")

    def test_grok_transport_performs_one_scoped_lookup(self):
        doc = self.workflow.ingest(FIXTURES / "invoice_1001.txt")
        calls = []

        def fake_post(payload, key):
            calls.append(payload)
            if len(calls) == 1:
                return {"choices": [{"message": {"tool_calls": [
                    {"id": "lookup", "type": "function",
                     "function": {"name": "get_validation_snapshot", "arguments": "{}"}}
                ]}}]}
            return {"choices": [{"message": {"content": json.dumps({
                "recommendation": "approve", "reason": "No findings in the synthetic snapshot",
            })}}]}

        with patch.dict("os.environ", {"XAI_API_KEY": "fake-key"}):
            outcome = GrokReasoner(model="mock", post=fake_post).recommend(doc.invoice, [])
        self.assertEqual(outcome.tools_used, ("get_validation_snapshot",))
        self.assertEqual([row["function"]["name"] for row in calls[0]["tools"]], ["get_validation_snapshot"])
        self.assertEqual(calls[1]["tool_choice"], "none")
        self.assertEqual(calls[1]["messages"][-1]["tool_call_id"], "lookup")
        self.assertNotIn(doc.invoice.vendor, json.dumps(calls))
        self.assertNotIn(doc.invoice.number, json.dumps(calls))

    def test_unknown_model_lookup_is_not_called(self):
        doc = self.workflow.ingest(FIXTURES / "invoice_1001.txt")
        payloads = []

        def fake_post(payload, key):
            payloads.append(payload)
            return {"choices": [{"message": {"tool_calls": [
                {"id": "unexpected", "type": "function",
                 "function": {"name": "unknown_lookup", "arguments": "{}"}}
            ]}}]}

        with patch.dict("os.environ", {"XAI_API_KEY": "fake-key"}):
            outcome = GrokReasoner(model="mock", post=fake_post).recommend(doc.invoice, [])
        self.assertEqual(outcome.recommendation, "hold")
        self.assertEqual(len(payloads), 1)

    def test_modified_source_is_held_before_external_reasoning(self):
        class UnexpectedReasoner:
            name = "must_not_run"

            def recommend(self, invoice, findings):
                raise AssertionError("A modified fixture must not reach external reasoning")

        source = FIXTURES / "invoice_1001.txt"
        outcome = Workflow(self.store, UnexpectedReasoner()).run(
            [source], fixture_digests={source: "invalid"},
        )[0]
        self.assertEqual(outcome["status"], "needs_review")
        self.assertEqual(outcome["findings"][0]["code"], "parse_failed")


if __name__ == "__main__":
    unittest.main()
