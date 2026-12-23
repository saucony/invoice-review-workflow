"""Verify the supplied samples and identify their companion versions."""
import hashlib
import json
from pathlib import Path

from .contracts import ParseError
from .ingest import read_document

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "de7d23971f2fbe226420afcd9c394b965ed9a7cce4a54175ad3e31376db24462"


def fixtures():
    raw = (ROOT / "issuer/manifest.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != MANIFEST:
        raise ParseError("Unexpected fixture manifest")
    return {ROOT / f["saved_path"]: f["sha256"] for f in json.loads(raw)["files"]
            if Path(f["saved_path"]).parent == Path("data/invoices")}


def verified(path):
    expected = fixtures().get(path.absolute())
    if expected is None:
        raise ParseError("Unknown sample in the fixture manifest")
    raw, digest = read_document(path)
    if digest != expected:
        raise ParseError("Source differs from pinned invoice")
    return raw, digest


def alternatives(path):
    raw = (ROOT / "go-native" / "related.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != "489d9830793ee95cf756482d1865952023a0e2ad32318dd7c626dcba841f27d2":
        raise ParseError("Unexpected revision index")
    return [path.with_name(name) for name in json.loads(raw)[path.name]]
