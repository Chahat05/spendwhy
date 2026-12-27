"""Terminal text for an `explain` result. Every number carries the id of the query that produced it."""
from __future__ import annotations

import re


ALIAS = {"Amazon Elastic Compute Cloud": "EC2", "Virtual Machines": "Azure VMs",
         "Virtual Machine Scale Sets": "Azure VM Scale Sets"}


SYMBOL = {None: "$", "USD": "$"}
_cur = {"code": None}


def money(x: float | None, sign: bool = False) -> str:
    x = x or 0.0
    if abs(x) < 0.005:
        x = 0.0
    code = _cur["code"]
    s = f"{SYMBOL[code]}{abs(x):,.2f}" if code in SYMBOL else f"{code} {abs(x):,.2f}"
    if sign:
        return ("+" if x >= 0 else "-") + s
    return ("-" if x < 0 else "") + s


def short_sku(label: str | None, sku: str) -> str:
    if not label:
        return sku
    s = re.sub(r"^\$[\d.,]+ per ", "", label)
    s = s.replace(" Instance Hour", "").replace("On Demand ", "on-demand ")
    return s[:38]


def verdict(v: dict) -> str:
    u = v["usage_change"]
    if abs(u) < 0.005:
        return "no usage change"
    vol = v["volume"] + v["new_skus"] + v["stopped_skus"]
    if abs(v["rate"]) <= 0.2 * abs(u) and abs(vol) >= 0.8 * abs(u):
        return "usage-driven: more units at the same unit prices" if u > 0 else "usage-driven: fewer units"
    if abs(v["rate"]) >= 0.5 * abs(u):
        return "rate-driven: unit prices changed"
    return "mixed: both volume and unit prices moved"


def text(r: dict, rows: int | None = None, top: int = 3, actions: list[dict] | None = None) -> str:
    t, m = r["total"], r["metric"]
    cat = r["category"] or "total cloud"
    _cur["code"] = r.get("currency")
    L = []
    L.append(f"spendwhy: why did {cat} spend change? week of {r['week']} vs {r['prev_week']}")
    if r.get("currency_filter"):
        L.append(f"  currency = {r['currency_filter']} only (other billing currencies are not added in)")
    name = "BilledCost" if m["metric"] == "billed" else "EffectiveCost"
    if m["note"] and m["metric"] == "billed" and "rounded" in m["note"]:
        L.append(f"  metric = BilledCost, because EffectiveCost is a whole number on {m['effective_whole_pct']:g}% of usage "
                 f"rows here [{m['q']}]")
    elif m["note"]:
        L.append(f"  metric = {name}. {m['note']} [{m['q']}]")
    else:
        L.append(f"  metric = {name} [{m['q']}]")
    skipped = f"; skipped partial week {', '.join(r['partial_weeks_skipped'])}" if r["partial_weeks_skipped"] else ""
    import datetime as _dt
    end = (_dt.date.fromisoformat(r["week"]) + _dt.timedelta(days=6)).isoformat()
    L.append(f"  week = {r['week']} to {end}, the {r['week_choice']}{skipped} [{r['weekly']['q']}, {r['weekly']['q_range']}]")
    L.append("")
    pct = f" ({t['pct']:+.0f}%)" if t["pct"] is not None else ""
    L.append(f"  {money(t['prev'])} -> {money(t['cur'])}   {money(t['change'], True)}{pct}   [{t['q']}]")
    cc = {i["item"]: i["change"] for i in r["breakdowns"]["charge_category"]["items"]}
    usage, credit = cc.get("Usage", 0.0), cc.get("Credit", 0.0)
    # the rest, by its FOCUS ChargeCategory, so a one-off commitment purchase is named, not hidden in "other"
    parts = [f"usage {money(usage, True)}", f"credits {money(credit, True)}"]
    named = {"Purchase": "purchases", "Adjustment": "adjustments", "Tax": "tax"}
    rest = t["change"] - usage - credit
    for k, word in named.items():
        if abs(cc.get(k, 0.0)) >= 0.005:
            parts.append(f"{word} {money(cc[k], True)}")
            rest -= cc[k]
    if abs(rest) >= 0.005:
        parts.append(f"other {money(rest, True)}")
    L.append("  = " + ", ".join(parts) + f"   [{r['breakdowns']['charge_category']['q']}]")
    purchase = cc.get("Purchase", 0.0)
    if abs(purchase) > 0.2 * abs(t["change"] or 1) and abs(purchase) >= 0.005:
        L.append(f"  careful: {money(purchase, True)} of the change is commitment purchases (one-off, not usage); "
                 f"try --metric effective to spread them [{r['breakdowns']['charge_category']['q']}]")

    if r["drill"]:
        L.append("")
        growth = r["drill"][0]["parent_change"]
        word = "growth" if growth >= 0 else "drop"
        L.append(f"Where the usage {word} is ({money(growth, True)} of usage; each level inside the one above)")
        indent = "  "
        for s in r["drill"]:
            if s["dim"] == "sku":
                continue
            name = f"{s['dim'].replace('tag:', 'tag ').replace('sub_account', 'account')} = {s['item']}"
            share = f"{s['change'] / growth:.0%} of usage {word}" if growth else ""
            rest = s["parent_change"] - s["change"]
            if indent != "  " and abs(rest) > 0.01 * abs(growth or 1):
                share += f" (rest of the level above {money(rest, True)})"
            L.append(f"{indent}{name:<{46 - len(indent)}} {money(s['change'], True):>10}  {share}  [{s['q']}]")
            indent += "  "
        for leaf in r["leaf"]:
            p0, p1 = leaf["unit_cost_prev"], leaf["unit_cost_cur"]
            price = ""
            sym = SYMBOL.get(_cur["code"], (_cur["code"] or "") + " ")
            if p0 and p1:
                price = (f"@ {sym}{p1:.4g} both weeks" if abs(p1 - p0) < 1e-6 * max(1, abs(p0))
                         else f"@ {sym}{p0:.4g} -> {sym}{p1:.4g}")
            elif p1:
                price = f"@ {sym}{p1:.4g}, new this week"
            elif p0:
                price = f"@ {sym}{p0:.4g}, none this week"
            L.append(f"{indent}{short_sku(leaf['label'], leaf['sku']):<{46 - len(indent)}} {money(leaf['change'], True):>10}  "
                     f"{leaf['qty_prev']:,.0f} -> {leaf['qty_cur']:,.0f} {leaf['unit'].lower()} {price}")
        if r["leaf"]:
            L.append(f"{indent}top SKUs [{r['leaf'][0]['q_change']}], hours and unit prices [{r['leaf'][0]['q']}]")

    v = r["volume_rate"]
    L.append("")
    L.append(f"Volume or price?  {verdict(v)}   [{v['q']}]")
    L.append(f"  volume {money(v['volume'], True)}, rate {money(v['rate'], True)}, new SKUs {money(v['new_skus'], True)}, "
             f"stopped SKUs {money(v['stopped_skus'], True)}")

    L.append("")
    L.append("Ranked drivers by dimension (net change; every row of the bill is in exactly one bucket)")
    names = {"service": "service", "sub_account": "account", "region": "region", "sku": "SKU"}
    for key, b in r["breakdowns"].items():
        if key == "charge_category":
            continue
        items = b["items"]
        parts = []
        for i in items[:2]:
            label = short_sku(i.get("label"), i["item"]) if key == "sku" else ALIAS.get(i["item"], i["item"])
            parts.append(f"{label[:28]} {money(i['change'], True)}")
        rest = items[2:]
        if rest:
            parts.append(f"{len(rest)} more {money(sum(i['change'] for i in rest), True)}")
        name = names.get(key, key.replace("tag:", "tag "))
        L.append(f"  {name:<17} " + ", ".join(parts) + f"  [{b['q']}]")

    # credits that moved between SKUs make a SKU look like it jumped when usage barely did
    moved = [i for i in r["breakdowns"]["sku"]["items"][:top]
             if abs(i["credit_change"]) > abs(i["usage_change"]) and abs(i["credit_change"]) > 0.05 * abs(t["change"] or 1)]
    if moved:
        i = moved[0]
        more = f" ({len(moved) - 1} more SKUs like this)" if len(moved) > 1 else ""
        L.append(f"  careful: SKU {short_sku(i.get('label'), i['item'])} is {money(i['change'], True)} net but only "
                 f"{money(i['usage_change'], True)} usage;")
        L.append(f"  {money(i['credit_change'], True)} is a credit booked on it last week and not this week{more} "
                 f"[{r['breakdowns']['sku']['q']}]")

    ok = sum(c["ok"] for c in r["checks"])
    L.append("")
    L.append(f"Checks: {ok}/{len(r['checks'])} breakdowns add back to the total exactly"
             + ("" if ok == len(r["checks"]) else "  <-- MISMATCH, see --json"))
    if actions:
        L.append("")
        L.append("Proposed, not applied (a person approves with `spendwhy approve ID --by NAME`):")
        for a in actions:
            L.append(f"  {a['id']}  {a['title']}")
    L.append("")
    L.append(f"{len(r['queries'])} queries. See any one: spendwhy sql q14   re-run it: spendwhy rerun q14")
    return "\n".join(L)
