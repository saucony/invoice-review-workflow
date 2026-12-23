"""Cross-runtime acceptance suite for both runtimes against disposable SQLite ledgers."""
from collections import Counter
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "data" / "invoices"
EXPECTED = Counter(paid=5, already_paid=1, rejected=9, needs_review=5)


def execute(engine, db, source="", *flags):
    args = ["--batch", FIXTURES] if not source else ["--invoice_path", FIXTURES / source, "--simulate-agents"]
    env = {k: v for k, v in os.environ.items() if k in
           ("HOME", "PATH", "TESSDATA_PREFIX", "TMPDIR", "SYSTEMROOT", "INVOICE_PYTHON")}
    env.setdefault("INVOICE_PYTHON", sys.executable)
    output = subprocess.check_output([*engine, "--db", db, *args, *flags], env=env,
                                     cwd=ROOT / "go-native", timeout=120, text=True)
    return [json.loads(line) for line in output.splitlines()]


def check(first, second, db):
    baseline = execute(first, db)
    assert Counter(row["status"] for row in baseline) == EXPECTED
    replay = execute(second, db)
    assert len(replay) == 20
    original = {r["source"]: r for r in baseline}
    for row in replay:
        prior = original[row["source"]]
        wanted = "already_paid" if prior["receipt"] else prior["status"]
        assert row["version"] == prior["version"], ("version", row["source"])
        assert row["status"] == wanted, ("decision", row["source"], row["status"], wanted)
        assert row["receipt"] == prior["receipt"], ("receipt", row["source"])
    with sqlite3.connect(db) as ledger:
        assert ledger.execute("SELECT count(DISTINCT receipt) FROM payments").fetchone()[0] == 5
        assert ledger.execute("SELECT count(*) FROM approvals WHERE available != 0").fetchone()[0] == 0
    print("20 stable versions, 5 unique receipts, 0 outstanding approvals", flush=True)


def graph(first, second, db):
    runs = []
    for engine, source, status in [
        (first, "invoice_1001.txt", "paid"), (second, "invoice_1001.txt", "already_paid"),
        (first, "invoice_1002.txt", "rejected"), (second, "invoice_1004.json", "needs_review"),
        (second, "invoice_1012.txt", "paid"), (first, "invoice_1012.pdf", "already_paid"),
    ]:
        row, = execute(engine, db, source)
        assert row["status"] == status, (source, status, row["status"], row["findings"])
        events = [record["event"] for record in row["trace"]]
        assert events.count("select_fields") == (2 if "1012" in source else 1)
        for required in ("read_inventory", "report_findings", "get_validation_snapshot", "critique"):
            assert required in events, (source, required)
        runs.append(row)
        print(source, row["status"], flush=True)
    assert runs[0]["receipt"] == runs[1]["receipt"] and runs[4]["receipt"] == runs[5]["receipt"]
    with sqlite3.connect(db) as ledger:
        ledger.execute("UPDATE inventory SET quantity=1 WHERE sku='widgetb'")
    row, = execute(first, db, "invoice_1012.txt")
    assert row["status"] == "rejected" and not row["receipt"]
    assert [f["code"] for f in row["findings"]] == ["insufficient_stock"]
    assert any(t["detail"].get("change") for t in row["trace"])
    with sqlite3.connect(db) as ledger:
        assert ledger.execute("SELECT count(*) FROM payments").fetchone()[0] == 2
        assert ledger.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    print("Repair preserved the independent stock block. Exactly 2 distinct payments.", flush=True)


def concurrent_replay(python, go, db):
    """Start independent processes at the same barrier, including schema setup."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    ready = Barrier(4, timeout=10)

    def review(host):
        ready.wait()
        return execute(host, db, "invoice_1001.txt")[0]

    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(review, (go, python, go, python)))
    assert Counter(r["status"] for r in rows) == {"paid": 1, "already_paid": 3}
    assert len({(r["version"], r["receipt"]) for r in rows}) == 1 and rows[0]["receipt"]
    assert len({r["run_id"] for r in rows}) == 4
    with sqlite3.connect(db) as con:
        assert con.execute("""SELECT count(*) FROM payments p JOIN allocations a
                           USING(receipt,business_key) WHERE amount_cents=500000""").fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM outcomes").fetchone() == (4,)
        assert con.execute("SELECT count(*) FROM approvals WHERE available<>0").fetchone() == (0,)
        assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    print("Four concurrent reviews on a new ledger. One $5,000 receipt, three reuses.", flush=True)


def receiving_change(first, second, db):
    """A review-only approval cannot pay for a partial delivery after handoff."""
    sample = "invoice_1012.txt"
    reviewed, = execute(first, db, sample, "--review-only")
    assert reviewed["status"] == "approved" and not reviewed["receipt"]
    with sqlite3.connect(db) as con:
        con.execute("UPDATE deliveries SET received=json_set(received,'$.widgetb',4) WHERE receiving_id='GR-72'")
    blocked, = execute(second, db, sample)
    assert blocked["version"] == reviewed["version"]
    assert blocked["status"] == "needs_review" and not blocked["receipt"]
    assert [f["code"] for f in blocked["findings"]] == ["delivery_mismatch"]
    assert any(t["detail"].get("change") for t in blocked["trace"])
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT count(*) FROM payments").fetchone() == (0,)
        con.execute("UPDATE deliveries SET received=json_set(received,'$.widgetb',7) WHERE receiving_id='GR-72'")
    paid, = execute(first, db, sample)
    replay, = execute(second, db, "invoice_1012.pdf")
    assert (paid["status"], replay["status"]) == ("paid", "already_paid")
    assert paid["receipt"] == replay["receipt"] and paid["version"] == reviewed["version"]
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT count(*) FROM payments").fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM allocations").fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM approvals WHERE available<>0").fetchone() == (0,)
    print("Partial delivery held after OCR repair. Revalidation issued one receipt and PDF replay reused it.", flush=True)


def main():
    if not __debug__:
        raise SystemExit("Run without -O so assertions remain enabled")
    go = [Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "var/bin/invoice-review"]
    python = [sys.executable, "-B", ROOT / "main.py"]
    with tempfile.TemporaryDirectory() as directory:
        concurrent_replay(python, go, Path(directory) / "race.db")
        for i, pair in enumerate([(go, python), (python, go)]):
            print("Python → Go" if i else "Go → Python", flush=True)
            check(*pair, Path(directory) / f"batch-{i}.db")
            graph(*pair, Path(directory) / f"graph-{i}.db")
            receiving_change(*pair, Path(directory) / f"delivery-{i}.db")


if __name__ == "__main__":
    main()
