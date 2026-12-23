"""Record an independent procurement decision on a local mock ledger.

This is an administrator operation, never an agent tool or HTTP route.
It cannot edit the purchase order, authorize a payment or clear unrelated flags.
"""
import argparse
from contextlib import closing
from pathlib import Path
import re

from invoice_demo.contracts import Invoice, LineItem
from invoice_demo.store import Store, business_key, payment_version, now


def record(db, run, evidence, expected):
    with closing(Store(db)) as store, store.atomic():
        row=store.get_run(run)
        if not row or not row.get("invoice") or row["status"]!="needs_review":
            raise ValueError("Select a held run")
        if not any(f["code"]=="invoice_revision" for f in row["findings"]):
            raise ValueError("No competing versions on this run")
        payload=row["invoice"]
        payload["lines"]=tuple(LineItem(**item) for item in payload["lines"])
        invoice=Invoice(**payload)
        key=business_key(invoice)
        version=payment_version(invoice)
        purchase,problems=store.purchasing(invoice)
        if problems or version!=row["version"]:
            raise ValueError("This version must match an independently released order and delivery")
        if store.db.execute("SELECT 1 FROM payments WHERE business_key=?",(key,)).fetchone():
            raise ValueError("A receipt already exists. Reconcile it outside this workflow.")
        versions={r[0] for r in store.db.execute("SELECT DISTINCT version FROM documents WHERE business_key=?", (key,))}
        if not expected or set(expected)!=versions or version not in versions:
            raise ValueError("Review all known versions and pass each with --expect-version")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{4,99}",evidence):
            raise ValueError("Supply an independent reference ID")
        match=store.db.execute("SELECT version FROM confirmed_version WHERE business_key=?", (key,)).fetchone()
        if match:
            if match[0]==version:
                return "Already reconciled. Run a new review."
            raise ValueError("Another version has already been confirmed")
        store.db.execute("""INSERT INTO reconciliations(business_key,version,variants,po,reference,at)
                         VALUES(?,?,?,?,?,?)""",(key,version,len(versions),purchase["po"],evidence,now()))
        store.audit(run,"operator","procurement_confirmed",dict(version=version,reference=evidence,po=purchase["po"]))
        return "Procurement reference recorded. No payment issued. Run a fresh review."


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,required=True)
    p.add_argument("--run",required=True)
    p.add_argument("--reference",required=True)
    p.add_argument("--expect-version",action="append",required=True)
    args=p.parse_args()
    if not args.db.is_file():
        p.error("Select an existing ledger")
    try:
        print(record(args.db,args.run,args.reference,args.expect_version))
    except ValueError as exc:
        p.error(str(exc))


if __name__=="__main__":
    main()
