"""Shared launcher for the Python CLI and Go wrapper. Never prints a credential."""
import hashlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Path.home() / ".config/invoice-review-workflow"


def use_project_python():
    interpreter = ROOT / ".venv/bin/python"
    if interpreter.is_file() and Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        os.execv(str(interpreter), [str(interpreter), "-B", str(ROOT/"main.py"), *sys.argv[1:]])


def keychain(command):
    """Optional, owner-installed exec helper, bound to one checkout and executable digest."""
    config = CONFIG / "keychain.json"
    if sys.platform!="darwin" or not config.exists() or os.getenv("XAI_API_KEY") or os.getenv("XAI_API_KEY_FILE"):
        return
    try:
        for p in (CONFIG,config):
            if p.is_symlink() or p.stat().st_uid!=os.getuid() or p.stat().st_mode & 0o077:
                raise ValueError
        profile=json.loads(config.read_bytes())
        if profile["checkout"]!=str(ROOT):
            return
        runner=Path(profile["executable"])
        if (not runner.is_absolute() or runner.is_symlink() or not runner.is_file()
                or runner.stat().st_uid!=os.getuid() or runner.stat().st_mode & 0o022
                or hashlib.sha256(runner.read_bytes()).hexdigest()!=profile["sha256"]):
            raise ValueError
        os.environ.setdefault("GROK_MIN_INTERVAL_SECONDS",str(profile.get("interval",0)))
        os.environ.setdefault("INVOICE_JEV_KEY_FILE", str(CONFIG / "jev.key"))
        os.execv(str(runner),[str(runner),"run",*map(str,command)])
    except (ValueError,TypeError,OSError,KeyError):
        sys.exit("Check the private Keychain helper or configure XAI_API_KEY_FILE for this checkout.")


def project_screen():
    return bool(os.getenv("INVOICE_JEV_KEY_FILE")) or (CONFIG / "jev.key").exists()
