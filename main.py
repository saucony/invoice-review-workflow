from __future__ import annotations

import argparse
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import sys

from invoice_demo.bootstrap import use_project_python, keychain, project_screen

from invoice_demo.store import Store
from invoice_demo.workflow import Workflow


ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "data" / "invoices"


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Acme invoice intake and mock payment")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--invoice_path", type=Path, help="Analyze one local invoice")
    source.add_argument("--batch", type=Path, help="Test the rules baseline over a directory")
    source.add_argument("--drain", action="store_true", help="Process all pending folder and SQLite invoices once")
    source.add_argument("--check", action="store_true", help="Check local capabilities without network calls")
    source.add_argument("--serve", action="store_true", help="Open a local review server")
    parser.add_argument("--db", type=Path, help="Override the default live or test SQLite ledger")
    parser.add_argument("--review-only", action="store_true", help="Run approvals without releasing mock payments")
    parser.add_argument("--grok-model", help="Override Grok 4.7 for a live review")
    parser.add_argument("--rules", action="store_true", help="Run local rules without the agent graph")
    parser.add_argument("--simulate-agents", action="store_true", help="Test only. Substitute scripted provider replies in LangGraph")
    parser.add_argument("--jev", action="store_true", help="Require the optional project Jev integration")
    parser.add_argument("--port", type=int, default=8765, help="Local dashboard port")
    return parser.parse_args()


def invoice_paths(directory: Path) -> list[Path]:
    return sorted(
        path for path in directory.iterdir()
        if path.is_file() and path.suffix.casefold() in {".txt", ".json", ".csv", ".pdf", ".xml"}
    )


def main() -> int:
    os.umask(0o077)
    use_project_python()
    opts = arguments()
    if opts.check:
        from invoice_demo.preflight import check
        return check()
    if opts.drain and opts.review_only:
        sys.exit("Intake processes the complete workflow")
    if opts.rules and (opts.simulate_agents or opts.grok_model or opts.serve or opts.drain):
        sys.exit("--rules is a CLI test mode")
    alias = opts.invoice_path and opts.invoice_path.absolute() == FIXTURES / "invoice1.txt" and not opts.invoice_path.exists()
    if alias:
        opts.invoice_path = FIXTURES / "invoice_1001.txt"
    if opts.simulate_agents and opts.batch:
        sys.exit("The directory batch is a rules baseline. Use --invoice_path for agent runs.")
    live = not (opts.simulate_agents or opts.rules or opts.batch)
    if not live and (opts.grok_model or opts.jev):
        sys.exit("Test and provider options cannot be combined")
    if opts.serve and opts.review_only:
        sys.exit("Choose review-only per API request")
    if opts.db is None:
        # A scripted receipt must not suppress the first live review.
        opts.db = ROOT / "var" / ("reviews.sqlite3" if live else "test-reviews.sqlite3")
    if live or opts.simulate_agents:
        try:
            from agents.graph import run_native
            if live:
                import httpx
        except ImportError:
            sys.exit("Install requirements.lock into .venv for LangGraph. See One-time setup in README.md.")
    with ExitStack() as resources:
        provider = None
        if live:
            keychain([sys.executable,"-B",ROOT/"main.py",*sys.argv[1:]])
            from invoice_demo.providers import Provider, Unavailable
            try:
                adapter = Provider(opts.grok_model or "grok-4.7", opts.jev or project_screen())
                provider = resources.enter_context(closing(adapter))
            except (OSError, Unavailable, ImportError) as exc:
                sys.exit(str(exc) if isinstance(exc, Unavailable) else "Check the provider setup and locked environment")
        if opts.drain:
            from threading import Lock
            from invoice_demo.inbox import run_python
            run_python(opts.db,provider,Lock(),{},None,once=True)
            return 0
        if opts.serve:
            from invoice_demo.dashboard import serve
            serve(opts.db, opts.port, provider)
            return 0
        store = resources.enter_context(closing(Store(opts.db)))
        failed = False
        if opts.invoice_path and not opts.rules:
            from invoice_demo.agents import AgentRun
            from invoice_demo.contracts import ParseError
            if provider:
                from invoice_demo.providers import JEV
                print("Live LangGraph · "+provider.model+(" + Jev" if JEV in provider.keys else "")+
                      " · selected invoice sent for inference · mock payment only",file=sys.stderr,flush=True)
            def progress(stage, event, detail):
                info = {"stage": stage, "event": event}
                if "wait_seconds" in detail:
                    info["wait_seconds"] = detail["wait_seconds"]
                print(json.dumps(info), file=sys.stderr, flush=True)
            run = AgentRun(store, provider, on_event=progress if provider else None)
            try:
                results = [run.run(opts.invoice_path, opts.review_only)]
            except (ParseError, OSError) as exc:
                sys.exit(str(exc))
            failed = run.failed
        else:
            paths = [opts.invoice_path] if opts.invoice_path else invoice_paths(opts.batch)
            if not paths:
                sys.exit("No supported invoice files found")
            results = Workflow(store).stream(paths, review_only=opts.review_only)
        for result in results:
            if alias:
                result["example_alias"] = "invoice1.txt"
            if result.get("invoice") is None:
                failed = True
            result["trace"] = store.trace(result["run_id"])
            print(json.dumps(result, ensure_ascii=False))
        return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
