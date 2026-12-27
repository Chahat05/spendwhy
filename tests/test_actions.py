import json

import pytest

from spendwhy import actions, analyze, store


def _run(h):
    con = store.connect(h)
    r = analyze.explain(con, metric="billed")
    return con, r


def test_tag_fix_uses_only_evidence(synth_home):
    con, r = _run(synth_home)
    [a] = actions.propose_tag_fixes(con, r)
    by = {(f["resource_id"].split("/")[-1], f["key"]): f for f in a["payload"]["fixes"]}
    # alias: 'App' on the same line -> application=search
    assert by[("i-b0", "application")]["value"] == "search"
    assert "same line has 'App'" in by[("i-b0", "application")]["evidence"]
    # majority: acct-1 is 100% checkout among tagged usage
    assert by[("i-a0", "application")]["value"] == "checkout"
    assert by[("i-a0", "business_unit")]["value"] == "payments"
    assert a["status"] == "proposed"


def test_apply_needs_approval_and_is_bound_to_payload(synth_home):
    con, r = _run(synth_home)
    [a] = actions.propose_tag_fixes(con, r)
    with pytest.raises(actions.NotApproved):
        actions.apply(con, synth_home, a["id"])
    actions.approve(con, a["id"], "alex")
    # someone edits the payload after approval -> refused
    p = a["payload"]
    p["fixes"][0]["value"] = "evil"
    con.execute("UPDATE actions SET payload = ? WHERE id = ?", [json.dumps(p), a["id"]])
    with pytest.raises(actions.NotApproved, match="changed after"):
        actions.apply(con, synth_home, a["id"])


def test_apply_then_undo_restores_exactly(synth_home):
    con, r = _run(synth_home)
    [a] = actions.propose_tag_fixes(con, r)
    before = con.execute("SELECT count(*) FROM costs WHERE tags IS NULL OR "
                         "json_extract_string(tags, '$.application') IS NULL").fetchone()[0]
    actions.approve(con, a["id"], "alex")
    rec = actions.apply(con, synth_home, a["id"])
    m = rec["measure"]
    assert m["after"]["application"]["covered_share"] > m["before"]["application"]["covered_share"]
    assert m["after"]["application"]["untagged_spend"] < m["before"]["application"]["untagged_spend"]
    assert (synth_home / "receipts" / f"{rec['id']}.md").exists()
    assert any(c.startswith("aws resourcegroupstaggingapi") for c in rec["cloud_commands"])
    u = actions.undo(con, synth_home, a["id"], "alex")
    assert u["restored_exactly"] is True
    after = con.execute("SELECT count(*) FROM costs WHERE tags IS NULL OR "
                        "json_extract_string(tags, '$.application') IS NULL").fetchone()[0]
    assert after == before
    assert con.execute("SELECT count(*) FROM tag_overrides").fetchone()[0] == 0
    # receipts are hash-chained
    assert u["prev_receipt_sha256"] == rec["sha256"]
    with pytest.raises(ValueError):
        actions.undo(con, synth_home, a["id"], "alex")


def test_ticket_apply_and_withdraw(synth_home):
    con, r = _run(synth_home)
    t = actions.propose_ticket(con, r)
    assert "SQL behind every number" in t["payload"]["body_md"]
    assert "acct-1" in t["title"]
    actions.approve(con, t["id"], "alex")
    rec = actions.apply(con, synth_home, t["id"])
    path = synth_home / "tickets" / f"{t['id']}.md"
    assert path.exists() and "```sql" in path.read_text()
    actions.undo(con, synth_home, t["id"], "alex")
    assert not path.exists() and (synth_home / "tickets" / "withdrawn" / path.name).exists()
    assert rec["approved_by"] == "alex"


def test_proposals_are_deduplicated_and_approval_needs_a_name(synth_home):
    con, r = _run(synth_home)
    a1 = actions.propose_tag_fixes(con, r)[0]
    a2 = actions.propose_tag_fixes(con, r)[0]
    assert a1["id"] == a2["id"]
    with pytest.raises(ValueError):
        actions.approve(con, a1["id"], "  ")


def test_tag_fix_changes_the_analysis_and_undo_puts_it_back(synth_home):
    con, r = _run(synth_home)
    [a] = actions.propose_tag_fixes(con, r)
    q = "SELECT count(*) FROM costs WHERE json_extract_string(tags, '$.application') = 'checkout'"
    n0 = con.execute(q).fetchone()[0]
    actions.approve(con, a["id"], "x")
    actions.apply(con, synth_home, a["id"])
    assert con.execute(q).fetchone()[0] == n0 + 4
    actions.undo(con, synth_home, a["id"], "x")
    assert con.execute(q).fetchone()[0] == n0


def test_finout_virtual_tag_draft_is_staged_and_ordered(synth_home):
    con, r = _run(synth_home)
    [a] = actions.propose_tag_fixes(con, r)
    d = {x["body"]["name"]: x for x in a["payload"]["finout_virtual_tag_drafts"]}
    app = d["application (filled)"]
    assert app["url"].endswith("setAsLive=false")
    rules = app["body"]["rules"]
    assert rules[0]["filters"]["operator"] == "exists" and rules[0]["to"] == {"key": "application", "costCenter": "AWS"}
    assert any(r_["to"] == {"key": "App", "costCenter": "AWS"} for r_ in rules)          # alias rule
    fill = [r_ for r_ in rules if r_["to"] == "checkout"][0]["filters"]["AND"]
    assert fill[0]["value"] == ["acct-1"] and fill[1]["operator"] == "notExists"
