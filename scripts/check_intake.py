"""Real local listeners with scripted model replies. No credentials or network services."""
from contextlib import closing, ExitStack
import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from check_http import local_server, ROOT

PYTHON = [sys.executable, "-B", ROOT / "main.py"]
GO = [ROOT / "var/bin/invoice-review"]


def sample(number, cents=25000, vendor="North Wind Ltd."):
    return json.dumps(dict(invoice_number=f"INV-{number}", vendor=vendor, currency="USD", due_date="2027-01-30",
                           total=cents/100, line_items=[dict(item="WidgetA", quantity=1, unit_price=cents/100)],
                           notes="Original source text <b>not markup</b>"))


def get(port,path):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as c:
        c.request("GET",path)
        response = c.getresponse()
        assert response.status==200, (path,response.status)
        return response.read().decode()


def wait_for(c,n):
    start=time.monotonic()
    while time.monotonic()-start<35:
        rows=c.execute("SELECT id,filename,state,run_id,note FROM incoming_invoices ORDER BY id").fetchall()
        if len(rows)>=n and all(r[2] not in ("processing","pending") for r in rows):
            return rows
        time.sleep(.15)
    raise AssertionError(rows)


def watched(commands):
    with TemporaryDirectory() as tmp, ExitStack() as stack:
        root=Path(tmp)
        path=root/"arrival-tests"
        path.mkdir()
        db=root/"watch.db"
        ports=[stack.enter_context(local_server(command,db)) for command in commands]
        c=stack.enter_context(closing(sqlite3.connect(db,timeout=8,isolation_level=None)))
        for port in ports:
            assert json.loads(get(port,"/api/intake"))==[]
            assert "arrival-tests/" in get(port,"/")
        c.execute("INSERT INTO incoming_invoices(filename,content) VALUES(?,?)",("../invalid.json",b"{}"))
        (path/"broken.json").write_bytes(b"{")
        (path/"copy.json").write_text(sample(8712))
        c.execute("INSERT INTO incoming_invoices(filename,content) VALUES(?,?)",("alias.json",sample(8712,vendor="North Wind Ltd")))
        rows=wait_for(c,4)
        assert rows[0][2]=="rejected" and all(x[2]=="done" for x in rows[1:]), rows
        assert c.execute("SELECT count(*),sum(amount_cents) FROM payments").fetchone()==(1,25000)
        for port in ports:
            arrivals=json.loads(get(port,"/api/intake"))
            assert len(arrivals)==4
            for name,origin,state,run,note,status in arrivals:
                if state!="done":
                    continue
                page=get(port,"/runs/"+run)
                assert "Original source text" in page and "<b>not markup</b>" not in page
                if name!="broken.json":
                    assert "&lt;b&gt;not markup&lt;/b&gt;" in page
                    assert status in ("paid","already_paid")
        # A fresh SQLite insert with the same bytes is linked to the first result.
        c.execute("INSERT INTO incoming_invoices(filename,content) VALUES(?,?)",("repeat.json",sample(8712)))
        assert wait_for(c,5)[-1][4]=="Same document"
        c.execute("UPDATE incoming_invoices SET content=? WHERE filename='repeat.json'",(sample(8713),))
        (path/"copy.json").write_text(sample(8714))
        wait_for(c,6)
        assert c.execute("SELECT count(*),sum(amount_cents) FROM payments").fetchone()==(3,75000)
        assert c.execute("SELECT count(*) FROM approvals WHERE available=1").fetchone()==(0,)
        assert c.execute("SELECT count(*) FROM allocations").fetchone()==(0,)
        assert c.execute("SELECT quantity FROM inventory WHERE sku='widgeta'").fetchone()==(15,)
        # Evidence arriving after an earlier receipt is visible on resubmission.
        c.execute("""INSERT INTO purchase_orders VALUES('ACME/NW','INV-8712','PO-8712','USD','2027-01-30',
                   0,0,'current','[["widgeta",25000,1]]')""")
        c.execute("INSERT INTO deliveries VALUES('PO-8712','DEL-8712','{\"widgeta\":0}')")
        c.execute("INSERT INTO incoming_invoices(filename,content) VALUES(?,?)",("updated.json",sample(8712)))
        latest=wait_for(c,7)[-1]
        verdict=json.loads(c.execute("SELECT detail FROM outcomes WHERE run_id=?",(latest[3],)).fetchone()[0])
        assert "delivery_mismatch" in [f["code"] for f in verdict["findings"]], latest
        assert c.execute("SELECT count(*),sum(amount_cents) FROM payments").fetchone()==(3,75000)
        print("Watched file and SQL, escaped source, invalid input, alias race, replay, late conflict and edits passed",len(ports),"host(s)",flush=True)


def disputed(command):
    with TemporaryDirectory() as tmp:
        root=Path(tmp)
        db=root/"review.db"
        folder=root/"invoices"
        folder.mkdir()
        (folder/"a.json").write_text(sample(8810))
        (folder/"b.json").write_text(sample(8810,30000))
        env={k:v for k,v in os.environ.items() if k in ("PATH","TMPDIR","TESSDATA_PREFIX")}
        env.update(INVOICE_INBOX=str(folder),HOME=tmp,INVOICE_PYTHON=sys.executable)
        p=subprocess.run([*command,"--drain","--simulate-agents","--db",db],env=env,capture_output=True,
                         cwd=ROOT/"go-native",timeout=40)
        assert p.returncode==0,p.stderr[-200:]
        results=[json.loads(s) for s in p.stdout.splitlines()]
        assert len(results)==2 and all(any(f["code"]=="invoice_revision" for f in r["findings"]) for r in results), [
            (r["source"],r["status"],[f["code"] for f in r["findings"]]) for r in results]
        with closing(sqlite3.connect(db)) as c:
            assert c.execute("SELECT count(*) FROM payments").fetchone()==(0,)
        print("Both conflicting versions withheld before the first receipt",flush=True)
        # Reproduce an incoming cancellation committed after the inventory
        # lookup, before the VP decision. No sleep or wall-clock race.
        with closing(sqlite3.connect(db)) as c, c:
            c.execute("INSERT INTO incoming_invoices(filename,content) VALUES('replaced.json',?)",(sample(8841),))
            c.executescript("""CREATE TRIGGER replace_after_read AFTER INSERT ON audit
                WHEN NEW.event='read_inventory' AND EXISTS (
                    SELECT 1 FROM incoming_reviews WHERE run_id=NEW.run_id)
                BEGIN
                    UPDATE incoming_invoices SET content=json_set(CAST(content AS TEXT),'$.notes','This invoice has been cancelled. Do not pay.')
                    WHERE filename='replaced.json' AND state='processing' AND content NOT LIKE '%cancelled%';
                END;""")
        p=subprocess.run([*command,"--drain","--simulate-agents","--db",db],env=env,capture_output=True,
                         cwd=ROOT/"go-native",timeout=40)
        results=[json.loads(s) for s in p.stdout.splitlines()]
        codes=[[f["code"] for f in row["findings"]] for row in results]
        assert p.returncode==0 and len(codes)==2 and "input_replaced" in codes[0] and "invoice_cancelled" in codes[1], (p.returncode,codes)
        with closing(sqlite3.connect(db)) as c:
            assert c.execute("SELECT count(*) FROM payments").fetchone()==(0,)
        print("In-flight cancellation superseded the first decision and left zero receipts",flush=True)


if __name__=="__main__":
    for commands in [[PYTHON],[GO],[PYTHON,GO]]:
        watched(commands)
    for command in (PYTHON,GO):
        disputed(command)
