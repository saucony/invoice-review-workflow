"""One durable intake queue for filesystem and SQLite producers, shared by both hosts."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
FORMATS = {".pdf", ".txt", ".json", ".xml", ".csv"}
LIMIT = 2_000_000


def admissible(name, raw):
    return (isinstance(name, str) and name and Path(name).name == name and "\x00" not in name
            and len(os.fsencode(name)) <= 255 and Path(name).suffix.lower() in FORMATS
            and raw and len(raw) <= LIMIT)


class Inbox:
    def __init__(self, db, folder=None):
        self.db = db
        self.folder = Path(folder) if folder else ROOT / "data/invoices"
        self.seen = {}
        self.observed = {}
        self.samples = {ROOT / f["saved_path"]: f["sha256"]
                        for f in json.loads((ROOT / "issuer/manifest.json").read_bytes())["files"]}

    def discover(self, once):
        settling = False
        self.folder.mkdir(exist_ok=True, parents=True)
        for path in sorted(self.folder.iterdir()):
            if path.name.startswith(".") or path.suffix.lower() not in FORMATS or path.is_symlink():
                continue
            try:
                if not path.is_file():
                    continue
                stat = path.stat()
                fingerprint = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
                if self.seen.get(path) == fingerprint:
                    continue
                if not once and self.observed.get(path) != fingerprint:
                    self.observed[path] = fingerprint  # wait for a stable write
                    settling = True
                    continue
                with path.open("rb") as stream:
                    data = stream.read(LIMIT + 1)
                if path.stat().st_mtime_ns != stat.st_mtime_ns:
                    continue
                digest = hashlib.sha256(data).hexdigest()
                if self.samples.get(path.resolve()) != digest:
                    with self.db:
                        self.db.execute("""INSERT OR IGNORE INTO incoming_invoices
                            (filename,content,origin,digest) VALUES (?,?,'file',?)""", (path.name,data,digest))
                self.seen[path] = fingerprint
            except (OSError, UnicodeError) as error:
                print(f"Inbox could not read {path.name!r} ({type(error).__name__})", file=sys.stderr)

        return settling

    def prepare(self, consume):
        # See every version in the current arrival set before reaching a payment.
        # Keep parsing in the selected host. A malformed file has its own recovery path.
        pending = self.db.execute("SELECT id FROM incoming_invoices WHERE state IN ('pending','processing') ORDER BY id").fetchall()
        if len(pending) > 1:
            for (key,) in pending:
                row = self.db.execute("""SELECT filename,substr(CAST(content AS BLOB),1,?)
                                         FROM incoming_invoices WHERE id=?""", (LIMIT+1,key)).fetchone()
                if not row or not admissible(*row):
                    continue
                name, raw = row
                digest = hashlib.sha256(raw).hexdigest()
                if self.db.execute("SELECT 1 FROM documents WHERE source=? AND sha256=?", (name,digest)).fetchone():
                    continue
                with TemporaryDirectory(prefix="index-") as tmp:
                    path = Path(tmp) / name
                    path.write_bytes(raw)
                    consume(path, digest, True)
        return pending[-1][0] if pending else 0

    def claim(self, last):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            # A stopped consumer may have already committed a receipt.
            self.db.execute("""UPDATE incoming_invoices SET state='pending' WHERE state='processing'
                               AND claimed_at < unixepoch()-1080""")
            row = self.db.execute("""SELECT id,filename,substr(CAST(content AS BLOB),1,?) FROM incoming_invoices
                WHERE state='pending' AND id<=? AND (claimed_at IS NULL OR claimed_at<=unixepoch()) ORDER BY id LIMIT 1""",
                (LIMIT + 1,last)).fetchone()
            if not row:
                return None
            key, name, raw = row
            if not admissible(name,raw):
                self.db.execute("UPDATE incoming_invoices SET state='rejected',note=? WHERE id=?",
                                ("Invalid filename, file type or document size",key))
                return ()
            digest = hashlib.sha256(raw).hexdigest()
            # Equal bytes alone do not imply the same stock, delivery or version.
            # Only reuse a completed receipt while the recorded evidence still matches.
            prior = self.db.execute("""SELECT i.run_id,i.state FROM incoming_invoices i
                LEFT JOIN outcomes o ON o.run_id=i.run_id
                LEFT JOIN run_index r ON r.run_id=i.run_id
                LEFT JOIN invoice_keys k ON k.business_key=r.obligation
                LEFT JOIN purchase_orders p ON p.po=json_extract(o.detail,'$.purchase.po')
                WHERE i.digest=? AND i.id<>? AND lower(i.filename) LIKE ?
                  AND (i.state='processing' OR (i.state='done' AND o.status IN ('paid','already_paid')
                    AND k.disputed=0 AND EXISTS(SELECT 1 FROM release_basis WHERE run_id=i.run_id)
                    AND (p.po IS NULL OR (p.currency=json_extract(o.detail,'$.invoice.currency')
                        AND p.due_date=json_extract(o.detail,'$.invoice.due_date')
                        AND p.tax=json_extract(o.detail,'$.invoice.tax_cents')
                        AND p.freight=json_extract(o.detail,'$.invoice.shipping_cents')))))
                ORDER BY i.state='processing' DESC,i.id DESC LIMIT 1""",
                (digest,key,"%"+Path(name).suffix.lower())).fetchone()
            if prior and prior[1] == 'done':
                self.db.execute("""UPDATE incoming_invoices SET digest=?,state='done',run_id=?,note='Same document'
                                   WHERE id=?""",(digest,prior[0],key))
                return ()
            if prior:
                self.db.execute("UPDATE incoming_invoices SET claimed_at=unixepoch()+2 WHERE id=?", (key,))
                return ()
            self.db.execute("""UPDATE incoming_invoices SET state='processing',digest=?,claimed_at=unixepoch(),
                               attempts=attempts+1 WHERE id=?""",(digest,key))
            run_id = uuid4().hex
            self.db.execute("INSERT INTO incoming_reviews VALUES(?,?,?)", (run_id,key,digest))
            return key, name, raw, digest, run_id

    def drain(self, consume, once=False):
        if self.discover(once):
            return
        last = self.prepare(consume)
        while last and (job := self.claim(last)) is not None:
            if not job:
                continue
            key, name, raw, digest, claim_id = job
            try:
                with TemporaryDirectory(prefix="invoice-") as tmp:
                    path = Path(tmp) / name
                    path.write_bytes(raw)
                    outcome = consume(path, digest, claim=claim_id)
                run_id = outcome["run_id"]
                if run_id != claim_id:
                    raise ValueError("Missing workflow result")
                retry = any(f["code"] == "reasoner_unavailable" for f in outcome.get("findings") or [])
                self.finish(key,digest,run_id,"Provider interrupted" if retry else None, retry)
            except (BrokenPipeError, EOFError):
                raise
            except Exception as exc:
                self.finish(key,digest,None,type(exc).__name__,False)

    def finish(self, key, digest, run_id, error, retry):
        with self.db:
            self.db.execute("""UPDATE incoming_invoices SET
                state=CASE WHEN ? AND attempts<2 THEN 'pending' WHEN ? IS NOT NULL THEN 'failed' ELSE 'done' END,
                claimed_at=unixepoch()+65,run_id=?,note=?
                WHERE id=? AND digest=? AND state='processing'""", (retry,error,run_id,error,key,digest))
        print(json.dumps(dict(incoming=key,run_id=run_id,error=error)),file=sys.stderr,flush=True)

    def watch(self, consume, stop):
        while not stop.is_set():
            try:
                self.drain(consume)
            except (sqlite3.Error, OSError) as exc:
                if isinstance(exc, BrokenPipeError):
                    return
                print("Inbox will retry after "+type(exc).__name__, file=sys.stderr,flush=True)
            stop.wait(1)


def run_python(db_path, provider, lock, active, stop, once=False):
    from .agents import AgentRun
    from .store import Store
    with closing(Store(db_path)) as store:
        def consume(path, digest, index=False, claim=None):
            if index:
                from .workflow import Workflow
                doc = Workflow(store).read(path, digest)
                inv = doc.invoice
                if provider and inv and path.suffix.lower() in {".txt", ".pdf"} and not (
                        inv.vendor and inv.number and inv.due_date and inv.lines):
                    return
                if inv:
                    with store.atomic():
                        store.register(doc.invoice, digest, path.name)
                return
            with lock:
                try:
                    result = AgentRun(store,provider,progress=active).run(path, run_id=claim)
                    if once:
                        print(json.dumps(dict(result,trace=store.trace(result["run_id"]))),flush=True)
                    return result
                finally:
                    active.clear()
        queue = Inbox(store.db,os.environ.get("INVOICE_INBOX"))
        if once:
            queue.drain(consume,True)
        else:
            queue.watch(consume,stop)


if __name__ == "__main__":
    # The native host retains the provider clients and controls execution.
    import select
    class Parent:
        def is_set(self):
            return bool(select.select([sys.stdin],[],[],0)[0])
        def wait(self, seconds):
            select.select([sys.stdin],[],[],seconds)
    def forward(path,digest,index=False,claim=None):
        print(json.dumps(dict(path=str(path),digest=digest,index=index,claim=claim)),flush=True)
        reply = json.loads(input())
        if index and reply.get("error"):
            raise OSError("Invoice registration interrupted")
        return reply
    with closing(sqlite3.connect(sys.argv[1],timeout=10)) as db:
        queue = Inbox(db,sys.argv[2])
        if sys.argv[3] == "once":
            queue.drain(forward,True)
        else:
            queue.watch(forward,Parent())
