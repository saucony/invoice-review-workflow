"""Inspect a saved stock scenario in an isolated in-memory SQLite connection."""
import argparse
import json
from pathlib import Path
import sqlite3

SQL = (Path(__file__).resolve().parents[1] / "go-native/scenario.sql").read_text()


def replay(record, product, units):
    if record.get("schema") != "invoice-evidence-v1":
        raise ValueError("Unsupported evidence format")
    with sqlite3.connect(":memory:") as db:
        db.execute("PRAGMA query_only=ON")
        rows = db.execute(SQL, (json.dumps(record), product, units)).fetchall()
    if len(rows) != 1:
        raise ValueError("No unique captured product with a valid quantity")
    return json.loads(rows[0][0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--sku", required=True)
    parser.add_argument("--units", type=int, required=True)
    parser.add_argument("--expect", nargs="*", help="Fail if remaining reason codes differ from this list")
    args = parser.parse_args()
    try:
        with args.evidence.open("rb") as source:
            raw = source.read(1_000_001)
        if len(raw) > 1_000_000:
            parser.error("Evidence is too large")
        current, *history = json.loads(raw)
        result = replay(current, args.sku, args.units)
        print(json.dumps({
            "run_id": current["run_id"],
            "recorded": current["status"],
            "scenario": result,
            "previous": history[0]["reasons"] if history else None,
        }, indent=2))
        if args.expect is not None and sorted(args.expect) != sorted(result["remaining"]):
            raise SystemExit("Regression: remaining findings differ")
    except OSError:
        parser.error("Cannot read the evidence file. Check the download path and permissions.")
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError, sqlite3.Error) as exc:
        parser.error(f"Invalid evidence or replay parameters ({type(exc).__name__})")


if __name__ == "__main__":
    main()
