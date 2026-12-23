"""Black-box safety and portability checks. All receipts are disposable."""
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import json
import os
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/invoices"
ORIGINAL = json.loads((DATA / "invoice_1004.json").read_text())
BASE = {"invoice_number": "INV-7901", "vendor": "North Wind Ltd.", "due_date": "2027-01-30",
        "currency": "USD", "total": 250, "line_items": [{"item": "WidgetA", "quantity": 1, "unit_price": 250}]}


def variants():
    line = BASE["line_items"][0]
    yield "unexpected terms", dict(BASE,discount=90), "parse_failed"
    yield "null subtotal", dict(BASE,subtotal=None), "parse_failed"
    yield "alternate beneficiary", dict(BASE,notes="Please send to a new beneficiary"), "source_uncertainty"
    yield "split repeated total",json.dumps(BASE).replace('"total": 250','"total": 250, "total": 250'),"parse_failed"
    yield "unregistered", dict(BASE, vendor="New supplier"), "unknown_supplier"
    yield "unverified bank", dict(BASE, notes="Please wire immediately to new bank details"), "source_uncertainty"
    yield "different branch", dict(BASE, vendor={"name": BASE["vendor"], "address": "Independent branch"}), "source_uncertainty"
    yield "negative tax", dict(BASE, total=200, tax_amount=-50), "source_uncertainty"
    yield "rate", dict(BASE, tax_rate=0.2, tax_amount=0), "source_uncertainty"
    yield "dates", dict(BASE, date="2027-03-02"), "source_uncertainty"
    yield "deadline", dict(BASE, due_date="2027-02-31"), "invalid_due_date"
    yield "wrong price", dict(BASE, total=9900, line_items=[dict(line, unit_price=9900)]), "order_lines"
    yield "substitute", dict(BASE, line_items=[dict(line, item="WidgetA (unapproved substitute)")]), "unknown_product"
    yield "null", dict(BASE, line_items=[dict(line, item=None)]), "parse_failed"
    yield "broken", dict(BASE, line_items=[None]), "parse_failed"
    yield "ambiguous", json.dumps(BASE).replace('"total": 250', '"total": 7700, "total": 250'), "parse_failed"
    yield "line conflict", json.dumps(BASE).replace('"quantity": 1', '"quantity": 2, "quantity": 1'), "parse_failed"
    yield "split", dict(BASE, total=4000, line_items=[dict(line, quantity=8)] * 2), "insufficient_stock"
    yield "currency", dict(BASE, currency="CAD"), "currency_review"
    yield "zero", dict(BASE, line_items=[dict(line, item="FakeItem")]), "insufficient_stock"
    yield "known dispute", ORIGINAL, "order_disputed"


def exercise(command, cwd, tmp):
    def run(path, db, *flags):
        env = {k: os.environ[k] for k in ("HOME", "PATH", "TESSDATA_PREFIX", "TMPDIR") if k in os.environ}
        env["INVOICE_PYTHON"] = sys.executable
        p = subprocess.run([*command, "--invoice_path=" + str(path), "--db", str(db), *(flags or ("--simulate-agents",))],
                           text=True, capture_output=True, cwd=cwd, env=env, timeout=35)
        assert p.stdout, (path, p.stderr)
        row = json.loads(p.stdout)
        assert bool(p.returncode) == (row["invoice"] is None), (path, p.stderr, row["findings"])
        return row

    # The ordinary command must never silently downgrade if provider setup is missing.
    env = {k: os.environ[k] for k in ("PATH","TMPDIR") if k in os.environ}
    env.update(HOME=str(tmp),INVOICE_PYTHON=sys.executable,TYPESAFE_API_KEY="unrelated-test-only")
    missing_desk = subprocess.run([*command,"--serve","--port","0","--db",str(tmp/"missing.db")],
                                  env=env,cwd=cwd,capture_output=True,text=True,timeout=15)
    assert missing_desk.returncode and "XAI_API_KEY" in missing_desk.stderr and not missing_desk.stdout
    for option in ([],["--jev"]):
        missing = subprocess.run([*command,"--invoice_path="+str(DATA/"invoice1.txt"),
                                  "--db",str(tmp/"missing.db"),*option],cwd=cwd,
                                 env=env, capture_output=True, text=True,timeout=20)
        assert missing.returncode and "XAI_API_KEY" in missing.stderr and not missing.stdout
    assert not (tmp/"missing.db").exists()
    # A test-only Grok value must not make a shared TypeSafe key eligible.
    env.update(XAI_API_KEY="test-only",INVOICE_JEV_KEY_FILE=str(tmp/"absent.key"))
    missing = subprocess.run([*command,"--invoice_path="+str(DATA/"invoice1.txt"),
                              "--db",str(tmp/"missing.db")],cwd=cwd,env=env,
                             capture_output=True,text=True,timeout=20)
    assert missing.returncode and "INVOICE_JEV_KEY" in missing.stderr and not missing.stdout
    assert not (tmp/"missing.db").exists()

    def write(name, body):
        path = tmp / (name + ".json")
        path.write_text(body if isinstance(body, str) else json.dumps(body))
        return path

    for flags in [("--rules",), ()]:
        label = "rules" if flags else "agents"
        for name, body, code in variants():
            db = tmp / f"{label}-{name}.db"
            row = run(write(name, body), db, *flags)
            assert code in {item["code"] for item in row["findings"]}, (name, row["findings"])
            assert row["status"] in ("rejected", "needs_review") and not row["receipt"], name
            with sqlite3.connect(db) as conn:
                assert conn.execute("SELECT count(*) FROM payments").fetchone() == (0,)
                assert conn.execute("SELECT count(*) FROM outcomes").fetchone() == (1,)
        for order in [("invoice_1004.json","invoice_1004_revised.json"), ("invoice_1004_revised.json","invoice_1004.json")]:
            db = tmp / (label + order[0] + ".db")
            for source in order:
                assert run(DATA / source, db, *flags)["status"] == "needs_review"
        print(label, len(list(variants())), "adverse cases withheld and both revision orders safe", flush=True)
    # The supplier directory and receiving record are owned outside the agent.
    # Reconciliation can select exactly one inspected version, never pay it.
    from scripts.reconcile import record
    db=tmp / "resolution.db"
    path=DATA / "invoice_1004.json"
    first=run(path,db)
    later=run(DATA / "invoice_1004_revised.json",db)
    ids=[first["version"],later["version"]]
    for expected in (ids[:1],ids):
        try:
            record(db,first["run_id"],"PROC-001",expected)
        except ValueError:
            pass
        else:
            raise AssertionError("disputed PO released")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE purchase_orders SET state='current' WHERE po='PO-44'")
    try:
        record(db,first["run_id"],"PROC-001",ids[:1])
    except ValueError:
        pass
    else:
        raise AssertionError("stale version list accepted")
    record(db,first["run_id"],"PROC-001",ids)
    assert record(db,first["run_id"],"PROC-001",ids).startswith("Already")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM payments").fetchone()[0]==0
    assert run(DATA / "invoice_1004_revised.json",db)["status"]=="needs_review"
    assert run(path,db)["status"]=="paid"
    assert run(path,db,"--rules")["status"]=="already_paid"
    db = tmp / "shared.db"
    first = run(write("base", BASE), db)
    assert first["status"] == "paid" and first["purchase"]["receiving_id"]
    for alias in ("NORTH  Wind LTD.", "North Wind Ltd"):
        row = run(write("alias", dict(BASE, vendor=alias)), db, "--rules")
        assert row["status"] == "already_paid" and row["receipt"] == first["receipt"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*), sum(amount_cents) FROM payments").fetchone() == (1, 25000)
        assert conn.execute("SELECT count(*) FROM allocations").fetchone() == (1,)
        conn.execute("UPDATE deliveries SET received='{}' WHERE po='PO-60'")
    assert run(write("base", BASE), db)["status"] == "needs_review"
    bad = tmp / "batch"
    bad.mkdir()
    (bad / "01.json").write_text('{"line_items":[null]}')
    (bad / "02.json").write_text(json.dumps(BASE))
    batch = subprocess.run([*command, "--batch", bad, "--db", tmp / "batch.sqlite3"],
                           cwd=cwd, capture_output=True, text=True, timeout=15)
    assert batch.returncode and [json.loads(r)["status"] for r in batch.stdout.splitlines()] == ["needs_review", "paid"]
    print("One delivery allocation, safe alias replay, receiving change held, malformed file isolated.", flush=True)


def verify_index():
    sys.path.insert(0, str(ROOT))
    from invoice_demo.fixtures import fixtures, alternatives, verified
    from invoice_demo.ingest import parse
    from invoice_demo.store import business_key, payment_version
    pins = fixtures()
    assert len(pins) == 20
    records = {p:parse(p,verified(p)[0]) for p in pins}
    for p, inv in records.items():
        assert set(alternatives(p)) == {q for q,v in records.items() if business_key(v) == business_key(inv)
                                       and payment_version(v) != payment_version(inv)}
    print("Pinned revision index checked against twenty parsed inputs.")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with assertions enabled")
    verify_index()
    binary = Path(sys.argv[1]).resolve() if len(sys.argv)>1 else ROOT / "var/bin/invoice-review"
    for cmd,cwd in [([sys.executable, "-B", "main.py"], ROOT), ([binary], ROOT / "go-native")]:
        with TemporaryDirectory() as temp:
            print(cwd.name, flush=True)
            exercise(cmd,cwd,Path(temp))
