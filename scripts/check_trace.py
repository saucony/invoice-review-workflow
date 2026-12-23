"""Follow the evidence in a recorded live CLI run. No API access or ledger writes."""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
READS = {"read_inventory", "read_purchase_order", "read_receipts", "read_source"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def check(path, source=None):
    run = json.loads(path.read_bytes())
    source = source or ROOT / "examples" / Path(run["source"]).name
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    name = run["invoice"]["number"]
    version = run["version"]
    print(f"{name} · {run['runtime']} · {source.name}")
    require(digest == run["source_sha256"], "Source digest differs")
    require(run["reviewer"] == "grok_agents", "Expected a recorded live review")
    seen, reads, rounds = set(), [], []
    extraction = stock = report = vp = None
    reviews = settlements = 0
    question = referral = stopped = outcome = None
    for event in run["trace"]:
        kind, data = event["event"], event["detail"]
        tool = data.get("tool")
        if tool:
            cid = data["call_id"]
            require(tool == kind and cid and cid == data["result_id"] and cid not in seen, "Unpaired or repeated ID")
            require(data["model"].startswith("grok-"), "Unexpected tool provider")
            seen.add(cid)
        if kind in ("extract_invoice", "select_fields"):
            if data.get("status") in ("hold", "repair"):
                continue
            require(data["sha256"] == digest and data["version"] == version, "Unbound source selection")
            extraction = cid
        elif kind in READS:
            require(extraction and data["version"] == version, "Read for a different document")
            require(kind in data["offered"] and READS <= set(data["offered"]), "Missing tool menu")
            if kind == "read_inventory":
                stock = cid
                require(data["evidence"]["version"] == version, "Unbound inventory")
            reads.append((cid, kind, data["arguments"], data["result"]))
            print(f"  {kind} {json.dumps(data['arguments'], sort_keys=True)}")
        elif kind == "report_findings":
            require(data["source_call"] == extraction and stock and data["lookup_id"] == stock, "Broken report link")
            require(data["version"] == version and len(data["observations"]) == len(reads), "Missing evidence")
            for observed, (key, op, args, result) in zip(data["observations"], reads):
                require((observed["call_id"], observed["tool"], observed["arguments"]) == (key, op, args),
                        "Analyst handoff changed")
                if op == "read_source":
                    result = {"lines_read": len(result["passage"])}
                require(result == observed["result"], "Readback differs")
            report = data
            rounds.append(len(reads))
            reads, stock = [], None
        elif kind == "get_validation_snapshot":
            require(report and data["evidence"]["report"] == report, "VP received a different report")
            vp = data
        elif kind == "critique_decision":
            require(vp and data["vp_call"] == vp["call_id"] and data["report_call"] == report["call_id"],
                    "Critic did not receive this VP proposal and report")
            require(data["proposal"] == vp["decision"] and data["version"] == version, "Unbound critique")
            reviews += 1
            print(f"  Analyst {report['status']} → VP {vp['decision']['recommendation']} → critic {data['verdict']}")
            if data["verdict"] == "recheck" or vp["decision"]["recommendation"] == "recheck":
                question = (data["reason"] if data["verdict"] == "recheck" else vp["decision"]["reason"])
                print(f"  {question}")
            report, vp = None, None
        elif kind == "analyst_requested":
            if question:
                require(question in data["reason"] and data["recommendation"] == "recheck", "Question changed")
                referral = len(reads)
        elif kind == "stopped":
            stopped = data["reason"]
        elif kind == "critique":
            outcome = data["outcome"]
        elif kind == "commit_result":
            require(data["receipt"] == run["receipt"] and data["version"] == version, "Settlement differs")
            settlements += 1
    if stopped:
        require(question and referral == 0 and reviews and report and not reads and not vp,
                "Missing follow-up report after VP referral")
        require(not settlements and not run["receipt"] and outcome == run["status"] == "needs_review",
                "Interrupted approval must remain unpaid")
        operations = {o["tool"] for o in report["observations"]}
        require({"read_inventory", "read_source", "read_purchase_order"} <= operations, "Missing fresh evidence")
        print(f"  {len(seen)} paired calls · VP question preserved · {rounds[-1]} follow-up reads · hold · no receipt")
        return
    require(reviews and not reads and not report and not vp, "Unfinished review")
    require(settlements == int(bool(run["receipt"])), "Receipt count differs")
    if run["receipt"] and run["invoice"]["total_cents"] > 1_000_000:
        require(len(rounds) >= 2, "Missing high-value revalidation")
    print(f"  {len(seen)} paired calls · {reviews} critic review{'s' if reviews != 1 else ''} · {run['status']} · {run['receipt'] or 'no receipt'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, nargs="?", help="CLI JSON result. Defaults to all bundled traces.")
    parser.add_argument("--source", type=Path, help="Original input, if outside examples/")
    args = parser.parse_args()
    paths = [args.trace] if args.trace else sorted((ROOT / "docs/traces").glob("*.json"))
    require(paths, "No traces to check")
    for file in paths:
        check(file, args.source)
