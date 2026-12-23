"""Start each local server without credentials and verify the UI/API contract."""
import contextlib
from html import unescape
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlparse, urlencode
import sqlite3
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parents[1]


@contextlib.contextmanager
def local_server(cmd, db, secure=False, product=False):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "TMPDIR", "HOME", "INVOICE_PYTHON", "TESSDATA_PREFIX")}
    env.setdefault("INVOICE_PYTHON", sys.executable)
    if secure:
        env["REVIEWER_KEY"] = "synthetic-test-only"
    env["HOME"] = str(db.parent)
    env["INVOICE_INBOX"] = str(db.parent / "arrival-tests")
    flags = ["--simulate-agents"]
    if product:
        # Inspect the real product surface without ever submitting a model request.
        env["XAI_API_KEY"] = "local-test-only-no-inference"
        flags = []
    child = subprocess.Popen([*cmd, "--db", db, "--serve", *flags, "--port", "0"], cwd=ROOT / "go-native",
                             env=env, stdout=subprocess.PIPE, stderr=None if os.getenv('INVOICE_TEST_LOG') else subprocess.DEVNULL, text=True)
    try:
        line = child.stdout.readline()
        assert line.startswith("Invoice review at http://127.0.0.1:"), line
        yield urlparse(line.split()[-1]).port
    finally:
        child.terminate()
        child.wait(timeout=10)
        child.stdout.close()


def exercise(port, db, secure=False, discrepancy=False, product=False):
    def request(path, code=200, data=None, **headers):
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=30)) as conn:
            body = data if isinstance(data, bytes) or data is None else json.dumps(data).encode()
            conn.request("GET" if body is None else "POST", path, body, {"Content-Type": "application/json", **headers})
            resp = conn.getresponse()
            text = resp.read().decode()
            assert resp.status == code, (path, code, resp.status, text[:80])
            if resp.status < 300:
                assert "no-store" in resp.getheader("Cache-Control", "")
                assert "frame-ancestors 'none'" in resp.getheader("Content-Security-Policy", "")
            return json.loads(text) if code < 300 and path.startswith("/api/") else text

    def form(path,params,code=303):
        return request(path,code,urlencode(params).encode(),Origin=f"http://127.0.0.1:{port}",
                       **{"Content-Type":"application/x-www-form-urlencoded"})

    def act(run_id,seq,action,code=303,**extra):
        args=dict(run_id=run_id,sequence=seq,action=action,owner="Receiving",note="Check <delivery> evidence")
        return form("/cases",dict(args,**extra),code)

    if product:
        home = request("/")
        assert "Run live review" in home and "Three Grok agents" in home and "Web search disabled" in home
        assert 'action="/runs/grok"' in home and "Metered provider calls" in home
        assert "/runs/simulate" not in home and "Run 20 samples" not in home and "test simulation" not in home
        assert "local-test-only-no-inference" not in home
        assert "New arrivals trigger metered review" in home and "scripted replies" not in home
        request("/api/runs/simulate",404,{"fixture":"invoice_1001.txt"})
        request("/api/runs",404,{})
        assert not request("/api/runs")
        return
    if discrepancy:
        home = request("/")
        assert "Test mode" in home and "Run test simulation" in home and "Run live review" not in home
        request("/api/runs/grok", 503, {"fixture":"invoice_1001.txt"})
        assert not request("/api/runs")
        sample = {"fixture":"invoice_1001.txt"}
        reviewed = request("/api/runs/simulate",201, dict(sample, review_only=True))
        assert reviewed["status"]=="approved" and reviewed["receipt"] is None
        with sqlite3.connect(db) as con:
            con.execute("UPDATE deliveries SET received=json_set(received,'$.widgeta',7) WHERE po='PO-41'")
        blocked = request("/api/runs/simulate",201,sample)
        assert [f["code"] for f in blocked["findings"]]==["delivery_mismatch"]
        assert blocked["status"]=="needs_review" and not blocked["receipt"]
        html = request("/runs/"+blocked["run_id"])
        assert "Ask Receiving" in html and "Purchase and delivery" in html
        evidence, previous = request("/api/runs/"+blocked["run_id"]+"/evidence")
        assert previous["run_id"]==reviewed["run_id"] and previous["received"]["widgeta"]==10
        assert evidence["received"]["widgeta"]==7 and evidence["ordered"][0][-1]==10
        fields, stock, report, vp = evidence["calls"]
        assert report["extraction_id"]==fields["id"] and report["inventory_id"]==stock["id"]
        assert vp["report_id"]==report["id"] and vp["decision"]=="hold"
        assert all(c["version"]==blocked["version"] and c["id"]==c["result"] for c in evidence["calls"])
        with sqlite3.connect(db) as con:
            assert con.execute("select count(*) from payments").fetchone()==(0,)
            con.execute("UPDATE deliveries SET received=json_set(received,'$.widgeta',10) WHERE po='PO-41'")
        paid, replay = [request("/api/runs/simulate",201,sample) for _ in range(2)]
        assert paid["status"]=="paid" and replay["status"]=="already_paid" and replay["receipt"]==paid["receipt"]
        assert paid["receipt"] in request("/runs/"+replay["run_id"])
        return
    if secure:
        row=request("/api/runs/simulate",201,{"fixture":"invoice_1001.txt","review_only":True})
        assert row["status"]=="approved"
        key=row["run_id"]
        assert "Sign review" in request("/runs/"+key)
        act(key,0,"signed",403,password="incorrect")
        with sqlite3.connect(db) as con:
            con.execute("update suppliers set payee_id='CHANGED' where supplier_id='ACME/S01'")
        act(key,0,"signed",409,password="synthetic-test-only")
        with sqlite3.connect(db) as con:
            con.execute("update suppliers set payee_id='P01' where supplier_id='ACME/S01'")
        act(key,0,"signed",password="synthetic-test-only")
        act(key,1,"assigned",409,password="synthetic-test-only")
        case=request("/api/runs/"+key)
        assert case["action"]=="signed" and not case["receipt"] and "synthetic-test-only" not in json.dumps(case)
        return
    home = request("/")
    assert "Skip batch payments" in home and home.count('name="review_only"')==2
    assert "Return to review desk" in form("/runs/grok",{"fixture":"invoice_1001.txt"},503)
    assert json.loads(request("/api/runs?page=0",400))["status"]==400
    assert "Run test simulation" in home and "Follow the evidence." in home and not request("/api/progress")
    assert "New arrivals use scripted replies" in home and "metered review" not in home
    assert 'id="ledger"' in home and "Jump to run history" not in home
    assert "selected>invoice_1012.pdf" in request("/?fixture=invoice_1012.pdf")
    assert "selected>invoice_1012.txt" in request("/?fixture=invalid")
    assert not request("/api/runs")
    request("/", 400, Host="unexpected.invalid")
    request("/api/runs", 403, {}, Origin="https://example.invalid")
    request("/api/runs", 400, {"extra": 1})
    request("/api/runs",400,b'{"review_only":true,"review_only":false}')
    request("/api/runs",400,b'{"review_only":null}')
    form("/runs",{"review_only":"off"},400)
    request("/api/runs/simulate", 400, {"fixture": "../README.md"})
    request("/api/runs/grok", 503, {"fixture": "invoice_1001.txt"})
    assert not request("/api/runs")
    demo = {"fixture": "invoice_1012.txt", "review_only": True}
    row = request("/api/runs/simulate", 201, demo)
    assert row["status"] == "approved" and row["receipt"] is None
    page = request("/runs/" + row["run_id"])
    assert "Amount verified on line" in page and "<mark>O</mark>" in page and "No price change" in page and "<s>" not in page and "Original source text" in page and "select_fields" in page
    assert "7 × $500.00 = $3,500.00" in page
    assert 'data-line="17"' in page and 'id="source"' in page and 'id="trail"' in page
    assert '/?fixture=invoice_1012.pdf#start' in page and "Related runs" in page
    assert request("/api/runs/" + row["run_id"])["trace"] == row["trace"]
    history = request("/?q=INV-1012")
    assert 'id="search"' in history and "First time here?" in history and 'id="hits"' in history
    assert 'id="ledger"' in history and 'href="#history"' in history and "<time datetime=" in history
    assert "Show all attempts" in request("/?q=no-such-run")
    # Crossing from a paid filter to exceptions must clear the incompatible status.
    exception_link = re.search(r'href="([^"]+)">Open exceptions</a>', request("/?status=paid"))
    assert exception_link and "status=paid" not in unescape(exception_link[1])
    assert len(request("/api/runs")) == 1
    first=row["run_id"]
    act(first,0,"signed",403)
    act(first,0,"assigned")
    assert "&lt;delivery&gt;" in request("/runs/"+first)
    assert len(request("/api/runs?q=receiving"))==1
    act(first,0,"returned",409)
    act(first,1,"returned")
    act(first,2,"assigned",409)
    assert request("/api/runs/"+first)["receipt"] is None
    batch = request("/api/runs", 201, {})
    assert len(batch) == 20 and len({r["receipt"] for r in batch if r["receipt"]}) == 5
    assert len(request("/api/runs?status=rejected")) == 9
    for result in batch:
        case = request("/runs/" + result["run_id"])
        assert "Audit log" in case
        if result["source"] == "invoice_1004.json":
            assert "5,940.00" in case and "1,890.00" in case
    assert len(request("/api/runs")) == 21
    stock=next(r for r in batch if r["source"]=="invoice_1002.txt")
    key=stock["run_id"]
    frozen=request(f"/api/runs/{key}/evidence")[0]
    assert frozen["stock"]==[{"requested":20,"available":5,"sku":"gadgetx"}]
    assert "Test the decision" in request("/runs/"+key)
    def counts():
        with sqlite3.connect(db) as con:
            return [con.execute("select count(*) from "+table).fetchone()[0]
                    for table in ("jobs","payments","audit","outcomes","approvals","case_actions")]
    before=counts()
    probe=f"/api/runs/{key}/scenario?sku=gadgetx&units="
    preview=request(probe+"20")
    assert preview["stock_pass"] and preview["remaining"]==["vp_review"]
    assert request(probe+"19")["short_by"]==1
    request(probe+"-1",422)
    request(probe+"6&units=20",400)
    request(f"/api/runs/{key}/scenario?sku=missing&units=50",422)
    assert counts()==before
    missing = subprocess.run(
        [sys.executable, ROOT / "scripts/replay.py", db.with_suffix(".missing"),
         "--sku", "gadgetx", "--units", "20"], capture_output=True, text=True,
    )
    assert missing.returncode == 2 and "download path" in missing.stderr and "Traceback" not in missing.stderr
    artifact = db.with_suffix(".json")
    artifact.write_text(json.dumps([frozen]))
    subprocess.run([sys.executable,ROOT/"scripts/replay.py",artifact,"--sku","gadgetx","--units","20",
                    "--expect","vp_review"],capture_output=True,check=True)
    assert all(r["status"] in ("needs_review","rejected") for r in request("/api/runs?view=inbox"))
    assert "Open exceptions" in request("/?view=inbox")
    # Index beyond the first hundred, with the actual HTML batch checkbox.
    for _ in range(5):
        form("/runs",{"review_only":"on"})
    assert len(request("/api/runs?page=2")) == 21
    assert first in request("/?page=5") and first in request("/?q="+first)
    assert request("/api/runs?q="+first)[0]["run_id"]==first
    assert first not in request("/?view=current&q=1012")
    assert len(request("/api/runs?view=current")) < 21
    assert "No runs" in request("/?q=no-such-invoice") and "Older" in request("/")
    held = next(r["run_id"] for r in batch if r["status"]=="rejected")
    act(held,0,"assigned",409)
    now=request("/api/runs?status=needs_review")[0]["run_id"]
    assert any(r["run_id"]==now for r in request("/api/runs?view=inbox"))
    act(now,0,"returned")
    assert all(r["run_id"]!=now for r in request("/api/runs?view=inbox"))
    assert not request("/api/runs/"+now)["receipt"]
    # Recreate a persisted mid-review stop without making a provider request.
    orphan="a"*32
    with sqlite3.connect(db) as con:
        assert con.execute("select count(*) from jobs").fetchone()[0]==0
        assert con.execute("select count(*) from payments").fetchone()[0]==5
        assert con.execute("select count(*) from outcomes where id>21 and status='paid'").fetchone()[0]==0
        assert con.execute("select count(*) from allocations").fetchone()[0]==5
        con.execute("INSERT INTO jobs VALUES(?,?,?,'grok_agents',0,'rate_limited',datetime('now','-11 minutes'))",
                    (orphan,row["source"],row["source_sha256"]))
    expired=request("/api/runs/"+orphan)
    assert expired["status"]=="needs_review" and expired["receipt"] is None and expired["findings"][0]["code"]=="interrupted"
    with sqlite3.connect(db) as con:
        try:
            con.execute("INSERT INTO outcomes(run_id,source,status,detail) VALUES(?,'late','paid','{}')",(orphan,))
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("late result accepted")
    with ThreadPoolExecutor(max_workers=3) as pool:
        calls=list(pool.map(lambda _:request("/api/runs/simulate",201,{"fixture":"invoice_1012.txt"}),range(3)))
    assert len({r["receipt"] for r in calls})==1 and sum(r["status"]=="paid" for r in calls)==1
    with sqlite3.connect(db) as con:
        assert con.execute("select count(*) from payments").fetchone()[0]==6
        assert con.execute("select count(*) from allocations").fetchone()[0]==6
        assert con.execute("pragma integrity_check").fetchone()[0]=="ok"


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O so assertions remain enabled")
    binary = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "var/bin/invoice-review"
    with tempfile.TemporaryDirectory() as tmp:
        for runtime, command in [("Go", [binary]), ("Python", [sys.executable, "-B", ROOT / "main.py"])]:
            fresh = Path(tmp) / (runtime + "-first.db")
            product_db = Path(tmp) / (runtime + "-product.db")
            with local_server(command, product_db, product=True) as port:
                exercise(port, product_db, product=True)
            with local_server(command, fresh) as port:
                exercise(port, fresh, discrepancy=True)
            for secure in (False,True):
                db = Path(tmp) / (runtime + str(secure) + ".db")
                with local_server(command, db, secure) as port:
                    exercise(port,db,secure)
            print(runtime, "passed the HTTP checks")
