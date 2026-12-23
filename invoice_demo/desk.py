"""Search and exception ownership. Original financial outcomes are immutable."""
from html import escape
import hmac
import json
import os
from urllib.parse import urlencode

from .purchasing import SHARED
from .providers import credential
from .store import now

HISTORY = (SHARED / "history.sql").read_text()
RECOVER = (SHARED / "recover.sql").read_text()
ACTION = (SHARED / "action.sql").read_text()
COUNTS = ("SELECT o.status,count(*) " + HISTORY[HISTORY.index("FROM run_index i JOIN outcomes"):HISTORY.index("ORDER BY i.id DESC")]
          + " GROUP BY o.status")
OWNERS = ("Accounts payable", "Procurement", "Receiving", "Finance")


def read_history(store, params, api=False, run_id=""):
    q = params.get("q", [""])[0].strip()
    status = params.get("status", [""])[0]
    view = params.get("view", ["all"])[0]
    page = int(params.get("page", ["1"])[0])
    if "\0" in q or len(q) > 128 or len(q.split()) > 12 or view not in ("all", "current", "inbox") or not 1 <= page <= 1_000_000:
        raise ValueError("Check the page or search query")
    with store.atomic():
        store.db.execute(RECOVER)
    size = 100 if api else 25
    args = (status, view, json.dumps(q.split()), run_id)
    rows = []
    for raw in store.db.execute(HISTORY, (*args, size, (page-1)*size)):
        row = json.loads(raw[0])
        row.update(recorded_at=raw[1], reasons=raw[2], prior_reasons=raw[3], owner=raw[4], action=raw[5],
                   sequence=raw[6], note=raw[7], latest=raw[8], previous=raw[9])
        rows.append(row)
    if run_id:
        return rows, {}
    counts = dict(store.db.execute(COUNTS, ("", *args[1:])))
    total = counts.get(status, 0) if status else sum(counts.values())
    return rows, dict(counts=counts, page=page, pages=max(1, (total + size-1)//size), q=q, view=view,
                      total=total, jobs=store.db.execute("SELECT source,stage,updated,run_id FROM jobs ORDER BY updated DESC LIMIT 8").fetchall())


def navigation(meta, selected):
    q, view, page, last = meta["q"], meta["view"], meta["page"], meta["pages"]
    def link(label, target=1, section=view):
        status = "" if section == "inbox" and view != "inbox" else selected
        query = urlencode(dict(q=q, status=status, view=section, page=target))
        return f'<a href="/?{escape(query)}#history">{escape(label)}</a>'
    prev = link("← Newer", page-1) if page>1 else ""
    more = link("Older →", page+1) if page<last else ""
    toggle = link("Current invoices" if view=="all" else "All attempts", 1, "current" if view=="all" else "all")
    inbox = link("Open exceptions", 1, "inbox") if view!="inbox" else link("Current invoices", 1, "current")
    return f'<div class="pager">{toggle}{inbox}<span>{prev} &nbsp; {page} / {last} &nbsp; {more}</span></div>'


def secured():
    return bool(os.getenv("REVIEWER_KEY") or os.getenv("REVIEWER_KEY_FILE"))


def update_case(store, p):
    if set(p) - {"run_id","sequence","owner","note","action","password"}:
        raise ValueError
    owner, note, action, key = p["owner"], p["note"].strip(), p["action"], p["run_id"]
    if "\0" in note or not p["sequence"].isascii() or not p["sequence"].isdigit() or owner not in OWNERS or not 5<=len(note)<=300 or action not in ("assigned","returned","signed"):
        raise ValueError
    if secured():
        if not hmac.compare_digest(credential("REVIEWER_KEY").encode(), p.get("password","").encode()):
            raise PermissionError
    elif action == "signed":
        raise PermissionError
    actor = "Local reviewer" if secured() else "Simulation"
    with store.atomic():
        args = (key, int(p["sequence"]), owner, action, note, now(), actor)
        if store.db.execute(ACTION,args).rowcount != 1:
            return False
        store.audit(key,"operator",action,dict(owner=owner, note=note, actor=actor))
    return True


def decision_panel(row):
    r = row
    if not r.get("latest"):
        return ""
    key = escape(r["run_id"])
    recorded = escape(r["recorded_at"])
    prefix = f'<small>Run {key[:12]} · {escape(r.get("runtime") or "Saved run")} · <time datetime="{recorded}">{recorded}</time></small>'
    if r.get("previous"):
        prefix += f'<a class="link" href="/runs/{escape(r["previous"])}">Compare prior attempt →</a>'
    if r["latest"] != r["run_id"]:
        prefix += f'<p>Historical attempt. <a class="link" href="/runs/{escape(r["latest"])}">Open latest decision →</a></p>'
    if r.get("action"):
        prefix += f'<p><b>{escape(r["owner"])} · {escape(r["action"])}</b><br>{escape(r["note"])}</p>'
    content = ""
    if r.get("reviewer") != "grok_agents" and r["latest"] == r["run_id"] and r["status"] in ("approved","needs_review","rejected") and r["action"] not in ("returned","signed"):
        opts = "".join(f'<option {"selected" if owner==r["owner"] else ""}>{owner}</option>' for owner in OWNERS)
        auth = '<label>Reviewer passphrase<input type="password" name="password" autocomplete="off" required></label>' if secured() else '<small>Simulated assignment · No external messages</small>'
        sign = '<button name="action" value="signed">Sign review</button>' if secured() and r["status"]=="approved" else ""
        content = f"""<form method="post" action="/cases" class="assignment">
        <input type="hidden" name="run_id" value="{key}"><input type="hidden" name="sequence" value="{r["sequence"]}">
        <label>Owner<select name="owner">{opts}</select></label>
        <label>Reason or next step<textarea name="note" required minlength="5" maxlength="300" placeholder="Describe the evidence to check"></textarea></label>
        {auth}<div><button name="action" value="assigned">Assign</button>
        <button name="action" value="returned">Return unpaid</button>{sign}</div>
        <small>Returning closes this attempt without payment. A fresh review checks all evidence again. No action here can override a hold.</small></form>"""
    return f'<section class="panel"><h2>Case record</h2>{prefix}{content}</section>'


def purchasing_panel(row):
    p = row.get("purchase")
    if not p:
        return ""
    values = "".join(f'<div><dt>{title}</dt><dd>{escape(p.get(key) or "Not supplied")}</dd></div>'
                     for key,title in [("supplier_id","Supplier"),("payee_id","Payee"),("po","Order"),("receiving_id","Delivery")])
    return f'<section class="panel" id="purchase"><h2>Purchase and delivery</h2><p>{escape(p["status"].replace("_"," ").capitalize())}</p><dl>{values}</dl><small>Stock is checked on every invoice. Order terms and delivered units are compared when present.</small></section>'
