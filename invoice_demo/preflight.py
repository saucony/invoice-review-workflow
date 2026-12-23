"""Local installation diagnostics. No provider connections or key reads."""
from importlib.metadata import PackageNotFoundError, version
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from .fixtures import ROOT, alternatives, fixtures, verified
from .bootstrap import CONFIG, project_screen


def check():
    tools = {t: bool(shutil.which(t)) for t in ("pdftotext", "pdfimages", "pdftoppm", "tesseract", "go", "cc")}
    pins = fixtures()
    for path in pins:
        verified(path)
        alternatives(path)
    with sqlite3.connect(":memory:") as db:
        db.executescript((ROOT / "go-native/ledger.sql").read_text())
        seed = dict(db.execute("SELECT label, quantity FROM inventory"))
    expected = dict(re.findall(r"(?m)^([A-Za-z0-9_.-]+)==([^\s]+)", (ROOT/"requirements.lock").read_text()))
    packages = {}
    for name in expected:
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    if tools["tesseract"]:
        try:
            languages = subprocess.run(["tesseract","--list-langs"], env={k:os.environ[k] for k in ("TESSDATA_PREFIX","PATH") if k in os.environ},
                                       capture_output=True, timeout=5, text=True)
            tools["english"] = languages.returncode == 0 and "eng" in languages.stdout.splitlines()
        except (OSError,subprocess.TimeoutExpired):
            tools["english"] = False
    try:
        keychain = json.loads((CONFIG/"keychain.json").read_text()).get("checkout")==str(ROOT)
    except (OSError, ValueError, AttributeError):
        keychain = False
    grok = bool(os.getenv("XAI_API_KEY_FILE") or os.getenv("XAI_API_KEY") or keychain)
    mismatch = {k: {"required": v, "installed": packages[k]} for k,v in expected.items() if packages[k] != v}
    ready = len(pins)==20 and len(seed)==4 and bool(expected) and not mismatch
    if ready:
        try:
            from agents.graph import workflow
            workflow()
        except Exception:
            ready = False
    pdf = tools["pdftotext"] and tools["pdfimages"]
    report = dict(python=sys.version.split()[0], sqlite=sqlite3.sqlite_version, checked_sources=len(pins),
                  inventory=seed, text_ready=ready, pdf_ready=pdf,
                  scan_ready=pdf and tools["pdftoppm"] and tools.get("english",False),
                  graph="LangGraph" if packages["langgraph"] else "Missing. Install requirements.lock in .venv",
                  grok_configured=grok, jev_configured=project_screen(),
                  packages={k:packages.get(k) for k in ("langgraph","langchain-core","httpx")},
                  locked_distributions=len(expected), dependency_mismatches=mismatch,
                  tools=tools, live_access="Not attempted",
                  next_step=("Install the locked dependencies in .venv" if not ready else
                             "Configure XAI_API_KEY or XAI_API_KEY_FILE for Grok" if not grok else
                             "Run python main.py --invoice_path=data/invoices/invoice1.txt for a metered review"))
    print(json.dumps(report, indent=2))
    return int(not ready)
