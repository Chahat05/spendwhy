"""Changes spendwhy may make, and the rules around them.

An action goes proposed -> approved -> applied -> (undone). The rules:
- Only a person approves, from the CLI (`spendwhy approve A2 --by NAME`). The MCP server has no
  approve tool, so an agent cannot approve its own proposal.
- The approval is bound to the sha256 of the action's payload. If the payload changes after
  approval, apply refuses.
- Apply writes a receipt (JSON + Markdown): who approved, what changed row by row, the SQL that
  measures the effect before and after, and the command that undoes it. Receipts are hash-chained.
- Undo reverses exactly what the receipt says was changed and checks the measurement is back to
  its "before" value. Undo is CLI only too.

Two kinds of action ship:
- tag_fix: fill a missing cost-allocation tag on usage line items, in spendwhy's allocation layer
  (the `tag_overrides` table that the `costs` view merges in). It never touches the cloud account;
  the receipt also carries the equivalent `aws resourcegroupstaggingapi tag-resources` commands
  for AWS resources, as text, for someone to run on purpose.
- ticket: write a ticket (Markdown) for the owner of the biggest driver, with every number's SQL.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path

import duckdb

from .analyze import Ledger, lit, scope_pred, tag_expr

SYNONYMS = {"env": "environment", "environment": "environment", "stage": "environment",
            "app": "application", "application": "application", "service": "application",
            "bu": "business_unit", "businessunit": "business_unit", "business_unit": "business_unit",
            "team": "team", "owner": "owner", "costcenter": "cost_center", "cost_center": "cost_center"}
MAJORITY = 0.9
MIN_TAGGED_ROWS = 5


class NotApproved(Exception):
    pass


def _canon(key: str) -> str:
    k = re.sub(r"[^a-z0-9_]", "", key.strip().lower().replace("-", "_").replace(" ", "_"))
    return SYNONYMS.get(k, SYNONYMS.get(k.replace("_", ""), k))


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _now() -> str:
    return dt.datetime.now().replace(microsecond=0).isoformat()


def _next_id(con, prefix: str = "A") -> str:
    n = con.execute("SELECT count(*) FROM actions").fetchone()[0]
    return f"{prefix}{n + 1}"


def _save(con, kind: str, title: str, payload: dict) -> dict:
    sha = _sha(payload)
    row = con.execute("SELECT id FROM actions WHERE payload_sha256 = ? AND status IN ('proposed', 'approved')",
                      [sha]).fetchone()
    if row:
        return get(con, row[0])
    aid = _next_id(con)
    con.execute("INSERT INTO actions (id, kind, title, payload, payload_sha256, status, proposed_at) "
                "VALUES (?, ?, ?, ?, ?, 'proposed', ?)", [aid, kind, title, json.dumps(payload, default=str), sha, _now()])
    return get(con, aid)


def get(con, aid: str) -> dict:
    r = con.execute("SELECT id, kind, title, payload, payload_sha256, status, proposed_at, approved_by, approved_at, "
                    "approved_sha256, applied_at, receipt_id, undone_at FROM actions WHERE id = ?", [aid]).fetchone()
    if not r:
        raise KeyError(f"No action {aid}")
    keys = ["id", "kind", "title", "payload", "payload_sha256", "status", "proposed_at", "approved_by",
            "approved_at", "approved_sha256", "applied_at", "receipt_id", "undone_at"]
    d = dict(zip(keys, r))
    d["payload"] = json.loads(d["payload"])
    for k in ("proposed_at", "approved_at", "applied_at", "undone_at"):
        d[k] = d[k].isoformat() if d[k] else None
    return d


def list_actions(con) -> list[dict]:
    ids = [r[0] for r in con.execute("SELECT id FROM actions ORDER BY proposed_at, id").fetchall()]
    return [get(con, i) for i in ids]


# --------------------------------------------------------------------------- proposals

def _coverage_sql(scope: str, key: str, col: str) -> str:
    return f"""{scope}
SELECT sum(abs({col})) FILTER (WHERE {tag_expr(key)} IS NOT NULL) / nullif(sum(abs({col})), 0) AS covered_share,
       coalesce(sum(abs({col})) FILTER (WHERE {tag_expr(key)} IS NULL), 0) AS untagged_spend,
       count(*) FILTER (WHERE {tag_expr(key)} IS NULL) AS untagged_line_items
FROM s"""


def _scope(result: dict) -> str:
    pred = scope_pred(result["category"], result.get("currency_filter"))
    cat = f"{pred} AND " if pred else ""
    return f"""WITH s AS (
  SELECT * FROM costs
  WHERE {cat}week IN (DATE {lit(result['prev_week'])}, DATE {lit(result['week'])})
    AND charge_category = 'Usage'
)"""


def propose_tag_fixes(con, result: dict, keys: list[str] | None = None) -> list[dict]:
    """For each required tag key, find usage lines in scope missing it and infer a value only from
    evidence: the same key under another spelling on the same line, or a >=90% majority value in the
    same account. Lines with no such evidence are left for a person (counted, not guessed).
    Returns at most one action covering every key."""
    led = Ledger(con, prefix="t")
    col = result["metric"]["column"]
    scope = _scope(result)
    keys = keys or result["tag_keys"]
    fixes, unresolved, measure, before, evidence = [], {}, {}, {}, []
    for key in keys:
        tq, _, missing = led.run(f"Usage lines in scope missing tag '{key}'", f"""{scope}
SELECT resource_id, sub_account, tags, sum(abs({col})) AS spend, count(*) AS line_items, any_value(provider) AS provider
FROM s
WHERE {tag_expr(key)} IS NULL
GROUP BY resource_id, sub_account, tags
ORDER BY spend DESC, resource_id""")
        mq, _, maj = led.run(f"Majority '{key}' value per account (share of that account's tagged spend)", f"""{scope},
v AS (
  SELECT sub_account, {tag_expr(key)} AS value, sum(abs({col})) AS spend, count(*) AS n
  FROM s WHERE {tag_expr(key)} IS NOT NULL GROUP BY 1, 2
)
SELECT sub_account, arg_max(value, spend) AS value, max(spend) / nullif(sum(spend), 0) AS share, sum(n) AS tagged_rows
FROM v GROUP BY sub_account ORDER BY sub_account""")
        majority = {a: (v, sh, n) for a, v, sh, n in maj}
        per, u_spend, u_rows = {}, 0.0, 0
        for rid, acct, tags, spend, n, provider in missing:
            value, why, alias = None, None, None
            if tags:
                for k, v in json.loads(tags).items():
                    if k != key and _canon(k) == _canon(key) and v not in (None, ""):
                        value, why, alias = str(v), f"same line has '{k}'='{v}'", k
                        break
            if value is None and acct in majority:
                v, sh, tn = majority[acct]
                if sh is not None and sh >= MAJORITY and tn >= MIN_TAGGED_ROWS:
                    value, why = v, f"{sh:.0%} of {acct}'s tagged usage has {key}={v} ({tn} lines) [{mq}]"
            if value is None or rid is None:
                u_spend += spend or 0.0
                u_rows += n
                continue
            f = per.setdefault(rid, {"resource_id": rid, "key": key, "value": value, "evidence": why,
                                     "spend": 0.0, "line_items": 0, "provider": provider, "sub_account": acct,
                                     "via": "alias" if alias else "account_majority", "alias": alias})
            f["spend"] += spend or 0.0
            f["line_items"] += n
        sql = _coverage_sql(scope, key, col)
        cq, _, cov = led.run(f"Tag coverage for '{key}' (usage, both weeks) before any fix", sql)
        measure[key] = sql
        before[key] = {"covered_share": cov[0][0], "untagged_spend": cov[0][1], "untagged_line_items": cov[0][2]}
        unresolved[key] = {"spend": u_spend, "line_items": u_rows}
        fixes += sorted(per.values(), key=lambda f: (-f["spend"], f["resource_id"]))
        evidence += [q for q in led.queries if q["id"] in (tq, mq, cq)]
    if not fixes:
        return []
    resources = {f["resource_id"] for f in fixes}
    spend = {}
    for f in fixes:
        spend[f["resource_id"]] = max(spend.get(f["resource_id"], 0.0), f["spend"])
    payload = {"keys": keys, "scope": {"category": result["category"], "weeks": [result["prev_week"], result["week"]],
                                       "metric": col, "charge_category": "Usage"},
               "fixes": fixes, "resources": len(resources), "fix_spend": sum(spend.values()),
               "unresolved": unresolved, "coverage_before": before, "measure_sql": measure,
               "evidence_queries": evidence}
    payload["finout_virtual_tag_drafts"] = [finout_vtag_draft(k, [f for f in fixes if f["key"] == k]) for k in keys
                                            if any(f["key"] == k for f in fixes)]
    left = sum(u["line_items"] for u in unresolved.values())
    title = (f"Fill missing {' + '.join(keys)} tags on {len(resources)} resources (${payload['fix_spend']:,.2f} usage) "
             f"from evidence; {left} lines need a person")
    return [_save(con, "tag_fix", title, payload)]


FINOUT_COST_CENTER = {"AWS": "AWS", "Microsoft": "Azure", "Google Cloud": "GCP", "Google": "GCP"}
FINOUT_ACCOUNT_KEY = {"AWS": "aws_account_name"}


def finout_vtag_draft(key: str, fixes: list[dict]) -> dict:
    """The same fix expressed as a Finout Virtual Tags API V2 body, staged (setAsLive=false). spendwhy
    never sends it. Keys/types other than the tag itself must be confirmed with the Query Language API
    V2 /keys endpoint first; those are marked CONFIRM."""
    rules, seen = [], set()
    for f in fixes:
        cc = FINOUT_COST_CENTER.get(f["provider"] or "", f["provider"] or "CONFIRM")
        if cc in seen:
            continue
        seen.add(cc)
        rules.append({"to": {"key": key, "costCenter": cc},
                      "filters": {"costCenter": cc, "key": key, "type": "tag", "operator": "exists"}})
    alias = {}
    for f in fixes:
        if f["via"] == "alias":
            alias[(FINOUT_COST_CENTER.get(f["provider"] or "", "CONFIRM"), f["alias"])] = True
    for cc, a in alias:
        rules.append({"to": {"key": a, "costCenter": cc},
                      "filters": {"costCenter": cc, "key": a, "type": "tag", "operator": "exists"}})
    by_value = {}
    for f in fixes:
        if f["via"] == "account_majority":
            cc = FINOUT_COST_CENTER.get(f["provider"] or "", "CONFIRM")
            by_value.setdefault((f["value"], cc), set()).add(f["sub_account"])
    for (value, cc), accts in sorted(by_value.items()):
        rules.append({"to": value, "filters": {"AND": [
            {"costCenter": cc, "key": FINOUT_ACCOUNT_KEY.get(cc, "CONFIRM_account_key"),
             "type": "CONFIRM_via_/keys", "operator": "oneOf", "value": sorted(accts)},
            {"costCenter": cc, "key": key, "type": "tag", "operator": "notExists"}]}})
    return {"method": "POST", "url": "https://app.finout.io/v2/virtual-tags?setAsLive=false",
            "body": {"name": f"{key} (filled)", "rules": rules, "defaultValue": "Untagged",
                     "versionMetadata": {"changeDescription": f"spendwhy: fill missing '{key}' from evidence"}},
            "note": "Draft only, not sent. Rules run top to bottom: keep the real tag, then other spellings, "
                    "then account-majority fills. Confirm CONFIRM_* keys with GET /v2/query-language/keys."}


def propose_ticket(con, result: dict) -> dict | None:
    d = result["drill"]
    if not d or result["total"]["change"] <= 0:
        return None
    path = " / ".join(f"{s['dim'].replace('tag:', '')}={s['item']}" for s in d[:-1])
    usage_growth = d[0]["parent_change"]
    share = d[0]["share_of_parent"] or 0
    lines = [f"# {result['category'] or 'Cloud'} usage up ${usage_growth:,.2f} week over week, {share:.0%} of it in {path}",
             "",
             f"Week of {result['week']} vs {result['prev_week']} ({result['metric']['column']}).", "",
             f"- Net change: ${result['total']['prev']:,.2f} -> ${result['total']['cur']:,.2f} "
             f"({result['total']['change']:+,.2f}) [{result['total']['q']}]"]
    for s in d[:-1]:
        lines.append(f"- {s['dim'].replace('tag:', 'tag ')}={s['item']}: usage {s['change']:+,.2f} "
                     f"({(s['share_of_parent'] or 0):.0%} of its parent) [{s['q']}]")
    for l in result["leaf"]:
        rate = ""
        if l["unit_cost_prev"] and l["unit_cost_cur"]:
            p0, p1 = l["unit_cost_prev"], l["unit_cost_cur"]
            rate = (f"at ${p1:.4g} per unit both weeks" if abs(p1 - p0) < 1e-6 * max(1, abs(p0))
                    else f"unit cost ${p0:.4g} -> ${p1:.4g}")
        lines.append(f"- {l['label'] or l['sku']}: {l['change']:+,.2f}, {l['qty_prev']:,.1f} -> {l['qty_cur']:,.1f} "
                     f"{l['unit']} {rate} [{l['q_change']}, {l['q']}]")
    v = result["volume_rate"]
    lines += [f"- Usage change split: volume {v['volume']:+,.2f}, rate {v['rate']:+,.2f}, new SKUs {v['new_skus']:+,.2f}, "
              f"stopped SKUs {v['stopped_skus']:+,.2f} [{v['q']}]", "",
              "Questions for the owner: was this planned? If it stays, is on-demand still the right way to buy it?", "",
              "## SQL behind every number", ""]
    used = {result["total"]["q"], v["q"], *[s["q"] for s in d], *[l["q"] for l in result["leaf"]]}
    for q in result["queries"]:
        if q["id"] in used:
            lines += [f"### [{q['id']}] {q['title']}", "```sql", q["sql"], "```", ""]
    owner = None
    for k in result["tag_keys"][1:]:
        b = result["breakdowns"].get(f"tag:{k}")
        if b and b["items"]:
            owner = f"{k}={b['items'][0]['item']}"
    payload = {"title": lines[0][2:], "owner_hint": owner, "body_md": "\n".join(lines), "week": result["week"]}
    short = " / ".join(x["item"] for x in d[:-1])
    sign = "+" if usage_growth >= 0 else "-"
    return _save(con, "ticket", f"Ticket to owner: {result['category'] or 'Cloud'} usage {sign}${abs(usage_growth):,.2f} w/w, "
                 f"{share:.0%} in {short}", payload)


# --------------------------------------------------------------------------- approve / apply / undo

def approve(con, aid: str, by: str) -> dict:
    if not by or not by.strip():
        raise ValueError("Approval needs a name (--by).")
    a = get(con, aid)
    if a["status"] != "proposed":
        raise ValueError(f"{aid} is {a['status']}, not proposed.")
    con.execute("UPDATE actions SET status = 'approved', approved_by = ?, approved_at = ?, approved_sha256 = ? "
                "WHERE id = ?", [by.strip(), _now(), a["payload_sha256"], aid])
    return get(con, aid)


def _measure(con, sqls: dict) -> dict:
    out = {}
    for key, sql in sqls.items():
        r = con.execute(sql).fetchone()
        out[key] = {"covered_share": r[0], "untagged_spend": r[1], "untagged_line_items": r[2]}
    return out


def _write_receipt(home: Path, rec: dict) -> dict:
    d = home / "receipts"
    head = d / "HEAD"
    rec["prev_receipt_sha256"] = head.read_text().strip() if head.exists() else None
    body = json.dumps(rec, indent=1, sort_keys=True, default=str)
    rec["sha256"] = hashlib.sha256(body.encode()).hexdigest()
    (d / f"{rec['id']}.json").write_text(json.dumps(rec, indent=1, sort_keys=True, default=str))
    (d / f"{rec['id']}.md").write_text(_receipt_md(rec))
    head.write_text(rec["sha256"])
    return rec


def _receipt_md(r: dict) -> str:
    L = [f"# spendwhy receipt {r['id']}: {r['event']} {r['action_id']}", "",
         f"- Action: {r['title']}", f"- Kind: {r['kind']}", f"- Approved by: {r['approved_by']} at {r['approved_at']}",
         f"- Payload sha256: {r['payload_sha256']}", f"- When: {r['at']}"]
    if "measure" in r:
        for key in r["measure"]["before"]:
            b, a = r["measure"]["before"][key], r["measure"]["after"][key]
            L.append(f"- Tag '{key}' coverage: {(b['covered_share'] or 0):.2%} -> {(a['covered_share'] or 0):.2%}; "
                     f"untagged spend {(b['untagged_spend'] or 0):,.2f} -> {(a['untagged_spend'] or 0):,.2f}")
        for key, sql in r["measure"]["sql"].items():
            L += ["", f"Measured '{key}' with:", "```sql", sql, "```"]
    if r.get("changes"):
        L += ["", f"Changed ({len(r['changes'])}):"]
        L += [f"- {c}" for c in r["changes"][:50]]
    if r.get("cloud_commands"):
        L += ["", "Equivalent cloud commands (NOT run by spendwhy):", "```sh", *r["cloud_commands"][:20], "```"]
    if r.get("undo"):
        L += ["", f"Undo: `{r['undo']}`"]
    L += ["", f"Previous receipt sha256: {r.get('prev_receipt_sha256')}"]
    return "\n".join(L) + "\n"


def _receipt_id(con, home: Path) -> str:
    return f"R{len(list((home / 'receipts').glob('R*.json'))) + 1:03d}"


def apply(con, home: Path, aid: str) -> dict:
    a = get(con, aid)
    if a["status"] != "approved" or not a["approved_by"]:
        raise NotApproved(f"{aid} is {a['status']}. A person has to run `spendwhy approve {aid} --by NAME` first.")
    if a["approved_sha256"] != _sha(a["payload"]) or a["approved_sha256"] != a["payload_sha256"]:
        raise NotApproved(f"{aid} changed after it was approved; approve it again.")
    p = a["payload"]
    rec = {"id": _receipt_id(con, home), "event": "applied", "action_id": aid, "kind": a["kind"], "title": a["title"],
           "approved_by": a["approved_by"], "approved_at": a["approved_at"], "payload_sha256": a["payload_sha256"],
           "at": _now(), "undo": f"spendwhy undo {aid} --by NAME"}
    con.execute("BEGIN")
    try:
        if a["kind"] == "tag_fix":
            before = _measure(con, p["measure_sql"])
            changed, skipped = [], []
            for f in p["fixes"]:
                hit = con.execute("SELECT action_id FROM tag_overrides WHERE resource_id = ? AND tag_key = ?",
                                  [f["resource_id"], f["key"]]).fetchone()
                if hit:
                    skipped.append(f"{f['resource_id']}: already set by {hit[0]}")
                    continue
                con.execute("INSERT INTO tag_overrides VALUES (?, ?, ?, ?)", [f["resource_id"], f["key"], f["value"], aid])
                changed.append(f"{f['resource_id']}: {f['key']} = {f['value']} ({f['evidence']})")
            after = _measure(con, p["measure_sql"])
            rec.update(changes=changed, skipped=skipped,
                       measure={"sql": p["measure_sql"], "before": before, "after": after},
                       cloud_commands=[f"aws resourcegroupstaggingapi tag-resources --resource-arn-list {f['resource_id']} "
                                       f"--tags {f['key']}={f['value']}" for f in p["fixes"]
                                       if str(f["resource_id"]).startswith("arn:")])
        elif a["kind"] == "ticket":
            path = home / "tickets" / f"{aid}.md"
            path.write_text(p["body_md"] + "\n")
            rec.update(changes=[f"wrote {path.name} ({hashlib.sha256(path.read_bytes()).hexdigest()[:12]})"],
                       ticket_path=str(path))
        else:
            raise ValueError(f"Unknown action kind {a['kind']}")
        con.execute("UPDATE actions SET status = 'applied', applied_at = ?, receipt_id = ? WHERE id = ?",
                    [_now(), rec["id"], aid])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return _write_receipt(home, rec)


def undo(con, home: Path, aid: str, by: str) -> dict:
    if not by or not by.strip():
        raise ValueError("Undo needs a name (--by).")
    a = get(con, aid)
    if a["status"] != "applied":
        raise ValueError(f"{aid} is {a['status']}; only applied actions can be undone.")
    applied = json.loads((home / "receipts" / f"{a['receipt_id']}.json").read_text())
    rec = {"id": _receipt_id(con, home), "event": "undone", "action_id": aid, "kind": a["kind"], "title": a["title"],
           "approved_by": by.strip(), "approved_at": _now(), "payload_sha256": a["payload_sha256"], "at": _now(),
           "undoes_receipt": applied["id"]}
    con.execute("BEGIN")
    try:
        if a["kind"] == "tag_fix":
            n = con.execute("SELECT count(*) FROM tag_overrides WHERE action_id = ?", [aid]).fetchone()[0]
            con.execute("DELETE FROM tag_overrides WHERE action_id = ?", [aid])
            after = _measure(con, a["payload"]["measure_sql"])
            want = applied["measure"]["before"]
            ok = all(abs((after[t][k] or 0) - (want[t][k] or 0)) < 1e-9 for t in want for k in want[t])
            rec.update(changes=[f"removed {n} tag overrides written by {aid}"],
                       measure={"sql": a["payload"]["measure_sql"], "before": applied["measure"]["after"], "after": after},
                       restored_exactly=ok)
            if not ok:
                raise RuntimeError("Undo did not restore the measured state; rolled back.")
        elif a["kind"] == "ticket":
            path = Path(applied["ticket_path"])
            closed = home / "tickets" / "withdrawn"
            closed.mkdir(exist_ok=True)
            if path.exists():
                path.replace(closed / path.name)
            rec.update(changes=[f"moved {path.name} to tickets/withdrawn/"], restored_exactly=True)
        con.execute("UPDATE actions SET status = 'undone', undone_at = ? WHERE id = ?", [_now(), aid])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return _write_receipt(home, rec)
