"""Compare the same synthetic JSON batch through two independent local CLIs."""

from collections import Counter
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import tempfile
import time


def build_cases(directory, groups):
    expected = {}
    for group in range(groups):
        prefix = f"{group:05}"
        cases = [
            ("01", 1, 2, "WidgetA", "USD", "", "paid"),
            ("02", 2, 2, "WidgetA", "USD", "", "paid"),
            ("03", 3, 2, "WidgetA", "USD", "", "paid"),
            ("04", 4, 2, "WidgetA", "USD", "", "paid"),
            ("05", 5, 2, "WidgetA", "USD", "", "paid"),
            ("06", 6, 2, "WidgetA", "USD", "", "paid"),
            ("07", 7, 20, "GadgetX", "USD", "", "rejected"),
            ("08", 8, 2, "WidgetA", "EUR", "", "needs_review"),
            ("09", 9, 2, "WidgetA", "USD", "", "needs_review"),
            ("10", 9, 3, "WidgetA", "USD", "R1", "needs_review"),
            ("11", 10, 2, "WidgetA", "USD", "", "paid"),
            ("12", 10, 2, "WidgetA", "USD", "", "already_paid"),
        ]
        for suffix, identity, quantity, sku, currency, revision, status in cases:
            filename = f"{prefix}-{suffix}.json"
            payload = {
                "invoice_number": f"INV-{group * 12 + identity + 20_000}",
                "vendor": "Benchmark Supplies",
                "due_date": "2027-01-08",
                "currency": currency,
                "subtotal": quantity * 100,
                "total": quantity * 100,
                "revision": revision,
                "line_items": [{"item": sku, "quantity": quantity, "unit_price": 100}],
            }
            (directory / filename).write_text(json.dumps(payload), encoding="utf-8")
            expected[filename] = status
    return expected


def measure(command, cwd, directory, expected, domain, repetition):
    db = directory.parent / f"{domain}-{repetition}.sqlite3"
    output = directory.parent / f"{domain}-{repetition}.jsonl"
    # Seed independent orders and goods receipts outside the timed interval.
    schema = Path(__file__).resolve().parents[1] / "go-native" / "ledger.sql"
    with sqlite3.connect(db) as ledger:
        ledger.executescript(schema.read_text() + "\n" + schema.with_name("demo.sql").read_text())
        for g in range(len(expected) // 12):
            for i in range(1, 11):
                no = f"INV-{g * 12 + i + 20_000}"
                product, units = ("gadgetx",20) if i == 7 else ("widgeta",2)
                ledger.execute("INSERT INTO purchase_orders VALUES ('ACME/LOAD',?,?,'USD','2027-01-08',0,0,?,?)",
                               (no,no,"disputed" if i == 9 else "current", json.dumps([[product,10000,units]])))
                ledger.execute("INSERT INTO deliveries VALUES (?,?,?)",(no,"GR-"+no,json.dumps({product:units})))
    with output.open("w", encoding="utf-8") as file:
        started = time.perf_counter()
        subprocess.run(
            [*command,
             "--batch", str(directory), "--db", str(db)],
            cwd=cwd, stdout=file, check=True, timeout=180,
        )
        elapsed = time.perf_counter() - started
    with output.open(encoding="utf-8") as file:
        actual = {}
        for line in file:
            row = json.loads(line)
            if row["source"] in actual:
                raise RuntimeError("Duplicate decision")
            actual[row["source"]] = row["status"]
    if actual != expected:
        raise RuntimeError(f"{domain} changed expected fixture decisions")
    totals = dict(Counter(actual.values()))
    with sqlite3.connect(db) as ledger:
        receipts = ledger.execute("SELECT count(*) FROM payments").fetchone()[0]
        if receipts != totals["paid"] or ledger.execute("select count(distinct receipt) from payments").fetchone()[0] != receipts:
            raise RuntimeError(f"{domain} recorded an unexpected number of receipts")
    return {
        "implementation": domain, "pair": repetition, "documents": len(expected),
        "elapsed_seconds": round(elapsed, 4), "documents_per_second": round(len(expected) / elapsed, 1),
        "outcomes": totals, "mock_receipts": receipts, "trace_bytes": output.stat().st_size,
    }


def main():
    root = Path(__file__).resolve().parent.parent
    binary = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else root / "var/bin/invoice-review"
    groups = int(sys.argv[2]) if len(sys.argv) > 2 else 300
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp) / "invoices"
        folder.mkdir()
        expected = build_cases(folder, groups)
        configs = [
            ("go", [str(binary)], root / "go-native"),
            ("python", [sys.executable, "-B", "main.py"], root),
        ]
        for i, order in enumerate([configs, configs[::-1]], 1):
            for name, command, cwd in order:
                print(json.dumps(measure(command, cwd, folder, expected, name, i)), flush=True)


if __name__ == "__main__":
    main()
