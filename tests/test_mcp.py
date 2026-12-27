import json

import anyio
import pytest
from mcp import Client

from spendwhy import actions, store
from spendwhy.mcp_server import build_server


def _payload(res):
    return json.loads(res.content[0].text)


async def _call(h, name, args):
    async with Client(build_server(h)) as c:
        return await c.call_tool(name, args)


def test_no_approve_or_undo_tool(synth_home):
    async def go():
        async with Client(build_server(synth_home)) as c:
            return {t.name for t in (await c.list_tools()).tools}
    names = anyio.run(go)
    assert {"why_spend_changed", "run_sql", "propose_actions", "apply_action"} <= names
    assert not any("approve" in n or "undo" in n for n in names)


def test_why_has_sql_for_every_query_id(synth_home):
    r = _payload(anyio.run(_call, synth_home, "why_spend_changed", {"metric": "billed"}))
    ids = {q["id"] for q in r["queries"]}
    assert r["total"]["q"] in ids and r["volume_rate"]["q"] in ids
    assert all(b["q"] in ids for b in r["breakdowns"].values())
    assert r["total"]["change"] == pytest.approx(40)


@pytest.mark.parametrize("sql", ["DELETE FROM costs", "SELECT * FROM read_csv('/etc/passwd')",
                                 "SELECT 1; DROP TABLE actions", "SELECT * FROM information_schema.tables"])
def test_run_sql_refuses_unsafe(synth_home, sql):
    res = anyio.run(_call, synth_home, "run_sql", {"sql": sql})
    assert res.is_error and "Refused" in res.content[0].text


def test_run_sql_reads(synth_home):
    r = _payload(anyio.run(_call, synth_home, "run_sql", {"sql": "SELECT count(*) AS n FROM costs"}))
    assert r["rows"][0][0] > 0


def test_agent_cannot_apply_until_a_person_approves(synth_home):
    p = _payload(anyio.run(_call, synth_home, "propose_actions", {}))
    aid = p["proposed"][0]["id"]
    res = anyio.run(_call, synth_home, "apply_action", {"action_id": aid})
    assert res.is_error and "approve" in res.content[0].text
    con = store.connect(synth_home)
    actions.approve(con, aid, "alex")  # the person, via CLI
    con.close()
    rec = _payload(anyio.run(_call, synth_home, "apply_action", {"action_id": aid}))
    assert rec["event"] == "applied" and rec["approved_by"] == "alex"


def test_stdio_server_starts_and_answers(synth_home):
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def go():
        p = StdioServerParameters(command=sys.executable, args=["-m", "spendwhy.mcp_server", "--home", str(synth_home)])
        async with stdio_client(p) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                res = await s.call_tool("why_spend_changed", {"metric": "billed"})
                return json.loads(res.content[0].text)
    out = anyio.run(go)
    assert out["total"]["change"] == pytest.approx(40)
