from __future__ import annotations

import json
import os
from urllib.error import URLError

from .contracts import Finding, Invoice
from .workflow import DraftDecision


SCHEMA = {
    "type": "object",
    "properties": {
        "recommendation": {"type": "string", "enum": ["approve", "hold"]},
        "reason": {"type": "string"},
    },
    "required": ["recommendation", "reason"],
    "additionalProperties": False,
}

LOOKUP_NAME = "get_validation_snapshot"
LOOKUP = {
    "type": "function",
    "function": {
        "name": LOOKUP_NAME,
        "description": "Read the immutable validation results for this synthetic invoice.",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "strict": True,
    },
}


class GrokReasoner:
    """Transport-injected reference contract for isolated regression tests."""

    name = "grok_approval_reviewer"

    def __init__(self, *, model: str, post):
        self.model = model
        self.post = post

    def recommend(self, invoice: Invoice, findings: list[Finding]) -> DraftDecision:
        key = os.environ.get("XAI_API_KEY")
        if not key:
            return DraftDecision("hold", "Grok mode could not run because XAI_API_KEY is unset")
        # Exclude arbitrary source text, names, identifiers, banking data and item descriptions.
        facts = {"amount_cents": invoice.total_cents, "currency": invoice.currency,
                 "findings": [{"code": item.code, "level": item.level} for item in findings]}
        messages = [
            {
                "role": "system",
                "content": (
                    "Retrieve the synthetic validation snapshot before reviewing it. "
                    "Return approve only when it has no findings. Hold when evidence is incomplete. "
                    "Provide one short reason. You can recommend but have no payment authority."
                ),
            },
            {"role": "user", "content": "Review this synthetic invoice."},
        ]
        try:
            plan = self.post({
                "model": self.model,
                "messages": messages,
                "tools": [LOOKUP],
                "tool_choice": {"type": "function", "function": {"name": LOOKUP_NAME}},
                "parallel_tool_calls": False,
            }, key)
            calls = plan["choices"][0]["message"]["tool_calls"]
            [call] = calls
            function = call["function"]
            if call["type"] != "function" or function["name"] != LOOKUP_NAME or json.loads(function["arguments"]) != {}:
                return DraftDecision("hold", "The model requested an unavailable lookup")
            call_id = call["id"]
            if not isinstance(call_id, str) or not 1 <= len(call_id) <= 200:
                return DraftDecision("hold", "The model did not return a usable lookup ID")
            call_message = {
                "role": "assistant",
                "tool_calls": [{"type": "function", "id": call_id,
                                "function": {"name": LOOKUP_NAME, "arguments": "{}"}}],
            }
            response = self.post({
                "model": self.model,
                "tools": [LOOKUP],
                "tool_choice": "none",
                "messages": [
                    *messages, call_message,
                    {"role": "tool", "tool_call_id": call_id, "content": json.dumps(facts)},
                ],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "approval_recommendation", "strict": True, "schema": SCHEMA},
                },
            }, key)
            parsed = json.loads(response["choices"][0]["message"]["content"])
            recommendation, reason = parsed["recommendation"], parsed["reason"]
            if recommendation in ("approve", "hold") and isinstance(reason, str) and 0 < len(reason) <= 500:
                return DraftDecision(recommendation, reason, (LOOKUP_NAME,))
        except (OSError, URLError, ValueError, KeyError, TypeError, IndexError):
            pass
        return DraftDecision("hold", "The optional model did not return a usable recommendation")
