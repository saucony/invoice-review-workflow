from __future__ import annotations

from collections import Counter
from contextlib import closing
from html import escape
from uuid import uuid4
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import hashlib
import os
from pathlib import Path
import re
from urllib.parse import parse_qs, quote, urlsplit

import sqlite3
import subprocess
from threading import Lock, BoundedSemaphore, Event, Thread
from .desk import read_history, update_case, navigation, decision_panel, purchasing_panel
from .agents import AgentRun
from .contracts import cents, sku, ParseError
from .fixtures import fixtures, verified, ROOT
from .ingest import source_text
from .safeguards import unique_fields
from .providers import JEV, Unavailable
from .workflow import Workflow
from .store import Store


STATUS = {
    "paid": ("Mock paid", "success"),
    "already_paid": ("Receipt reused", "success"),
    "approved": ("Approved", "neutral"),
    "needs_review": ("Needs review", "attention"),
    "rejected": ("Rejected", "rejected"),
}


def amount(cents: int, currency: str) -> str:
    whole, fractional = divmod(abs(cents), 100)
    sign = "-" if cents < 0 else ""
    value = f"{whole:,}.{fractional:02d}"
    return f"{sign}${value}" if currency == "USD" else f"{sign}{value} {currency or 'unknown currency'}"


def pill(code):
    return f'<span class="state {escape(code)}">{STATUS[code][0]}</span>'


def layout(title, content):
    return f"""<!doctype html><html lang="en"><head>
    <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{escape(title)} · Acme Payables</title><link rel="stylesheet" href="/review.css">
    <script defer src="/review.js"></script></head><body>
    <div class="top"><div class="wrap"><a class="brand" href="/">
    <svg viewBox="0 0 32 32" aria-hidden="true" width="30" height="30"><path fill="#9cf0ce"
    d="M0 25 13 3h6L6 25zm10 0L21 6l3 5-8 14zm10 0 6-10 6 10z"/></svg>Acme <span>Payables</span></a>
    <div class="env"><i></i>Local sandbox <span>· &nbsp; Mock payments only</span></div></div></div>
    <main class="wrap">{content}<footer><span>Acme / Python</span><span>Mock payments only</span></footer></main>
    </body></html>"""


def mode(row):
    return {"grok_agents": "Grok · LangGraph", "grok_approval_reviewer": "Grok · VP only",
            "portable_simulation": "Portable simulation", "langgraph_simulation": "Graph simulation"}.get(row.get("reviewer"), "Local rules")


def controls(provider, chosen):
    if chosen not in {path.name for path in fixtures()}:
        chosen = "invoice_1012.txt"
    options = "".join(f'<option {"selected" if p.name == chosen else ""}>{escape(p.name)}</option>'
                      for p in sorted(fixtures()))
    quick = [("OCR repair", "1012.txt"), ("Clean order", "1001.txt"), ("Stock gap", "1002.txt"), ("Revision", "1004.json")]
    shortcuts = "".join(f'<button type="button" data-file="invoice_{file}"><span>{label}</span><small>{file[:4]}</small></button>'
                        for label, file in quick)
    if provider:
        model = escape(provider.model) + (" + Jev" if JEV in provider.keys else "")
        target, action, caption = "/runs/grok", "Run live review", model + " · Metered provider calls"
    else:
        target, action, caption = "/runs/simulate", "Run test simulation", "Test mode · Scripted model replies"
    return f"""<aside class="panel control" id="start"><p class="eyebrow">Single invoice</p><h2>Start a review</h2>
      <p id="hint" aria-live="polite">Choose a sample to trace the decision. Payments are simulated.</p>
      <div class="choices">{shortcuts}</div>
      <form action="{target}" method="post" id="run">
      <label for="file">Synthetic source</label><select id="file" name="fixture">{options}</select>
      <label class="check"><input type="checkbox" name="review_only"> Skip mock payment</label>
      <button formaction="{target}" class="accent">{action} <span>→</span></button>
      <small>{caption}</small><p id="progress" role="status"></p></form></aside>"""


def queue(rows: list[dict], selected: str, provider=None, chosen="", meta=None) -> str:
    meta = meta or dict(counts=Counter(row["status"] for row in rows), page=1, pages=1, total=len(rows), q="", view="all", jobs=[])
    counts = Counter(meta["counts"])
    q, view = escape(meta["q"]), meta["view"]
    tabs = [("", "All", sum(counts.values()))] + [(k, STATUS[k][0], counts[k]) for k in
                                      ("needs_review", "rejected", "paid", "already_paid", "approved")]
    filters = "".join(f'<a href="/?status={key}&amp;view={view}&amp;q={quote(meta["q"])}#history" aria-current="{"page" if key == selected else "false"}">{label} <span>{n}</span></a>'
                      for key, label, n in tabs)
    stats = [({"all":"Attempts","current":"Current invoices","inbox":"Open exceptions"}[view], sum(counts.values())), ("Withheld", counts["needs_review"] + counts["rejected"]),
             ("New receipts", counts["paid"]), ("Reused", counts["already_paid"])]
    metrics = "".join(f"<div><small>{label}</small><strong>{value}</strong></div>" for label, value in stats)
    cards = []
    for row in rows:
        if selected and row["status"] != selected:
            continue
        inv = row["invoice"] or {}
        number = escape(inv.get("number") or row["source"])
        vendor = escape(inv.get("vendor") or "Vendor unavailable")
        total = escape(amount(inv["total_cents"], inv["currency"])) if inv else "—"
        info = escape(row.get("payment_detail") or "")
        reason = row.get("reasons", "")
        change = ""
        if row.get("previous"):
            prior = row["prior_reasons"]
            change = "Same findings" if prior == reason else "Previously " + (prior or "no exceptions")
        info_line = " · ".join(filter(None, (row.get("owner"), row.get("action"), reason, change)))
        stamp = " · ".join((row.get("runtime") or "Saved run", row["run_id"][:12]))
        recorded = escape(row.get("recorded_at", ""))
        cards.append(f"""<a class="record" data-match="{escape(row['source'])} {escape(row['run_id'])} {escape(row.get('receipt') or '')}" href="/runs/{escape(row['run_id'])}" title="{info}">
          <span class="paper" aria-hidden="true"><svg width="20" height="22" viewBox="0 0 20 22" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M3 2h9l5 5v13H3zM12 2v5h5M6 11h8m-8 4h5"/></svg></span>
          <div><b>{vendor}</b><small>{number} · {mode(row)} <span class="format">{escape(row['source'])}</span></small>
          <small>{escape(stamp)} · <time datetime="{recorded}">{recorded}</time></small><small class="reasons">{escape(info_line.replace("_"," "))}</small></div>
          <strong>{total}</strong>{pill(row['status'])}<span class="arrow">›</span></a>""")
    empty = '<p>No runs match these filters. <a class="reset" href="/#history">Show all attempts</a></p>'
    history = f"""<section class="stats panel">{metrics}</section><section class="panel queue" id="history" tabindex="-1">
      <div class="row"><h2>Run history</h2><form class="searchbox" method="get" action="/#history">
      <input type="hidden" name="view" value="{view}"><input type="hidden" name="status" value="{selected}">
      <input type="search" name="q" maxlength="128" value="{q}" placeholder="Vendor or ID" aria-label="Search by vendor, ID or reason" aria-keyshortcuts="/" id="search">
      <button>Search</button><a href="/?view={view}&amp;status={selected}#history" id="clear">Clear</a></form></div>
      <details class="primer"><summary>First time here?</summary><p>Choose <b>OCR repair</b> and start a review. Open line 17 to check the correction, then try the PDF to test duplicate protection. You can also open a saved result below without running anything.</p></details>
      <nav aria-label="Filter by status">{filters}</nav>{''.join(cards) or empty}{navigation(meta, selected)}
      <small class="foot"><span id="hits" role="status">{meta["total"]} matching · Newest first</span><span class="keys"><kbd>J</kbd> <kbd>K</kbd> Move &nbsp; <kbd>↵</kbd> Open</span></small></section>"""
    show_history = bool(rows or q or selected or meta["page"] > 1 or view != "all")
    if not show_history:
        history = """<section class="panel guide">
       <p class="eyebrow">Sample walkthrough</p>
       <h2>Follow the evidence.</h2>
       <p class="prompt">Choose a file to inspect the source and trace its decision.</p>
       <div class="sample" hidden></div>
       <ol class="guide-list">
         <li>Run the selected invoice through extraction and validation.</li>
         <li>Open the decision trail to see which evidence the VP used.</li>
         <li>Check the mock receipt or the reason payment stopped.</li>
       </ol>
     </section>"""
    jobs = "".join(f'<p>{escape(j[0])} · {escape(j[1].replace("_"," "))} · {escape(j[2])}</p>' for j in meta["jobs"])
    if jobs:
        history = f'<section class="panel"><h2>Pending reviews</h2>{jobs}<small>Refresh for progress. Interrupted reviews expire unpaid.</small></section>' + history
    toolbar = ('<div class="workflow-note"><b>Four Grok roles</b><small>Local evidence · Web search disabled</small></div>'
               if provider else """<form method="post" action="/runs">
               <label class="check"><input name="review_only" type="checkbox"> Skip batch payments</label>
               <button class="ghost">Run 20 samples <span>↗</span></button>
               <small>Test mode · Rules only</small></form>""")
    shortcut = '<a class="skip-queue" href="#history">Jump to run history ↓</a>' if show_history else ""
    intake_note = "New arrivals trigger metered review automatically." if provider else "New arrivals use scripted replies."
    return layout("Invoice review", f"""<header class="home"><div><p class="eyebrow">Accounts payable / Operations</p>
      <h1>Invoice review</h1>{shortcut}</div>{toolbar}</header>
      <section class="intake" aria-label="Automatic intake"><div><b>Automatic intake</b><span>Add a synthetic file to <code>{escape(Path(os.environ["INVOICE_INBOX"]).name + "/" if os.getenv("INVOICE_INBOX") else "data/invoices/")}</code> or insert a row in <code>incoming_invoices</code>. {intake_note}</span></div><output id="intake" aria-live="polite">Checking arrivals…</output></section>
      <div class="columns">{controls(provider, chosen)}<div class="primary" id="ledger">{history}</div></div>""")


def line_signatures(invoice: dict) -> Counter:
    signatures = Counter()
    for item in invoice["lines"]:
        total = item["reported_cents"]
        if total is None:
            total = item["quantity"] * item["unit_cents"]
        signatures[sku(item["name"]), item["quantity"], item["unit_cents"], total] += 1
    return signatures


def display_changed_lines(invoice: dict, changes: Counter) -> str:
    names = {sku(item["name"]): item["name"] for item in invoice["lines"]}
    currency = invoice["currency"]
    values = []
    for (code, quantity, unit, total), count in sorted(changes.items()):
        label = escape(names[code])
        repeats = f" × {count} lines" if count > 1 else ""
        values.append(
            f"<li>{label} · {quantity} × {escape(amount(unit, currency))}"
            f" · {escape(amount(total, currency))}{repeats}</li>"
        )
    return f"<ul>{''.join(values)}</ul>" if values else "<span>None</span>"


def revision_evidence(row: dict, alternatives: list[dict]) -> str:
    reference = row["invoice"]
    if not reference or not alternatives:
        return ""
    current_lines = line_signatures(reference)
    variants = []
    for candidate in alternatives:
        invoice = candidate["invoice"]
        compared_lines = line_signatures(invoice)
        files = "".join(
            f'<li>{escape(source["name"])} <code>{escape(source["sha256"][:12])}</code></li>'
            for source in candidate["sources"]
        )
        facts = [
            ("Reported total", escape(amount(reference["total_cents"], reference["currency"])),
             escape(amount(invoice["total_cents"], invoice["currency"]))),
            ("Tax", escape(amount(reference["tax_cents"], reference["currency"])),
             escape(amount(invoice["tax_cents"], invoice["currency"]))),
            ("Invoice lines unique to each version",
             display_changed_lines(reference, current_lines - compared_lines),
             display_changed_lines(invoice, compared_lines - current_lines)),
        ]
        if reference["shipping_cents"] != invoice["shipping_cents"]:
            facts.insert(2, (
                "Shipping", escape(amount(reference["shipping_cents"], reference["currency"])),
                escape(amount(invoice["shipping_cents"], invoice["currency"])),
            ))
        for key, label in (("revision", "Revision label"), ("due_date", "Due date")):
            if reference[key] != invoice[key]:
                facts.insert(0, (label, escape(reference[key] or "—"), escape(invoice[key] or "—")))
        fields = "".join(
            f'<tr><th scope="row">{label}</th><td>{left}</td><td>{right}</td></tr>'
            for label, left, right in facts
        )
        receipt = (
            f'<p class="muted">Mock receipt for the compared version · {escape(candidate["receipt"])}</p>'
            if candidate["receipt"] else ""
        )
        variants.append(f"""
          <div class="revision">
            <ul class="revision-sources">{files}</ul>
            <div class="table-wrap"><table>
              <thead><tr><th scope="col">Evidence</th><th scope="col">This source</th>
                <th scope="col">Compared version</th></tr></thead>
              <tbody>{fields}</tbody>
            </table></div>
            {receipt}
          </div>""")
    return f'<section class="panel"><h2>Competing invoice versions</h2>{"".join(variants)}</section>'


def next_step(row):
    if row.get("reviewer") == "grok_agents" and row["status"] == "rejected":
        return "Automatic review ended without payment. The findings below explain why."
    if row.get("receipt"):
        return "The receipt belongs to this version. A new review rechecks the evidence and cannot pay it twice."
    if not row["findings"]:
        return "Review complete. Run again with mock payment enabled to issue a receipt."
    return {
        "delivery_mismatch": "Ask Receiving to confirm the delivered units. Compare the three quantities below, then review again.",
        "missing_delivery": "Ask Receiving for the goods receipt before another review.",
        "order_reference": "Confirm the purchase order with Procurement before reviewing again.",
        "order_disputed": "Ask Procurement to confirm which version applies. Compare the source amounts below.",
        "order_lines": "Compare quantities and unit prices with the purchase order. Ask Procurement to resolve the difference.",
        "invoice_revision": "Confirm the effective version with the issuer. Keep both copies on file.",
        "insufficient_stock": "Ask receiving to confirm stock and quantity. Revalidate before release.",
        "unknown_product": "Match the unrecognized item to a verified inventory entry.",
        "reasoner_unavailable": "Check provider or graph availability, then retry this invoice.",
        "vp_review": "Route the amount to an additional approver.",
        "currency_review": "Confirm the settlement currency with accounts payable.",
        "invalid_due_date": "Request a dated copy from the issuer.",
    }.get(row["findings"][0]["code"], "Check the flagged source fields with the issuer before release.")


def detail(row: dict, trace: list[dict], alternatives: list[dict] | None = None, original=None) -> str:
    invoice = row["invoice"] or {}
    number = escape(invoice.get("number") or row["source"])
    vendor = escape(invoice.get("vendor") or "Vendor unavailable")
    total = escape(amount(invoice["total_cents"], invoice["currency"])) if invoice else "Unavailable"
    due = escape(invoice.get("due_date") or "Missing")
    properties = f"""<div class="figures"><div><small>Invoice total</small><strong>{total}</strong></div>
      <div><small>Due date</small><strong>{due}</strong></div></div>"""
    if row.get("receipt"):
        payment = f"""<div class="notice ok"><b>{escape(row.get("payment_detail") or "Mock receipt")}</b>
                      <p><code>{escape(row["receipt"])}</code></p></div>"""
    else:
        payment = "<small>No mock receipt issued in this run</small>"
    findings = "".join(f'<li>{escape(item["detail"])}</li>' for item in row["findings"])
    review = f'<b>Payment withheld</b><ul>{findings}</ul>' if findings else ""
    if any(f["code"]=="reasoner_unavailable" and "429" in f["detail"] for f in row["findings"]):
        review = '<b>Provider delay · HTTP 429</b><p>The provider exhausted the retry limit. Review other exceptions separately. Wait for capacity, then run a fresh review.</p>' + review
    items = []
    if invoice:
        currency = invoice["currency"]
        for item in invoice["lines"]:
            total = item["reported_cents"]
            if total is None:
                total = item["quantity"] * item["unit_cents"]
            items.append(
                f'<tr><th scope="row">{escape(item["name"])}</th><td>{item["quantity"]}</td>'
                f'<td>{escape(amount(item["unit_cents"], currency))}</td><td>{escape(amount(total, currency))}</td></tr>'
            )
    line_table = f"""
      <section class="panel"><h2>Invoice lines</h2><div class="table-wrap"><table>
        <thead><tr><th>Item</th><th>Quantity</th><th>Unit price</th><th>Line amount</th></tr></thead>
        <tbody>{''.join(items)}</tbody></table></div></section>""" if items else ""
    timeline = []
    for event in trace:
        label = escape(event["event"].replace("_", " ").capitalize())
        timeline.append(
            f'<li><details><summary>{label} <span>{escape(event["stage"])}</span></summary>'
            f'<pre>{escape(json.dumps(event["detail"], indent=2, ensure_ascii=False))}</pre></details></li>'
        )
    steps, correction, stock = [], "", []
    labels = {"extract_invoice": "Document extraction", "read_source": "Original source", "read_receipts": "Receipt history",
              "read_purchase_order": "Purchase order", "critique_decision": "Independent critique", "layout_check": "Source completeness", "map_layout": "Field mapping", "total_rechecked": "Total rechecked",
              "vp_scrutiny": "Additional VP review", "challenge_resolved": "Disagreement resolved", "select_fields": "Field extraction", "read_inventory": "Inventory lookup",
              "report_findings": "Exception review", "get_validation_snapshot": "VP recommendation",
              "source_challenge": "Independent source check", "challenge_routed": "Disagreement",
              "semantic_checks": "Source screening", "rate_limited": "Rate limit",
              "critique": "Policy check", "commit_result": "Mock payment", "stopped": "Workflow stopped"}
    for event in trace:
        data = event["detail"]
        kind = event["event"]
        detail_text = data.get("reason") or data.get("detail") or data.get("recommendation") or data.get("outcome")
        args, result = data.get("arguments", {}), data.get("result", {})
        if kind == "read_inventory":
            stock = data["evidence"]["stock"]
            detail_text = f'{args.get("sku", "All")} · Products checked {len(result.get("stock", stock))}'
        elif kind == "read_source":
            detail_text = f'Inspected original lines {args["start_line"]}–{args["end_line"]}.'
        elif kind == "read_receipts":
            detail_text = f'{args["invoice_number"]} · {result.get("receipt") or "No earlier receipt"} · Versions on file {result["versions"]}'
        elif kind == "read_purchase_order":
            detail_text = f'{args["scope"]} · {result.get("po", "")} {result.get("status", "")}'
        elif kind == "report_findings":
            stock = data.get("stock", stock)
        elif kind == "rate_limited":
            detail_text = f"Provider requested a pause. Retry scheduled after {data.get('wait_seconds', 61)} seconds."
        elif kind == "get_validation_snapshot":
            detail_text = data.get("decision", {}).get("reason") or detail_text
        elif kind == "proposal" and any(e["event"] == "get_validation_snapshot" and
                                        e["detail"].get("decision") for e in trace):
            continue
        elif kind == "critique":
            detail_text = "Checked the version, validation findings and $10,000 approval limit."
        if kind == "layout_check":
            detail_text = f"Single total {data['unambiguous']:.0%} · Identified items {data['identified']:.0%}"
        if kind == "map_layout" and data.get("labels") not in (None, "{}"):
            detail_text = f"{detail_text} {data['labels']}"
        if kind == "challenge_resolved":
            detail_text = f"""{'Dismissed' if data['dismissed'] else 'Upheld'} · {detail_text} “{data['quote']}”"""
        if kind == "source_challenge":
            detail_text = f"Cancellation or settlement {data['cancelled']:.0%} · Destination change {data['redirect']:.0%}"
        if kind == "semantic_checks":
            detail_text = f"Total supported {data['total_supported']:.0%} · Payment pressure {data['payment_pressure']:.0%}"
            if "correction_supported" in data:
                detail_text += f" · Repair supported {data['correction_supported']:.0%}"
        if kind == "select_fields" and data.get("change"):
            patch = data["change"]
            math = "Quantity × unit price confirms this amount."
            if invoice.get("currency")=="USD":
                matches = [i for i in invoice["lines"] if i["quantity"]*i["unit_cents"]==cents(patch["after"])]
                if len(matches)==1:
                    item=matches[0]
                    math = f'{escape(item["name"])} · {int(item["quantity"])} × ${item["unit_cents"]/100:,.2f} = {escape(patch["after"])}.'
            correction = f"""<div class="notice ok"><b>Amount verified on line {int(patch['line'])}</b> <a class="inspect" data-line="{int(patch['line'])}" href="#source">See original ↓</a>
              <p>The source reads <code>{escape(patch['before']).replace("O","<mark>O</mark>")}</code>. We read the letter O as the digit 0.</p><p><strong>{math}</strong></p>No price change. Original retained.</div>"""
        if not detail_text and not data.get("call_id"):
            continue
        call = f'<details><summary>{escape(data.get("tool") or "Tool ID")}</summary><p>Request</p><code>{escape(data["call_id"])}</code><p>Result</p><code>{escape(data.get("result_id") or "Not recorded")}</code></details>' if data.get("call_id") else ""
        metrics = escape(data.get("model", ""))
        if data.get("elapsed_ms"):
            metrics += f" · {int(data['elapsed_ms'])} ms · {int(data['input_tokens'])} in / {int(data['output_tokens'])} out"
        status = data.get("status") or data.get("verdict") or data.get("decision", {}).get("recommendation") or ""
        title = labels.get(kind, kind.replace("_", " ").capitalize())
        steps.append(f"""<li><small>{escape(str(status))}</small>
                 <b>{escape(title)}</b><p>{escape(str(detail_text or ""))}</p>
                 {call}<div class="meta">{metrics}</div></li>""")
    evidence = ""
    if stock:
        data_rows = "".join(f'<tr><th scope="row">{escape(s["sku"])}</th><td>{int(s["requested"])}</td>'
                            f'<td>{int(s["available"]) if s.get("available") is not None else "Unknown"}</td></tr>'
                            for s in stock)
        evidence = f"""<section class="panel"><h2>Inventory evidence</h2><table><thead>
            <tr><th>Item</th><th>Requested</th><th>Available</th></tr></thead><tbody>{data_rows}</tbody></table></section>"""
    source = ""
    for path, digest in fixtures().items():
        if digest == row["source_sha256"] and path.name == row["source"]:
            try:
                text, _ = source_text(path, verified(path)[0])
                lines = "".join(f"<li>{escape(s)}</li>" for s in text.splitlines())
                source = f'<details class="panel" id="source"><summary>Original source text</summary><ol class="source">{lines}</ol></details>'
            except (OSError, ParseError, subprocess.SubprocessError):
                pass
            break
    pinned = bool(source)
    if not source and original and hashlib.sha256(original).hexdigest() == row["source_sha256"]:
        try:
            text, _ = source_text(Path(row["source"]), original)
            lines = "".join(f"<li>{escape(s)}</li>" for s in text.splitlines())
            source = f'<details class="panel" id="source"><summary>Original source text</summary><ol class="source">{lines}</ol></details>'
        except (OSError, ParseError, UnicodeError, subprocess.SubprocessError):
            pass
    if not source and correction:
        correction = re.sub(r'<a class="inspect".*?</a>', '', correction)
    links = []
    if pinned:
        links.append(f'<a href="/?fixture={quote(row["source"])}#start">Review this file again</a>')
        if row["source"] == "invoice_1012.txt":
            links.append('<a href="/?fixture=invoice_1012.pdf#start">Try the PDF →</a>')
    if invoice:
        links.append(f'<a class="history-link" href="/?q={quote(invoice["number"])}#history">Related runs</a>')
    return layout(number, f"""
      <a class="back" href="/">← Review desk</a>
      <header><div><p class="eyebrow">{escape(row['source'])} / {mode(row)}</p>
      <h1>{number}</h1><p>{vendor}</p></div>{pill(row["status"])}</header>
      <div class="jumps"><a href="#trail">Decision trail ↓</a><a href="#evidence">Test the decision ↓</a><a href="#audit">Audit log ↓</a></div>
      <div class="columns detail"><div class="primary">
      <section class="panel summary">{properties}{correction}
      {f'<div class="notice issue">{review}</div>' if review else ''}
      {payment}<p class="action">{escape(next_step(row))}</p><div class="follow">{''.join(links)}</div></section>
      <section class="panel evidence" id="evidence" data-run="{escape(row["run_id"])}"><h2>Test the decision</h2>
       <div class="comparison"></div><div class="hypothesis"></div>
       <a class="link" download="evidence-{escape(row["run_id"])}.json" href="/api/runs/{escape(row["run_id"])}/evidence">Save evidence for replay ↓</a>
      </section>
      {decision_panel(row)}{purchasing_panel(row)}
      {revision_evidence(row, alternatives or [])}
      {line_table}
      {evidence}
      {source}
      <details class="panel" id="audit"><summary>Audit log · {len(trace)} events</summary><ol class="trace">{''.join(timeline)}</ol>
      <a class="link" href="/api/runs/{escape(row["run_id"])}">Open JSON record ↗</a></details></div>
      <aside class="panel" id="trail" tabindex="-1"><h2>Decision trail</h2><ol class="steps">{''.join(steps)}</ol></aside></div>""")


def serve(db_path: Path, port: int, provider=None) -> None:
    assets = {"/review.css": "text/css", "/review.js": "text/javascript"}
    # Only the in-flight index is locked. Each review owns its SQLite connection.
    index_lock, workers = Lock(), BoundedSemaphore(3)
    active = {}
    inbox_progress = {}

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def respond(self, status, media, data, location=None):
            if status >= 400:
                reason = data.decode()
                if self.path.startswith("/api/"):
                    media, data = "application/json", json.dumps({"error":reason, "status":status}).encode()
                else:
                    media = "text/html"
                    data = layout("Review interrupted", f'<section class="panel"><h1>Review interrupted</h1><p>{escape(reason)}</p><p>Check the latest saved result before retrying.</p><a class="link" href="/">Return to review desk →</a></section>').encode()
            self.send_response(status)
            self.send_header("Content-Type", media + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(data)

        def allowed(self):
            port = self.server.server_port
            if self.headers.get("Host") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                self.respond(400, "text/plain", b"Use the loopback address")
                return False
            return True

        def do_GET(self):
            if not self.allowed():
                return
            target = urlsplit(self.path)
            if target.path == "/api/intake":
                with closing(sqlite3.connect(db_path)) as db:
                    rows = db.execute("SELECT i.filename,i.origin,i.state,COALESCE(i.run_id,''),COALESCE(i.note,''),COALESCE(o.status,'') FROM incoming_invoices i LEFT JOIN outcomes o ON o.run_id=i.run_id ORDER BY i.id DESC LIMIT 8").fetchall()
                self.respond(200,"application/json",json.dumps(rows).encode())
                return
            if target.path == "/api/progress":
                fixture = parse_qs(target.query).get("fixture", [""])[0]
                with index_lock:
                    run_id = active.get(fixture)
                    if not fixture:
                        ids = [*active.values(), inbox_progress.get("id")]
                        ids = [i for i in ids if i]
                        run_id = ids[0] if len(ids) == 1 else None
                with closing(Store(db_path)) as store:
                    events = [e["event"] for e in store.trace(run_id)] if run_id else []
                self.respond(200, "application/json", json.dumps(events).encode())
                return
            if target.path in assets:
                self.respond(200, assets[target.path], (ROOT / "go-native" / target.path[1:]).read_bytes())
                return
            api = target.path.startswith("/api/")
            replay = re.fullmatch(r"/api/runs/([0-9a-f]{32})/(evidence|scenario)", target.path)
            if replay:
                # Even an accidental write in the preview SQL fails on this connection.
                with closing(sqlite3.connect(db_path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
                    evidence = (ROOT/"go-native/evidence.sql").read_text()
                    rows = [json.loads(r[0]) for r in db.execute(evidence,(replay[1],))]
                    if not rows:
                        self.respond(404, "text/plain", b"Run unavailable")
                        return
                    if replay[2]=="scenario":
                        try:
                            p = parse_qs(target.query,keep_blank_values=True,max_num_fields=2)
                            sku_name, units = p["sku"][0],int(p["units"][0])
                            if not sku_name or len(sku_name.encode())>256 or not -(2**63)<=units<2**63:
                                raise ValueError
                        except (KeyError,ValueError):
                            self.respond(400,"text/plain",b"Specify a product and whole units")
                            return
                        query = (ROOT/"go-native/scenario.sql").read_text()
                        result = db.execute(query,(json.dumps(rows[0]),sku_name,units)).fetchone()
                        if not result:
                            self.respond(422,"text/plain",b"Choose a captured product and a valid quantity")
                            return
                        rows = json.loads(result[0])
                    self.respond(200,"application/json",json.dumps(rows).encode())
                return
            run = re.fullmatch(r"/(?:api/)?runs/([0-9a-f]{32})", target.path)
            if not run and target.path not in ("/", "/api/runs"):
                self.respond(404, "text/plain", b"Not found")
                return
            with closing(Store(db_path)) as store:
                if run:
                    rows, _ = read_history(store, {}, run_id=run[1])
                    if not rows:
                        self.respond(404, "text/plain", b"No such invoice run")
                        return
                    result = rows[0]
                    trace = store.trace(run[1])
                    alts = store.competing_versions(result["source_sha256"], result["source"])
                    if api:
                        result["trace"] = trace
                        result["competing_versions"] = [
                            {"source": src["name"], "source_sha256": src["sha256"], "invoice": alt["invoice"]}
                            for alt in alts for src in alt["sources"]]
                        for event in trace:
                            if event["event"] in ("proposal", "grok_reconsideration"):
                                result[event["event"]] = event["detail"]
                        page = json.dumps(result)
                    else:
                        raw = store.db.execute("SELECT CAST(content AS BLOB) FROM incoming_invoices WHERE digest=? AND filename=? LIMIT 1",
                                               (result["source_sha256"], result["source"])).fetchone()
                        page = detail(result, trace, alts, raw[0] if raw else None)
                else:
                    status = parse_qs(target.query).get("status", [""])[0]
                    if status and status not in STATUS:
                        self.respond(400, "text/plain", b"Unknown status filter")
                        return
                    try:
                        params = parse_qs(target.query, max_num_fields=12)
                        rows, meta = read_history(store, params, api)
                    except ValueError:
                        self.respond(400, "text/plain", b"Check the page number and search terms")
                        return
                    page = (json.dumps(rows) if api else queue(rows, status, provider, params.get("fixture", [""])[0], meta))
            self.respond(200, "application/json" if api else "text/html", page.encode())

        def do_POST(self):
            if not self.allowed():
                return
            api = self.path.startswith("/api/")
            route = self.path.removeprefix("/api") if api else self.path
            if route not in ("/runs", "/runs/grok", "/runs/simulate") and (api or route != "/cases"):
                self.respond(404, "text/plain", b"Not found")
                return
            origin = self.headers.get("Origin")
            if (origin or not api) and origin != "http://" + self.headers["Host"]:
                self.respond(403, "text/plain", b"Unexpected origin")
                return
            expected = "application/json" if api else "application/x-www-form-urlencoded"
            if self.headers.get_content_type() != expected:
                self.respond(415, "text/plain", b"Invalid content type")
                return
            if provider and route in ("/runs", "/runs/simulate"):
                self.respond(404, "text/plain", b"Test route disabled on the live desk")
                return
            if route == "/runs/grok" and not provider:
                self.respond(503, "text/plain", b"Live review is disabled")
                return
            try:
                size = int(self.headers.get("Content-Length", -1))
                if not 0 <= size <= 4096 or self.headers.get("Transfer-Encoding"):
                    raise ValueError
                raw = self.rfile.read(size)
                if api:
                    params = json.loads(raw, object_pairs_hook=unique_fields)
                else:
                    fields = parse_qs(raw.decode(), keep_blank_values=True, max_num_fields=8)
                    if any(len(v) != 1 for v in fields.values()):
                        raise ValueError
                    params = {k: v[0] for k, v in fields.items()}
                    if route == "/cases":
                        with closing(Store(db_path)) as store:
                            if update_case(store, params):
                                self.respond(303, "text/plain", b"", "/runs/" + params["run_id"])
                            else:
                                self.respond(409, "text/plain", b"Case changed or closed. Open the latest decision.")
                        return
                    if params.get("review_only", "on") != "on":
                        raise ValueError
                    params["review_only"] = params.get("review_only") == "on"
                if not isinstance(params, dict) or set(params) - {"fixture", "review_only"}:
                    raise ValueError
                skip, chosen = params.get("review_only", False), params.get("fixture", "")
                known = {path.name: path for path in fixtures()}
                if type(skip) is not bool or not isinstance(chosen,str) or (chosen != "" if route == "/runs" else chosen not in known):
                    raise ValueError
            except (Unavailable, PermissionError, OSError):
                self.respond(403, "text/plain", b"Reviewer authentication required")
                return
            except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                self.respond(400, "text/plain", b"Invalid sample request")
                return
            live = route == "/runs/grok"
            if not workers.acquire(blocking=False):
                self.respond(409, "text/plain", b"Three reviews are running. Try again shortly.")
                return
            run_id = None
            if live:
                with index_lock:
                    if chosen not in active:
                        run_id = active[chosen] = uuid4().hex
                if not run_id:
                    workers.release()
                    self.respond(409, "text/plain", b"This invoice is already under review.")
                    return
            try:
                with closing(Store(db_path)) as store:
                    if route == "/runs":
                        pins = fixtures()
                        results = Workflow(store).run(sorted(pins), review_only=skip, fixture_digests=pins)
                    else:
                        run = AgentRun(store, provider if live else None)
                        results = [run.run(known[chosen], skip, run_id=run_id)]
                    if api:
                        for result in results:
                            result["trace"] = store.trace(result["run_id"])
                        self.respond(201, "application/json", json.dumps(results if route == "/runs" else results[0]).encode())
                    else:
                        location = "/" if route == "/runs" else "/runs/" + results[0]["run_id"]
                        self.respond(303, "text/plain", b"", location)
            except (ParseError, OSError, sqlite3.Error):
                self.respond(422, "text/plain", b"Review could not complete. Check source and ledger.")
            finally:
                if live:
                    with index_lock:
                        active.pop(chosen, None)
                workers.release()

    # The very first GET may be an inbox poll before the worker has opened SQLite.
    with closing(Store(db_path)):
        pass
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        from .inbox import run_python
        stop = Event()
        watcher = Thread(target=run_python,args=(db_path,provider,inbox_progress,stop),daemon=True)
        watcher.start()
        print(f"Invoice review at http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            watcher.join(2)
