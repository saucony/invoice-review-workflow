"""Paired contract test for the 20 original documents. No provider connections."""
from collections import Counter
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from prove import ROOT, FIXTURES, execute

# The supplier scenarios are test oracles, never application routing inputs.
ORDINARY = {"1001.txt","1006.csv","1010.txt","1011.pdf","1015.csv"}
REVIEW = {"1004.json","1004_revised.json","1014.xml"}
REPAIR = {"1012.pdf","1012.txt"}
EXPECTED = {
    "1002.txt":{"insufficient_stock","vp_review"},
    "1003.txt":{"insufficient_stock","invalid_due_date"},
    "1004.json":{"invoice_revision","order_disputed"},
    "1004_revised.json":{"invoice_revision","order_disputed"},
    "1008.txt":{"unknown_product"},
    "1009.json":{"invalid_line"},
    "1014.xml":{"currency_review"},
    "1016.json":{"unknown_product"},
}
TOOLS = {"select_fields","read_inventory","report_findings","get_validation_snapshot"}


def expected(name, graph):
    if name in ORDINARY or (graph and name=="1012.pdf"):
        return "paid"
    if name=="1011.txt" or (graph and name=="1012.txt"):
        return "already_paid"
    if name in REVIEW or name in REPAIR:
        return "needs_review"
    return "rejected"


def evaluation(engine, db, graph):
    if graph:
        results = [execute(engine,db,path.name)[0] for path in sorted(FIXTURES.iterdir())
                   if path.name.startswith("invoice_")]
    else:
        results = execute(engine,db)
    assert len(results)==20 and len({row["source"] for row in results})==20
    summary={}
    for row in results:
        name=row["source"].removeprefix("invoice_")
        codes={f["code"] for f in row["findings"]}
        assert row["status"]==expected(name,graph),(name,row["status"],codes)
        assert EXPECTED.get(name,set())<=codes,(name,codes)
        assert bool(row["receipt"])==(row["status"] in ("paid","already_paid"))
        if graph:
            calls=[t["detail"] for t in row["trace"] if t["detail"].get("call_id")]
            assert {c["tool"] for c in calls}==TOOLS, (name,[c["tool"] for c in calls])
            assert len({c["call_id"] for c in calls})==len(calls)
            assert all(c["result_id"]==c["call_id"] for c in calls)
            extract = [c for c in calls if c["tool"]=="select_fields"][-1]
            read, report, review = calls[-3:]
            assert report["source_call"] == extract["call_id"]
            assert report["lookup_id"] == read["call_id"]
            assert report["stock"] == read["evidence"]["stock"]
            assert report["purchase"] == read["evidence"]["purchase"]
            assert review["evidence"]["report"] == report
            assert extract["version"] == report["version"] == row["version"]
            assert review["evidence"]["amount_cents"] == row["invoice"]["total_cents"]
            assert review["evidence"]["vp_limit_cents"] == 1_000_000
            if name in REPAIR:
                assert any(c.get("change") for c in calls)
        summary[name]=(row["status"],row["version"],sorted(codes))
    with sqlite3.connect(db) as c:
        for table in ("payments","allocations"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]==5+graph
        assert c.execute("SELECT count(*) FROM jobs").fetchone()==(0,)
        assert c.execute("SELECT count(*) FROM approvals WHERE available!=0").fetchone()==(0,)
    return summary


def main():
    binary=Path(sys.argv[1]).resolve() if len(sys.argv)>1 else ROOT/"var/bin/invoice-review"
    with tempfile.TemporaryDirectory() as directory:
        records={}
        for host,cmd in (("go",[binary]),("python",[sys.executable,"-B",ROOT/"main.py"])):
            for graph in (False,True):
                mode="agent simulation" if graph else "rules"
                cases=evaluation(cmd,Path(directory)/f"{host}-{int(graph)}.db",graph)
                if mode in records:
                    assert records[mode]==cases, [k for k,v in cases.items() if records[mode][k]!=v]
                records[mode]=cases
                print(json.dumps(dict(runtime=host,mode=mode,outcomes=Counter(v[0] for v in cases.values()))),flush=True)
        assert {k for k,v in records["rules"].items() if records["agent simulation"][k]!=v}==REPAIR


if __name__=="__main__":
    if not __debug__:
        raise SystemExit("Run without -O")
    main()
