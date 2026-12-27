"""Deterministic answer to "why did <category> spend change last week?".

Every number in the answer is produced by one SQL statement against the `costs` view, and the
statement is kept, word for word, next to the number (see `Ledger`). Each breakdown is complete
(every row is in exactly one bucket), so its parts add back to the total change; that is checked,
not assumed, and the check is part of the answer.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

import duckdb

METRICS = {"effective": "effective_cost", "billed": "billed_cost"}
TOL = 1e-6


def lit(s: str) -> str:
    """SQL string literal."""
    return "'" + str(s).replace("'", "''") + "'"


def tag_expr(key: str) -> str:
    return f"json_extract_string(tags, {lit('$.' + chr(34) + key + chr(34))})"


@dataclass
class Ledger:
    """Runs SQL and remembers exactly what ran, so any number can be traced and re-run."""
    con: duckdb.DuckDBPyConnection
    queries: list[dict] = field(default_factory=list)
    prefix: str = "q"

    def run(self, title: str, sql: str) -> tuple[str, list[str], list[tuple]]:
        sql = "\n".join(line.rstrip() for line in sql.strip().splitlines())
        cur = self.con.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        qid = f"{self.prefix}{len(self.queries) + 1}"
        self.queries.append({"id": qid, "title": title, "sql": sql, "columns": cols,
                             "result": [[_jsonable(v) for v in r] for r in rows[:50]], "row_count": len(rows)})
        return qid, cols, rows


def same_result(a: list, b: list, rel: float = 1e-9) -> bool:
    """Row-for-row equality, allowing last-digit float noise from parallel aggregation."""
    if len(a) != len(b):
        return False
    for ra, rb in zip(a, b):
        if len(ra) != len(rb):
            return False
        for x, y in zip(ra, rb):
            if isinstance(x, float) and isinstance(y, (int, float)):
                if abs(x - y) > rel * max(1.0, abs(x), abs(y)):
                    return False
            elif x != y:
                return False
    return True


def _jsonable(v):
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    return v


# --------------------------------------------------------------------------- checks

def scope_pred(category: str | None, currency: str | None = None) -> str:
    """The rows in scope: one FOCUS ServiceCategory (or all) and, when asked, one BillingCurrency."""
    parts = ([f"service_category = {lit(category)}"] if category else []) + \
            ([f"currency = {lit(currency)}"] if currency else [])
    return " AND ".join(parts)


def currencies(con, category: str | None) -> list[tuple[str | None, int]]:
    where = f"WHERE {scope_pred(category)}" if category else ""
    return con.execute(f"SELECT currency, count(*) FROM costs {where} GROUP BY 1 ORDER BY 2 DESC").fetchall()


def weekly(led: Ledger, category: str | None, metric_col: str, currency: str | None = None) -> dict:
    pred = scope_pred(category, currency)
    where = f"WHERE {pred}" if pred else ""
    qid, _, rows = led.run(f"Weekly {category or 'total'} spend ({metric_col}) and data coverage", f"""
SELECT week,
       sum({metric_col}) AS spend,
       min(charge_start) AS first_charge,
       max(charge_start) AS last_charge,
       count(*) AS line_items
FROM costs
{where}
GROUP BY week
ORDER BY week""")
    qid2, _, b = led.run("Date range of the whole file (decides which weeks are complete)", """
SELECT min(charge_start) AS data_starts, max(charge_start) AS data_ends FROM costs""")
    start, end = b[0]
    first_full = start.date() if start.time() == dt.time(0) else start.date() + dt.timedelta(days=1)
    weeks = []
    for w, spend, lo, hi, n in rows:
        # complete = the file starts on or before its Monday and has data on or after its Sunday
        complete = w >= first_full and end.date() >= w + dt.timedelta(days=6)
        weeks.append({"week": w.isoformat(), "spend": spend or 0.0, "line_items": n, "complete": complete})
    return {"q": qid, "q_range": qid2, "weeks": weeks, "data_starts": start.isoformat(),
            "data_ends": end.isoformat()}


def pick_metric(led: Ledger, metric: str) -> dict:
    """FinOps practice is EffectiveCost (amortized, after discounts). But if EffectiveCost is visibly
    rounded and BilledCost is not, ranking cents-level drivers on it would be wrong, so say so."""
    qid, _, r = led.run("Precision check: share of usage rows whose cost is a whole number", """
SELECT round(100.0 * avg(CASE WHEN effective_cost = round(effective_cost) THEN 1 ELSE 0 END), 1) AS effective_whole_pct,
       round(100.0 * avg(CASE WHEN billed_cost = round(billed_cost) THEN 1 ELSE 0 END), 1) AS billed_whole_pct,
       count(*) AS usage_rows
FROM costs
WHERE charge_category = 'Usage' AND billed_cost <> 0""")
    eff_pct, billed_pct, n = r[0]
    eff_pct, billed_pct = eff_pct or 0.0, billed_pct or 0.0
    note = None
    if metric == "auto":
        if eff_pct > 50 and billed_pct < 10:
            chosen = "billed"
            note = (f"EffectiveCost is a whole number on {eff_pct:g}% of usage rows (BilledCost: {billed_pct:g}%), "
                    "so it looks rounded in this file. Using BilledCost.")
        else:
            chosen = "effective"
    else:
        chosen = metric
        if chosen == "effective" and eff_pct > 50 and billed_pct < 10:
            note = f"Warning: EffectiveCost looks rounded ({eff_pct:g}% whole numbers). Try --metric billed."
    return {"q": qid, "metric": chosen, "column": METRICS[chosen], "effective_whole_pct": eff_pct,
            "billed_whole_pct": billed_pct, "note": note}


# --------------------------------------------------------------------------- the answer

def _scope_cte(category: str | None, cur: str, prev: str, col: str, extra: str = "",
               currency: str | None = None) -> str:
    pred = scope_pred(category, currency)
    cat = f"{pred} AND " if pred else ""
    return f"""WITH s AS (
  SELECT *,
         CASE WHEN week = DATE {lit(cur)} THEN {col} ELSE 0 END AS cur,
         CASE WHEN week = DATE {lit(prev)} THEN {col} ELSE 0 END AS prev
  FROM costs
  WHERE {cat}week IN (DATE {lit(prev)}, DATE {lit(cur)}){extra}
)"""


def _breakdown(led: Ledger, title: str, cte: str, expr: str, label_expr: str | None = None) -> dict:
    label = f",\n       arg_max({label_expr}, abs(cur) + abs(prev)) FILTER (WHERE charge_category = 'Usage') AS label" \
        if label_expr else ""
    qid, cols, rows = led.run(title, f"""{cte}
SELECT coalesce(CAST({expr} AS VARCHAR), '(not set)') AS item,
       sum(prev) AS prev,
       sum(cur) AS cur,
       sum(cur) - sum(prev) AS change,
       sum(cur - prev) FILTER (WHERE charge_category = 'Usage') AS usage_change,
       sum(cur - prev) FILTER (WHERE charge_category = 'Credit') AS credit_change{label}
FROM s
GROUP BY 1
ORDER BY abs(sum(cur) - sum(prev)) DESC, item""")
    items = []
    for r in rows:
        it = {"item": r[0], "prev": r[1] or 0.0, "cur": r[2] or 0.0, "change": r[3] or 0.0,
              "usage_change": r[4] or 0.0, "credit_change": r[5] or 0.0}
        it["other_change"] = it["change"] - it["usage_change"] - it["credit_change"]
        if label_expr:
            it["label"] = r[6]
        items.append(it)
    return {"q": qid, "title": title, "items": items, "sum_change": sum(i["change"] for i in items)}


def explain(con: duckdb.DuckDBPyConnection, week: str | None = None, category: str | None = "Compute",
            metric: str = "auto", tag_keys: list[str] | None = None, top: int = 3,
            currency: str | None = None) -> dict:
    # never add two currencies together: with more than one in scope, the caller picks one
    named = [c for c, _ in currencies(con, category) if c is not None]
    if currency is None and len(named) > 1:
        raise ValueError(f"{len(named)} billing currencies in scope ({', '.join(named)}). "
                         "Pick one with --currency; spendwhy does not add different currencies together.")
    if currency is not None and currency not in named:
        raise ValueError(f"No {category or ''} rows billed in {currency}. Currencies here: {', '.join(named) or 'none'}.")
    cur_code = currency or (named[0] if named else None)
    led = Ledger(con)
    m = pick_metric(led, metric)
    col = m["column"]
    wk = weekly(led, category, col, currency)
    complete = [w for w in wk["weeks"] if w["complete"]]
    if week is None:
        if len(complete) < 2:
            raise ValueError("Need at least two complete weeks of data.")
        cur_w = complete[-1]["week"]
        how = "last complete week in the data"
    else:
        d = dt.date.fromisoformat(week)
        cur_w = (d - dt.timedelta(days=d.weekday())).isoformat()
        how = "week you asked for"
    prev_w = (dt.date.fromisoformat(cur_w) - dt.timedelta(days=7)).isoformat()
    partial = [w["week"] for w in wk["weeks"] if not w["complete"] and w["week"] > cur_w]

    cte = _scope_cte(category, cur_w, prev_w, col, currency=currency)
    qt, _, r = led.run("Total change", f"""{cte}
SELECT sum(prev) AS prev, sum(cur) AS cur, sum(cur) - sum(prev) AS change FROM s""")
    prev_total, cur_total, change = (x or 0.0 for x in r[0])

    if not tag_keys:
        qk, _, kr = led.run("Tag keys that cover the most spend in scope (picked automatically)", f"""{cte}
SELECT k AS tag_key, sum(abs(cur) + abs(prev)) AS spend_covered
FROM s, unnest(json_keys(tags)) AS t(k)
WHERE tags IS NOT NULL
GROUP BY k
ORDER BY round(spend_covered, 4) DESC, k
LIMIT 2""")
        tag_keys = [x[0] for x in kr]

    dims = [("charge_category", "By FOCUS ChargeCategory (usage, credits, purchases, adjustments, tax)", "charge_category", None),
            ("service", "By service", "service", None),
            ("sub_account", "By account (FOCUS SubAccount)", "sub_account", None),
            ("region", "By region", "region", None)]
    dims += [(f"tag:{k}", f"By tag '{k}'", tag_expr(k), None) for k in tag_keys]
    dims += [("sku", "By SKU", "sku", "charge_description")]
    breakdowns = {}
    for key, title, expr, label in dims:
        breakdowns[key] = _breakdown(led, title, cte, expr, label)

    # drill on USAGE rows only (credits are booked on accounts/SKUs too and would muddy "what grew"):
    # biggest account -> biggest value of the first tag key -> top SKUs, each level inside the last
    drill, filt = [], "\n    AND charge_category = 'Usage'"
    path = [("sub_account", "sub_account", None)]
    path += [(f"tag:{tag_keys[0]}", tag_expr(tag_keys[0]), None)] if tag_keys else []
    path += [("sku", "sku", "charge_description")]
    parent_change = None
    for key, expr, label in path:
        where = " / ".join(d["item"] for d in drill) or f"all {category or ''} usage".replace("  ", " ")
        b = _breakdown(led, f"Drill (usage only): {key} inside {where}",
                       _scope_cte(category, cur_w, prev_w, col, filt, currency), expr, label)
        if not b["items"]:
            break
        if parent_change is None:
            parent_change = b["sum_change"]
        topi = b["items"][0]
        step = {"dim": key, "item": topi["item"], "label": topi.get("label"), "prev": topi["prev"],
                "cur": topi["cur"], "change": topi["change"], "q": b["q"], "parent_change": b["sum_change"],
                "share_of_parent": (topi["change"] / b["sum_change"]) if b["sum_change"] else None}
        if key == "sku":
            step["top"] = b["items"][:top]
        drill.append(step)
        cond = (f"{expr} IS NULL" if topi["item"] == "(not set)" else f"CAST({expr} AS VARCHAR) = {lit(topi['item'])}")
        filt += f"\n    AND {cond}"

    # usage vs price: per SKU, split the usage change into volume, rate, new and stopped SKUs
    qv, _, vr = led.run("Usage change split into volume vs rate (per SKU, usage rows only)", f"""{cte},
per_sku AS (
  SELECT sku,
         sum(CASE WHEN week = DATE {lit(prev_w)} THEN pricing_quantity ELSE 0 END) AS q0,
         sum(CASE WHEN week = DATE {lit(cur_w)} THEN pricing_quantity ELSE 0 END) AS q1,
         sum(prev) AS c0,
         sum(cur) AS c1
  FROM s
  WHERE charge_category = 'Usage'
  GROUP BY sku
)
SELECT
  sum(CASE WHEN q0 > 0 AND q1 > 0 THEN (q1 - q0) * c0 / q0 ELSE 0 END) AS volume,
  sum(CASE WHEN q0 > 0 AND q1 > 0 THEN c1 - q1 * c0 / q0 ELSE 0 END) AS rate,
  sum(CASE WHEN coalesce(q0, 0) = 0 AND c0 = 0 THEN c1 ELSE 0 END) AS new_skus,
  sum(CASE WHEN coalesce(q1, 0) = 0 AND c1 = 0 AND c0 <> 0 THEN -c0 ELSE 0 END) AS stopped_skus,
  sum(CASE WHEN NOT ((q0 > 0 AND q1 > 0) OR (coalesce(q0, 0) = 0 AND c0 = 0)
                     OR (coalesce(q1, 0) = 0 AND c1 = 0 AND c0 <> 0)) THEN c1 - c0 ELSE 0 END) AS no_quantity,
  sum(c1 - c0) AS usage_change
FROM per_sku""")
    vol = dict(zip(["volume", "rate", "new_skus", "stopped_skus", "no_quantity", "usage_change"],
                   [x or 0.0 for x in vr[0]]))
    vol["q"] = qv

    # quantities and unit costs for the top SKUs at the bottom of the drill: "same price, more hours?"
    leaf = []
    if drill and drill[-1]["dim"] == "sku":
        parent_filt = filt[:filt.rindex("\n    AND ")]
        skus = ", ".join(lit(i["item"]) for i in drill[-1]["top"])
        ql, _, lr = led.run("Top SKUs at the bottom of the drill: quantity and unit cost both weeks", f"""
{_scope_cte(category, cur_w, prev_w, col, parent_filt, currency)}
SELECT sku,
       any_value(pricing_unit) AS unit,
       sum(CASE WHEN week = DATE {lit(prev_w)} THEN pricing_quantity ELSE 0 END) AS qty_prev,
       sum(CASE WHEN week = DATE {lit(cur_w)} THEN pricing_quantity ELSE 0 END) AS qty_cur,
       sum(prev) / nullif(sum(CASE WHEN week = DATE {lit(prev_w)} THEN pricing_quantity ELSE 0 END), 0) AS unit_cost_prev,
       sum(cur) / nullif(sum(CASE WHEN week = DATE {lit(cur_w)} THEN pricing_quantity ELSE 0 END), 0) AS unit_cost_cur
FROM s
WHERE sku IN ({skus})
GROUP BY sku
ORDER BY sku""")
        by = {r[0]: r for r in lr}
        for i in drill[-1]["top"]:
            r = by.get(i["item"])
            if r:
                leaf.append({"sku": r[0], "label": i.get("label"), "change": i["change"], "unit": r[1],
                             "qty_prev": r[2] or 0.0, "qty_cur": r[3] or 0.0, "unit_cost_prev": r[4],
                             "unit_cost_cur": r[5], "q": ql, "q_change": drill[-1]["q"]})

    checks = []
    for key, b in breakdowns.items():
        ok = abs(b["sum_change"] - change) < TOL * max(1.0, abs(change))
        checks.append({"what": f"{key} parts add up to the total change", "ok": ok, "q": b["q"]})
    vok = abs(sum(vol[k] for k in ("volume", "rate", "new_skus", "stopped_skus", "no_quantity"))
              - vol["usage_change"]) < TOL * max(1.0, abs(change))
    usage_b = next((i for i in breakdowns["charge_category"]["items"] if i["item"] == "Usage"), None)
    vok = vok and abs((usage_b["change"] if usage_b else 0.0) - vol["usage_change"]) < TOL * max(1.0, abs(change))
    checks.append({"what": "volume + rate + new + stopped + no-quantity = usage change", "ok": vok, "q": qv})

    return {
        "tool": "spendwhy", "category": category, "currency": cur_code, "currency_filter": currency, "metric": m, "week": cur_w, "prev_week": prev_w,
        "week_choice": how, "partial_weeks_skipped": partial, "weekly": wk,
        "total": {"prev": prev_total, "cur": cur_total, "change": change,
                  "pct": (change / prev_total * 100) if prev_total else None, "q": qt},
        "tag_keys": tag_keys, "breakdowns": breakdowns, "drill": drill, "volume_rate": vol, "leaf": leaf,
        "checks": checks, "queries": led.queries,
    }
