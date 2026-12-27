"""spendwhy command line."""
from __future__ import annotations

import argparse
import json
import sys

from . import __version__, actions, analyze, render, store


def _home(a):
    return store.home(a.home)


def _save_run(h, r):
    (h / "last_run.json").write_text(json.dumps(r, indent=1, default=str))


def _last_run(h):
    p = h / "last_run.json"
    if not p.exists():
        raise SystemExit("No saved run yet. Run `spendwhy why` first.")
    return json.loads(p.read_text())


def cmd_load(a):
    h = _home(a)
    src = a.file
    if a.sample == "100k":
        src = store.fetch_sample_100k()
    info = store.load(h, src)
    if a.sample == "100k":
        info["source"] = "the FinOps Foundation FOCUS 1.0 sample (sha256 checked)"
    print(f"loaded {info['rows']:,} FOCUS rows ({info['from'][:10]} to {info['to'][:10]}) from {info['source']}")
    print(f"into {info['db']}")
    if info["focus_checks"]:
        print("FOCUS checks:")
        for n in info["focus_checks"]:
            print(f"  {n}")


def cmd_weeks(a):
    h = _home(a)
    con = store.connect(h, read_only=True)
    led = analyze.Ledger(con)
    m = analyze.pick_metric(led, a.metric)
    w = analyze.weekly(led, None if a.category == "all" else a.category, m["column"], a.currency)
    top = max((abs(x["spend"]) for x in w["weeks"]), default=1) or 1
    name = "BilledCost" if m["metric"] == "billed" else "EffectiveCost"
    print(f"{a.category} spend by week ({name})  [{w['q']}]")
    for x in w["weeks"][-a.last:]:
        bar = "#" * max(0, round(28 * x["spend"] / top))
        flag = "" if x["complete"] else "  (partial week)"
        print(f"  {x['week']}  {render.money(x['spend']):>11}  {bar}{flag}")


def cmd_why(a):
    h = _home(a)
    con = store.connect(h)
    r = analyze.explain(con, week=a.week, category=None if a.category == "all" else a.category, metric=a.metric,
                        tag_keys=a.tags.split(",") if a.tags else None, top=a.top, currency=a.currency)
    props = []
    if not a.no_propose:
        props = actions.propose_tag_fixes(con, r) + [x for x in [actions.propose_ticket(con, r)] if x]
        for pr in props:  # evidence queries (t1, t2, ...) become addressable with `spendwhy sql t2`
            r["queries"] += [q for q in pr["payload"].get("evidence_queries", [])
                             if q["id"] not in {x["id"] for x in r["queries"]}]
    _save_run(h, r)
    if a.json:
        print(json.dumps({**r, "proposed_actions": [{k: p[k] for k in ("id", "kind", "title", "status")} for p in props]},
                         indent=1, default=str))
    else:
        print(render.text(r, top=a.top, actions=props))
    if a.narrate:
        from .narrate import narrate
        n = narrate(r)
        print()
        if "skipped" in n:
            print(f"narration skipped: {n['skipped']}")
        else:
            print("LLM narration (numbers checked against the result):")
            print(n["text"])
            if n["unverified_numbers"]:
                print(f"  WARNING: figures not found in the result: {', '.join(n['unverified_numbers'])}")


def cmd_sql(a):
    r = _last_run(_home(a))
    q = next((q for q in r["queries"] if q["id"] == a.qid), None)
    if not q:
        raise SystemExit(f"No query {a.qid} in the last run.")
    print(f"-- [{q['id']}] {q['title']}")
    print(q["sql"] + ";")


def cmd_rerun(a):
    h = _home(a)
    r = _last_run(h)
    q = next((q for q in r["queries"] if q["id"] == a.qid), None)
    if not q:
        raise SystemExit(f"No query {a.qid} in the last run.")
    con = store.connect(h, read_only=True)
    cur = con.execute(q["sql"])
    cols = [d[0] for d in cur.description]
    rows = [[analyze._jsonable(v) for v in row] for row in cur.fetchall()]
    print(f"-- [{q['id']}] {q['title']}")
    print(" | ".join(cols))
    for row in rows[:a.limit]:
        print(" | ".join(f"{v:,.2f}" if isinstance(v, float) else ("null" if v is None else str(v)) for v in row))
    if len(rows) > a.limit:
        print(f"... {len(rows) - a.limit} more rows")
    same = analyze.same_result(rows[:50], q["result"])
    print(f"-- same result as the saved run: {'yes' if same else 'NO (data or overrides changed since)'}")


def cmd_actions(a):
    con = store.connect(_home(a), read_only=True)
    for x in actions.list_actions(con):
        who = f" by {x['approved_by']}" if x["approved_by"] else ""
        print(f"{x['id']:<4} {x['status']:<9}{who:<14} {x['title']}")


def cmd_show(a):
    con = store.connect(_home(a), read_only=True)
    x = actions.get(con, a.id)
    p = x["payload"]
    print(f"{x['id']}  {x['kind']}  {x['status']}  payload sha256 {x['payload_sha256'][:16]}")
    print(x["title"])
    if x["kind"] == "tag_fix":
        for f in p["fixes"][:a.limit]:
            print(f"  ...{f['resource_id'][-44:]}  {f['key']}={f['value']}  {render.money(f['spend'])}")
            print(f"      because {f['evidence']}")
        if len(p["fixes"]) > a.limit:
            print(f"  ... {len(p['fixes']) - a.limit} more")
        if a.finout:
            print(json.dumps(p.get("finout_virtual_tag_drafts", []), indent=1))
        for k, u in p["unresolved"].items():
            print(f"  '{k}' not inferred (no evidence, left for a person): {u['line_items']} lines, "
                  f"{render.money(u['spend'])}")
    else:
        print(p["body_md"][:3000])


def cmd_approve(a):
    h = _home(a)
    con = store.connect(h)
    x = actions.get(con, a.id)
    if not a.yes:
        if not sys.stdin.isatty():
            raise SystemExit("Approval needs a person: run in a terminal, or pass --yes if you are that person.")
        print(f"{x['id']}: {x['title']}")
        if input(f"Type {x['id']} to approve: ").strip() != x["id"]:
            raise SystemExit("Not approved.")
    x = actions.approve(con, a.id, a.by)
    print(f"{x['id']} approved by {x['approved_by']} (bound to payload sha256 {x['approved_sha256'][:16]})")


def _print_receipt(h, rec):
    print(f"{rec['action_id']} {rec['event']}. receipt {rec['id']} (sha256 {rec['sha256'][:16]})")
    if "measure" in rec:
        for key in rec["measure"]["before"]:
            b, af = rec["measure"]["before"][key], rec["measure"]["after"][key]
            print(f"  tag '{key}' coverage {(b['covered_share'] or 0):.1%} -> {(af['covered_share'] or 0):.1%}, "
                  f"untagged spend {render.money(b['untagged_spend'])} -> {render.money(af['untagged_spend'])}")
    ch = rec.get("changes", [])
    if rec["kind"] == "tag_fix" and rec["event"] == "applied":
        print(f"  wrote {len(ch)} tag overrides in the allocation layer (cloud untouched), "
              f"{len(rec.get('skipped', []))} skipped")
    else:
        for c in ch[:3]:
            print(f"  {c if len(c) < 110 else '...' + c[-107:]}")
    if "restored_exactly" in rec:
        print(f"  restored exactly: {'yes' if rec['restored_exactly'] else 'NO'}")
    print(f"  {h / 'receipts' / (rec['id'] + '.md')}")
    if rec.get("undo"):
        print(f"  undo: {rec['undo']}")


def cmd_apply(a):
    h = _home(a)
    con = store.connect(h)
    try:
        rec = actions.apply(con, h, a.id)
    except actions.NotApproved as e:
        raise SystemExit(f"refused: {e}")
    _print_receipt(h, rec)


def cmd_undo(a):
    h = _home(a)
    con = store.connect(h)
    _print_receipt(h, actions.undo(con, h, a.id, a.by))


def build_parser():
    p = argparse.ArgumentParser(prog="spendwhy", description="Why did cloud spend change? FOCUS billing in, "
                                "ranked drivers out, with the SQL behind every number.")
    p.add_argument("--home", help="workspace folder (default ./.spendwhy or $SPENDWHY_HOME)")
    p.add_argument("--version", action="version", version=f"spendwhy {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("load", help="load a FOCUS CSV/CSV.GZ/Parquet file, or a FinOps Foundation sample")
    s.add_argument("file", nargs="?")
    s.add_argument("--sample", choices=["10k", "100k"], help="10k is bundled; 100k is downloaded once and hash-checked")
    s.set_defaults(fn=cmd_load)

    for name, fn, hlp in [("weeks", cmd_weeks, "weekly spend, partial weeks marked"),
                          ("why", cmd_why, "explain the change between a week and the week before")]:
        s = sub.add_parser(name, help=hlp)
        s.add_argument("--category", default="Compute", help="FOCUS ServiceCategory, or 'all' (default Compute)")
        s.add_argument("--metric", choices=["auto", "effective", "billed"], default="auto")
        s.add_argument("--currency", help="FOCUS BillingCurrency to use when the file has more than one, e.g. EUR")
        if name == "weeks":
            s.add_argument("--last", type=int, default=8)
        else:
            s.add_argument("--week", help="any date in the week to explain (default: last complete week)")
            s.add_argument("--tags", help="tag keys to break down by, comma separated (default: the 2 that cover most spend)")
            s.add_argument("--top", type=int, default=3)
            s.add_argument("--json", action="store_true")
            s.add_argument("--no-propose", action="store_true", help="do not propose actions")
            s.add_argument("--narrate", action="store_true", help="add an LLM paragraph if an API key is set")
        s.set_defaults(fn=fn)

    s = sub.add_parser("sql", help="print the exact SQL behind a number from the last `why`")
    s.add_argument("qid")
    s.set_defaults(fn=cmd_sql)
    s = sub.add_parser("rerun", help="re-run that SQL and compare with the saved result")
    s.add_argument("qid")
    s.add_argument("--limit", type=int, default=8)
    s.set_defaults(fn=cmd_rerun)
    s = sub.add_parser("actions", help="list proposed/approved/applied/undone actions")
    s.set_defaults(fn=cmd_actions)
    s = sub.add_parser("show", help="show what an action would change and why")
    s.add_argument("id")
    s.add_argument("--limit", type=int, default=5)
    s.add_argument("--finout", action="store_true", help="also print the fix as a staged Finout Virtual Tags V2 body")
    s.set_defaults(fn=cmd_show)
    s = sub.add_parser("approve", help="approve an action (people only; not exposed over MCP)")
    s.add_argument("id")
    s.add_argument("--by", required=True)
    s.add_argument("--yes", action="store_true", help="skip the type-the-id prompt")
    s.set_defaults(fn=cmd_approve)
    s = sub.add_parser("apply", help="apply an approved action and write a receipt")
    s.add_argument("id")
    s.set_defaults(fn=cmd_apply)
    s = sub.add_parser("undo", help="reverse an applied action from its receipt")
    s.add_argument("id")
    s.add_argument("--by", required=True)
    s.set_defaults(fn=cmd_undo)
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.cmd == "load" and a.sample == "10k" and a.file:
        raise SystemExit("Pass a file or --sample, not both.")
    try:
        a.fn(a)
    except (FileNotFoundError, ValueError, KeyError) as e:
        raise SystemExit(f"spendwhy: {e}") from e
