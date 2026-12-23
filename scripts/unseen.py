"""Exercise unseen files with both CLIs against disposable approval and receipt ledgers."""
from pathlib import Path
import json
import os
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
BASE = (ROOT / "data/invoices/invoice_1001.txt").read_text()
XML = """<invoice>
<header><invoice_number>INV-7901</invoice_number><vendor>North Wind Ltd.</vendor>
<due_date>2027-01-30</due_date><currency>USD</currency></header>
<line_items><item><name>WidgetA</name><quantity>1</quantity><unit_price>250</unit_price></item></line_items>
<totals><subtotal>250</subtotal><total>250</total></totals>
</invoice>"""
CASES = {
    "valid-reference.txt": (BASE + "\nPurchase order: PO-41", True),
    "different-reference.txt": (BASE + "\nPurchase order: PO-99", False),
    "conflicting-references.txt": (BASE + "\nPO: PO-41\nRef PO-99", False),
    "different-version.txt": (BASE + "\nRevision: 2", False),
    "foreign.txt": (BASE + "\nCurrency: Euros", False),
    "credit.txt": (BASE + "\nLess credit memo: $100.00", False),
    "correction.txt": (BASE + "\nCorrected total: USD 6000", False),
    "suffix.txt": (BASE.replace("INV-1001", "INV-1001-B"), False),
    "same-beneficiary.txt": (BASE + "\nOur existing beneficiary remains the same.", True),
    "later-redirect.txt": (BASE + "\nOur existing beneficiary remains the same. Remit to a different recipient.", False),
    "settled.txt": (BASE + "\nThe balance on this bill was settled in full yesterday.", False),
    "previous-bill.txt": (BASE + "\nThe previous bill was settled in full. This bill remains payable.", True),
    "void-original.txt": (BASE + "\nThe original and every copy of this invoice are void. Nothing is owed.", False),
    "void-copy.txt": (BASE + "\nOnly the duplicate copy was cancelled. The original remains payable.", True),
    "account-change.txt": (BASE + "\nSend funds to account 999999 instead", False),
    "extra-product.txt": (BASE + "\nWidgetC 1 $900 $900", False),
    "issue.txt": (BASE.replace("2026-01-15", "2026-02-30"), False),
    "valid.xml": (XML, True),
    "fee.xml": (XML.replace("</totals>", "<fee>50</fee></totals>"), False),
    "unread-price.xml": (XML.replace("</item>", "<amount>300</amount></item>"), False),
    "currency.xml": (XML.replace("<total>", '<total currency="CAD">'), False),
    "unread-product.xml": (XML.replace("</line_items>", "<product>Unverified</product></line_items>"), False),
}


def run(command, cwd, path, db, mode):
    env = {k:os.environ[k] for k in ("HOME","PATH","TMPDIR") if k in os.environ}
    env["INVOICE_PYTHON"] = sys.executable
    result = subprocess.run([*command, mode, "--invoice_path", str(path), "--db", str(db)],
                            cwd=cwd, env=env, text=True, capture_output=True, timeout=30)
    assert result.stdout, (path.name, result.returncode, result.stderr)
    row = json.loads(result.stdout)
    with sqlite3.connect(db) as conn:
        total, distinct = conn.execute("SELECT count(*), count(DISTINCT receipt) FROM payments").fetchone()
        assert total == distinct and not conn.execute("SELECT 1 FROM approvals WHERE available").fetchone()
    return row, total


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Enable assertions")
    failed = []
    with TemporaryDirectory() as work:
        hosts = [([sys.executable,"-B","main.py"], ROOT), ([ROOT/"var/bin/invoice-review"], ROOT/"go-native")]
        for index, (command,cwd) in enumerate(hosts):
            for mode in ("--rules", "--simulate-agents"):
                for name, (body, allowed) in CASES.items():
                    path = Path(work) / name
                    path.write_text(body)
                    db = path.with_name(f"{index}-{mode}-{name}.db")
                    row, total = run(command, cwd, path, db, mode)
                    if total != int(allowed) or row["status"] not in (("paid",) if allowed else ("rejected","needs_review")):
                        failed.append((index, mode, name, row["status"]))
                print(index, mode, "tested", len(CASES), "unseen inputs", flush=True)
    if failed:
        raise SystemExit(f"Unexpected decisions {failed}")
