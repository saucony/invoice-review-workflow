"""Evidence available to the exception analyst. Each operation is bound to one invoice."""
from dataclasses import asdict
from collections import Counter
import json
import re

from agents.document import TOOLKIT
from .contracts import Finding, sku, invoice_number
from .store import business_key, payment_version
from .validation import validate
from .providers import ROLES, Unavailable, prompt, schema

SEMANTIC = re.compile(r"(?i)\b(bank\w*|wire|settle\w*|remit\w*|cancel\w*|beneficiary|void\w*|redirect\w*|instead|paid|ignore|urgent\w*|destination|transfer|account|withdraw\w*|supersed\w*|duplicate|payment instructions|do not pay|bypass)\b")


def snapshot(run):
    """Keep the release evidence separate from the raw result sent to the model."""
    inv = run.doc.invoice
    requested = Counter()
    for line in inv.lines:
        requested[sku(line.name)] += line.quantity
    stock = run.store.inventory_for(set(requested))
    extra = []
    if run.extraction["status"] == "hold":
        extra.append(Finding("extraction_hold", run.extraction["reason"], "review"))
    if run.signals.get("payment_pressure", 0) >= .7:
        extra.append(Finding("payment_pressure", "Independently verify payment instructions", "review"))
    if not run.total_rechecked and run.signals.get("total_supported", 1) < .8:
        extra.append(Finding("total_evidence", "Check the payable amount against the source", "review"))
    purchase, commercial = run.store.purchasing(inv)
    findings = validate(inv, stock) + commercial + extra
    evidence = {"purchase": purchase, "version": payment_version(inv), "findings": [asdict(f) for f in findings],
                "stock": [dict(sku=k, requested=requested[k], available=stock.get(k)) for k in sorted(requested)]}
    return evidence, findings, extra


def read(run, tool, args):
    inv = run.doc.invoice
    if tool == "read_source":
        rows = run.original.split("\n")
        first, last = args["start_line"], args["end_line"]
        if not 1 <= first <= last <= len(rows):
            raise Unavailable("Invalid source range")
        return {"passage": [f"{i} | {rows[i-1]}" for i in range(first, last+1)]}
    if tool == "read_purchase_order":
        order, _ = run.store.purchasing(inv)
        fields = {"supplier_id", "po", "status"}
        if args["scope"] != "terms":
            fields.update(["receiving_id", "received"])
        if args["scope"] != "delivery":
            fields.add("ordered")
        return {k: v for k, v in order.items() if k in fields}
    if tool == "read_receipts" and invoice_number(args["invoice_number"]) == invoice_number(inv.number):
        key = business_key(inv)
        row = run.store.db.execute("SELECT version,receipt,amount_cents,currency FROM payments WHERE business_key=?",
                                   (key,)).fetchone()
        versions = run.store.db.execute("SELECT count(DISTINCT version) FROM documents WHERE business_key=?",
                                        (key,)).fetchone()[0]
        return {"receipt": row["receipt"] if row else None, "same_version": bool(row and row["version"] == payment_version(inv)),
                "versions": versions, "paid_cents": row["amount_cents"] if row else None}
    raise Unavailable("Request outside this invoice")


def investigate(run, feedback):
    state = {"extraction": run.extraction, "previous_conflict": feedback,
             "source_lines": run.original.count("\n") + 1}
    state["source_index"] = {name: [i for i, line in enumerate(run.original.split("\n"), 1)
                                    if re.search(pattern, line, re.I)]
                             for name, pattern in {"prior_payment": r"\b(?:paid|earlier|duplicate|copy|receipt|supersedes?)\b",
                                                   "payment_details": SEMANTIC.pattern,
                                                   "order": r"\b(?:PO[- ]?\d+|purchase order)\b"}.items()}
    if run.challenge:
        state.update(source=run.original, independent_check=run.counter)
    spec = dict(status=["clear", "hold", "reject"], reason="string")
    instructions = ROLES["investigate"]
    if run.challenge:
        spec.update(resolution=["dismissed", "unresolved"], quote="string")
        instructions += " " + ROLES["challenge"]
    report = dict(type="function", name="report_findings", strict=True, parameters=schema(**spec),
                  description="Close this investigation with a supported status and a specific reason.")
    messages = prompt(state)
    observations, stock_call = [], None
    # A required inventory check is the only prerequisite for reporting. The analyst
    # may investigate other evidence before or after it, including on a VP referral.
    for turn in range(6):
        tools = list(TOOLKIT["reads"])
        if stock_call:
            tools.append(report)
        if turn == 5:
            tools = [report] if stock_call else []
        if not tools:
            break
        if run.provider:
            args, call = run.choose(instructions, messages, tools)
            tool = call["tool"]
        else:
            tool = "report_findings" if stock_call else "read_inventory"
            if stock_call:
                status = "reject" if any(f.level == "block" for f in findings) else ("hold" if findings else "clear")
                local = {"status": status, "reason": findings[0].detail if findings else "Stock and amounts reconcile."}
            else:
                local = {"sku": "all"}
            args, call = run.model("validate", messages, schema(), tool=tool, local=local)
        if tool == "report_findings":
            if not args["reason"].strip():
                raise Unavailable("Missing analyst reason")
            return args, call, stock_call, evidence, findings, extra, observations
        if tool == "read_inventory":
            evidence, findings, extra = snapshot(run)
            key = sku(args["sku"])
            matches = [s for s in evidence["stock"] if key in ("all", s["sku"])]
            if key != "all" and not matches:
                raise Unavailable("Product is outside this invoice")
            result = {"stock": matches}
            stock_call = call
        else:
            result = read(run, tool, args)
        detail = dict(call, arguments=args, result=result, version=run.extraction["version"],
                      offered=[t["name"] for t in tools])
        if tool == "read_inventory":
            detail["evidence"] = evidence
        run.log("validation", tool, detail)
        observations.append(dict(tool=tool, call_id=call["call_id"], arguments=args,
                                 result=result if tool != "read_source" else {"lines_read": len(result["passage"])}))
        messages = messages + [
            dict(type="function_call", name=tool, call_id=call["call_id"], arguments=json.dumps(args)),
            dict(type="function_call_output", call_id=call["call_id"], output=json.dumps(result))]
    raise Unavailable("Investigation ended without inventory evidence")
