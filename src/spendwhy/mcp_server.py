"""spendwhy MCP server (stdio).

Read tools explain spend changes with the SQL behind every number and let an agent re-run any
SELECT to check it. The agent may propose actions and apply ones a person already approved. There
is deliberately no approve tool and no undo tool: approval and undo are CLI only, so an agent can
never sign off on its own change.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, actions, analyze, store
from .guard import check_sql

INSTRUCTIONS = """\
spendwhy answers "why did cloud spend change?" from FOCUS billing data loaded in DuckDB.
Flow: weekly_spend -> why_spend_changed (each number has a query id; the SQL is in `queries`)
-> run_sql to verify anything -> propose_actions -> tell the person the action id and ask them to
run `spendwhy approve <id> --by <name>` -> apply_action once they have. Never claim an action was
applied unless apply_action returned a receipt. Quote numbers with their query id.
If the data bills in more than one currency, why_spend_changed refuses until you pass `currency`;
ask the person which one, never add currencies together.
"""

_RO = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
_PROPOSE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
_APPLY = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)
TABLES = {"costs", "focus_raw", "tag_overrides", "actions", "main.costs", "main.focus_raw", "main.tag_overrides",
          "main.actions"}


def _compact(r: dict, top: int) -> dict:
    out = {k: r[k] for k in ("category", "currency", "week", "prev_week", "week_choice", "partial_weeks_skipped", "total",
                             "tag_keys", "drill", "leaf", "volume_rate", "checks")}
    out["metric"] = {k: r["metric"][k] for k in ("metric", "column", "note", "q")}
    out["breakdowns"] = {}
    for k, b in r["breakdowns"].items():
        rest = b["items"][top:]
        out["breakdowns"][k] = {"q": b["q"], "top": b["items"][:top],
                                "rest": {"items": len(rest), "change": sum(i["change"] for i in rest)}}
    out["queries"] = [{"id": q["id"], "title": q["title"], "sql": q["sql"]} for q in r["queries"]]
    return out


def build_server(home: Path) -> MCPServer:
    mcp = MCPServer(name="spendwhy", title="spendwhy (why did cloud spend change?)", instructions=INSTRUCTIONS,
                    version=__version__)

    def ro():
        return store.connect(home, read_only=True)

    def rw():
        return store.connect(home)

    @mcp.tool(annotations=_RO)
    def weekly_spend(
        category: Annotated[str, Field(description="FOCUS ServiceCategory such as Compute, or 'all'.")] = "Compute",
        metric: Annotated[str, Field(description="auto, effective or billed.")] = "auto",
        currency: Annotated[str | None, Field(description="FOCUS BillingCurrency, needed only when the data has more than one.")] = None,
    ) -> dict[str, Any]:
        """Spend per week with complete/partial flags, plus the SQL that produced it."""
        con = ro()
        try:
            led = analyze.Ledger(con)
            m = analyze.pick_metric(led, metric)
            w = analyze.weekly(led, None if category == "all" else category, m["column"], currency)
            return {"metric": m, **w, "queries": led.queries}
        finally:
            con.close()

    @mcp.tool(annotations=_RO)
    def why_spend_changed(
        week: Annotated[str | None, Field(description="Any date in the week to explain (YYYY-MM-DD). Default: last complete week.")] = None,
        category: Annotated[str, Field(description="FOCUS ServiceCategory, or 'all'.")] = "Compute",
        metric: Annotated[str, Field(description="auto, effective or billed.")] = "auto",
        tag_keys: Annotated[list[str] | None, Field(description="Tag keys to break down by. Default: the 2 covering most spend.")] = None,
        top: Annotated[int, Field(ge=1, le=20)] = 5,
        currency: Annotated[str | None, Field(description="FOCUS BillingCurrency, needed only when the data has more than one.")] = None,
    ) -> dict[str, Any]:
        """Explain the change between a week and the week before: net = usage + credits + purchases + adjustments + tax,
        a drill into where usage grew (account -> tag -> SKU, with quantities and unit prices),
        volume vs rate, ranked drivers by service/account/region/tags/SKU, and checks that every
        breakdown adds back to the total. Every number carries a query id; SQL is in `queries`."""
        con = ro()
        try:
            r = analyze.explain(con, week=week, category=None if category == "all" else category, metric=metric,
                                tag_keys=tag_keys, top=min(top, 5), currency=currency)
        except ValueError as e:
            raise ToolError(str(e)) from e
        finally:
            con.close()
        return _compact(r, top)

    @mcp.tool(annotations=_RO)
    def run_sql(
        sql: Annotated[str, Field(description="One read-only SELECT over costs, focus_raw, tag_overrides or actions.")],
        limit: Annotated[int, Field(ge=1, le=500)] = 50,
    ) -> dict[str, Any]:
        """Re-run any query id's SQL (or your own SELECT) to check a number. Writes, file readers and
        other tables are refused before the query reaches DuckDB, and the connection is read-only."""
        g = check_sql(sql, TABLES)
        if not g.allowed:
            raise ToolError(f"Refused: {g.reason}")
        con = ro()
        try:
            cur = con.execute(sql)
            cols = [d[0] for d in cur.description]
            rows = cur.fetchmany(limit + 1)
        finally:
            con.close()
        return {"columns": cols, "rows": [[analyze._jsonable(v) for v in r] for r in rows[:limit]],
                "truncated": len(rows) > limit}

    @mcp.tool(annotations=_PROPOSE)
    def propose_actions(
        week: Annotated[str | None, Field(description="Week to base proposals on (default last complete week).")] = None,
        category: Annotated[str, Field(description="FOCUS ServiceCategory, or 'all'.")] = "Compute",
        currency: Annotated[str | None, Field(description="FOCUS BillingCurrency, needed only when the data has more than one.")] = None,
    ) -> dict[str, Any]:
        """Propose fixes (fill missing cost-allocation tags from evidence; open a ticket for the owner of
        the biggest driver). Nothing changes: each comes back 'proposed' and needs a person to approve it
        with `spendwhy approve <id> --by <name>` before apply_action will run it."""
        con = rw()
        try:
            r = analyze.explain(con, week=week, category=None if category == "all" else category, currency=currency)
            props = actions.propose_tag_fixes(con, r) + [x for x in [actions.propose_ticket(con, r)] if x]
        except ValueError as e:
            raise ToolError(str(e)) from e
        finally:
            con.close()
        return {"proposed": [{"id": p["id"], "kind": p["kind"], "title": p["title"], "status": p["status"],
                              "payload_sha256": p["payload_sha256"]} for p in props],
                "next": "Ask the person to review (`spendwhy show <id>`) and approve (`spendwhy approve <id> --by <name>`)."}

    @mcp.tool(annotations=_RO)
    def list_actions() -> dict[str, Any]:
        """All actions and their status: proposed, approved, applied, undone."""
        con = ro()
        try:
            return {"actions": [{k: a[k] for k in ("id", "kind", "title", "status", "approved_by", "receipt_id")}
                                for a in actions.list_actions(con)]}
        finally:
            con.close()

    @mcp.tool(annotations=_APPLY)
    def apply_action(
        action_id: Annotated[str, Field(description="An action id a person has approved, e.g. A1.")],
    ) -> dict[str, Any]:
        """Apply an action a person approved. Refused if it is not approved or its payload changed after
        approval. Returns the receipt (what changed, before/after measurements, how to undo)."""
        con = rw()
        try:
            rec = actions.apply(con, home, action_id)
        except actions.NotApproved as e:
            raise ToolError(f"Refused: {e}") from e
        except KeyError as e:
            raise ToolError(str(e)) from e
        finally:
            con.close()
        return {k: rec[k] for k in rec if k != "cloud_commands"} | {"cloud_commands_count": len(rec.get("cloud_commands", []))}

    return mcp


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="spendwhy-mcp", description="spendwhy MCP server (stdio)")
    p.add_argument("--home", default=os.environ.get("SPENDWHY_HOME"), help="workspace with a loaded FOCUS file")
    a = p.parse_args(argv)
    h = store.home(a.home)
    if not store.db_path(h).exists():
        store.load(h)  # bundled 10k-row FOCUS sample so it works out of the box
    build_server(h).run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
