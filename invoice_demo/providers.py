"""Provider adapters. Credentials stay in the parent, outside LangGraph state."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
from contextvars import ContextVar
from threading import Lock
from time import monotonic, sleep, time
from email.utils import parsedate_to_datetime

GROK = "https://api.grok.com/v1/responses"
JEV = "https://api.typesafe.ai/v1/systemone"
ROOT = Path(__file__).resolve().parents[1]
QUESTIONS = json.loads((ROOT / "go-native" / "questions.json").read_bytes())
ROLES = json.loads((ROOT / "go-native" / "roles.json").read_bytes())


EFFORT = json.loads((ROOT / "go-native" / "toolkit.json").read_bytes())["effort"]
# Per review, including LangGraph callbacks. HTTP connections and provider pacing are shared.
review_context = ContextVar("review_context", default=(None, None))


class Unavailable(RuntimeError):
    """Safe to show in the audit log."""


def credential(name):
    value, path = os.getenv(name), os.getenv(name + "_FILE")
    if name == "INVOICE_JEV_KEY":
        # Ignore ambient vendor credentials used by unrelated applications.
        value = None
        path = path or Path.home() / ".config/invoice-review-workflow/jev.key"
    if path:
        # Validate the open file as well as the name. Never include its path or
        # contents in configuration errors, even when the file is malformed.
        try:
            file = Path(path)
            before = file.lstat()
            if value or not stat.S_ISREG(before.st_mode):
                raise ValueError
            with file.open("rb") as stream:
                current = os.fstat(stream.fileno())
                if not os.path.samestat(before, current) or current.st_mode & 0o077:
                    raise ValueError
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError
            value = raw.decode("utf-8")
        except (OSError, ValueError):
            raise Unavailable(f"Check the private {name}_FILE (mode 0600) and configure only one source") from None
    if not value or not re.fullmatch(r"\S{1,4096}", value.strip()):
        if name == "XAI_API_KEY":
            raise Unavailable("Set XAI_API_KEY or XAI_API_KEY_FILE for live review. See the one-time setup in README.md.")
        raise Unavailable(f"Set {name}_FILE")
    value = value.strip()
    if name in ("XAI_API_KEY", "INVOICE_JEV_KEY") and not re.fullmatch(r"[!-~]+", value):
        raise Unavailable(f"Invalid {name} format")
    return value


def unique_reply(pairs):
    """Reject ambiguity before normal JSON decoding discards an earlier value."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise Unavailable("Duplicate provider response field")
        obj[key] = value
    return obj


def schema(**props):
    return {"type": "object", "required": list(props), "additionalProperties": False,
            "properties": {key: {"type": spec} if isinstance(spec, str)
                           else {"type": "string", "enum": list(spec)} for key, spec in props.items()}}


def prompt(data):
    return [{"role": "user", "content": json.dumps(data, separators=(",", ":"))}]


def observation(start, reply):
    usage = reply.get("usage", {})
    return {"model": reply["model"], "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0), "elapsed_ms": round(1000 * (monotonic() - start))}


class Provider:
    def __init__(self, model, jev=False):
        import httpx
        gap = os.environ.get("GROK_MIN_INTERVAL_SECONDS") or "0"
        if not gap.isdigit() or len(gap) > 2 or int(gap) > 60:
            raise Unavailable("GROK_MIN_INTERVAL_SECONDS must be an integer from 0 to 60")
        self.interval, self.next, self.pacing_lock = int(gap), 0.0, Lock()
        self.keys = {GROK: credential("XAI_API_KEY")}
        if jev:
            self.keys[JEV] = credential("INVOICE_JEV_KEY")
        self.model = model
        self.client = httpx.Client(trust_env=False, follow_redirects=False)

    def close(self):
        self.client.close()

    def _pace(self, deadline):
        # Only request starts share a clock. Never hold the mutex across I/O or sleep.
        while True:
            with self.pacing_lock:
                now = monotonic()
                wait = self.next - now
                if deadline and max(now, self.next) >= deadline:
                    raise Unavailable("Review deadline cannot accommodate the next request")
                if wait <= 0:
                    self.next = now + self.interval
                    return
            sleep(wait)

    def request(self, endpoint, body, retry=None):
        import httpx
        deadline, log = review_context.get()
        try:
            for attempt in range(2):
                queued = monotonic()
                if endpoint == GROK:
                    self._pace(deadline)
                start = monotonic()
                timeout = 90 if endpoint == GROK else 10
                if deadline:
                    if start >= deadline:
                        raise Unavailable("Review deadline reached")
                    timeout = min(timeout, deadline - start)
                status = 0
                try:
                    with self.client.stream("POST", endpoint, json=body, timeout=timeout,
                                            headers={"Authorization": "Bearer " + self.keys[endpoint]}) as response:
                        status = response.status_code
                        if status == 429 and endpoint == GROK:
                            header = response.headers.get("retry-after", "")
                            delay = 61
                            try:
                                seconds = int(header) if header.isdigit() else parsedate_to_datetime(header).timestamp() - time()
                                delay = max(delay, seconds)
                            except (TypeError, ValueError, OverflowError):
                                pass
                            if delay > 420:
                                raise Unavailable("Grok backoff exceeds the workflow time limit")
                            with self.pacing_lock:
                                self.next = max(self.next, monotonic() + delay)
                            if not attempt:
                                if retry:
                                    retry(delay)
                                continue
                        if status != 200:
                            raise Unavailable(f"Provider returned HTTP {status}")
                        raw = bytearray()
                        for chunk in response.iter_bytes():
                            raw.extend(chunk)
                            if len(raw) > 65536:
                                raise Unavailable("Provider response exceeded the limit")
                        result = json.loads(raw, object_pairs_hook=unique_reply)
                        if endpoint == GROK and (result.get("status") != "completed" or
                                                 result.get("usage", {}).get("num_server_side_tools_used", 0)):
                            raise Unavailable("Incomplete response or hosted tool")
                        return result
                finally:
                    if log and endpoint == GROK:
                        log("workflow", "grok_request", {
                            "effort": body["reasoning"]["effort"], "http_status": status,
                            "wait_ms": round(1000 * (start - queued)), "request_ms": round(1000 * (monotonic() - start))})
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise Unavailable("Provider unavailable or invalid response") from exc

    def choose(self, instructions, messages, tools, retry=None):
        """Let Grok select one local function and supply its arguments."""
        task = tools[0]["name"] if len(tools) == 1 and tools[0]["name"] in EFFORT else "investigate"
        body = dict(model=self.model, input=messages, instructions=instructions, store=False,
                    parallel_tool_calls=False, max_output_tokens=2600, reasoning={"effort": EFFORT[task]},
                    tools=tools, tool_choice="required")
        start = monotonic()
        reply = self.request(GROK, body, retry)
        stats = observation(start, reply)
        calls = [i for i in reply["output"] if i["type"] not in ("reasoning", "message")]
        if len(calls) != 1 or calls[0]["type"] != "function_call":
            raise Unavailable("Expected one local evidence call")
        item = calls[0]
        chosen = next((t for t in tools if item["name"] == t["name"]), None)
        cid = item["call_id"]
        if not chosen or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", cid):
            raise Unavailable("Unknown evidence request")
        args = json.loads(item["arguments"], object_pairs_hook=unique_reply)
        from agents.document import check_shape
        check_shape(args, chosen["parameters"])
        stats.update(tool=item["name"], call_id=cid, result_id=cid)
        return args, stats

    def grok(self, instructions, messages, *, tool=None, fields=None, retry=None):
        body = dict(model=self.model, input=messages, instructions=instructions, store=False,
                    parallel_tool_calls=False, max_output_tokens=1100, reasoning={"effort": EFFORT[tool or "recommend"]})
        if tool:
            body.update(tools=[dict(type="function", name=tool, strict=True, parameters=fields)],
                        tool_choice={"type": "function", "name": tool})
        else:
            body.update(text={"format": dict(type="json_schema", name="review", strict=True, schema=fields)})
        start = monotonic()
        reply = self.request(GROK, body, retry)
        stats = observation(start, reply)
        items = [i for i in reply["output"] if i["type"] != "reasoning"]
        if tool:
            calls = [i for i in items if i["type"] != "message"]
            if len(calls) != 1 or calls[0]["type"] != "function_call" or calls[0]["name"] != tool:
                raise Unavailable("Unexpected function call")
            item = calls[0]
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", item["call_id"]):
                raise Unavailable("Invalid tool identifier")
            stats.update(tool=tool, call_id=item["call_id"], result_id=item["call_id"])
            result = json.loads(item["arguments"], object_pairs_hook=unique_reply)
        else:
            if len(items) != 1 or items[0]["type"] != "message" or len(items[0]["content"]) != 1:
                raise Unavailable("Unexpected response shape")
            part = items[0]["content"][0]
            if part["type"] != "output_text":
                raise Unavailable("Unexpected message")
            result = json.loads(part["text"], object_pairs_hook=unique_reply)
        if not isinstance(result, dict) or result.keys() != fields["properties"].keys():
            raise Unavailable("Invalid response fields")
        for key, spec in fields["properties"].items():
            value = result[key]
            if spec["type"] == "string" and (not isinstance(value, str) or not value.strip() or len(value) > 500):
                raise Unavailable("Invalid text field")
            if spec["type"] == "integer" and type(value) is not int:
                raise Unavailable("Non-integer value")
            if "enum" in spec and value not in spec["enum"]:
                raise Unavailable("Unknown decision")
        return result, stats

    def layout_check(self, text):
        return self._judge({"source": text}, {"unambiguous": "unambiguous", "identified": "identified"})

    def countercheck(self, text, invoice):
        state = {"source": text, "invoice": invoice.number}
        return self._judge(state, {"cancelled": "cancelled", "redirect": "redirect"})

    def screen(self, text, invoice, fix):
        state = {"source": text, "candidate": f"{invoice.currency} {invoice.total_cents / 100:.2f}"}
        questions = {"total": "total_supported", "pressure": "payment_pressure"}
        if fix:
            state["proposed_change"] = fix
            questions["correction"] = "correction_supported"
        return self._judge(state, questions)

    def _judge(self, state, questions):
        start = monotonic()
        reply = self.request(JEV, {"model": "jev-latest", "state": state,
                                   "questions": {k: {"type": "noul", "instructions": QUESTIONS[k]} for k in questions}})
        stats = observation(start, reply)
        if not stats["model"].startswith("jev-"):
            raise Unavailable("Unexpected screening model")
        for key, name in questions.items():
            entry = reply["answers"][key]
            if entry["type"] != "noul" or type(entry["noul"]) not in (int, float) or not 0 <= entry["noul"] <= 1:
                raise Unavailable("Invalid screening signal")
            stats[name] = entry["noul"]
        return stats
