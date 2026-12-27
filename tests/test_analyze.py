import csv
import datetime as dt
import gzip

import pytest

from spendwhy import analyze, store


def test_known_answer(synth_home):
    con = store.connect(synth_home)
    r = analyze.explain(con, metric="billed")
    assert r["week"] == "2024-09-23" and r["prev_week"] == "2024-09-16"
    assert r["partial_weeks_skipped"] == ["2024-09-30"]
    t = r["total"]
    assert t["prev"] == pytest.approx(24) and t["cur"] == pytest.approx(64) and t["change"] == pytest.approx(40)
    cc = {i["item"]: i["change"] for i in r["breakdowns"]["charge_category"]["items"]}
    assert cc == pytest.approx({"Usage": 36, "Credit": 4})
    v = r["volume_rate"]
    assert v["volume"] == pytest.approx(30) and v["rate"] == pytest.approx(1)
    assert v["new_skus"] == pytest.approx(8) and v["stopped_skus"] == pytest.approx(-3)
    assert v["usage_change"] == pytest.approx(36)
    assert all(c["ok"] for c in r["checks"])
    # storage is out of scope
    assert "Amazon S3" not in {i["item"] for i in r["breakdowns"]["service"]["items"]}


def test_drill_follows_usage_not_credits(synth_home):
    r = analyze.explain(store.connect(synth_home), metric="billed")
    d = r["drill"]
    assert d[0]["dim"] == "sub_account" and d[0]["item"] == "acct-1" and d[0]["change"] == pytest.approx(30)
    assert d[-1]["dim"] == "sku" and d[-1]["item"] == "SKU-A"
    leaf = r["leaf"][0]
    # 4 week-B lines in acct-1 are untagged, so inside business_unit=payments it is 10 -> 21 hours
    assert (d[1]["dim"], d[1]["item"]) == ("tag:business_unit", "payments")  # the key covering most spend
    assert leaf["qty_prev"] == pytest.approx(10) and leaf["qty_cur"] == pytest.approx(21)
    assert leaf["unit_cost_prev"] == pytest.approx(2) and leaf["unit_cost_cur"] == pytest.approx(2)


def test_sku_net_vs_usage_split(synth_home):
    r = analyze.explain(store.connect(synth_home), metric="billed")
    a = next(i for i in r["breakdowns"]["sku"]["items"] if i["item"] == "SKU-A")
    assert a["change"] == pytest.approx(34) and a["usage_change"] == pytest.approx(30)
    assert a["credit_change"] == pytest.approx(4)


def test_week_argument_and_errors(synth_home):
    con = store.connect(synth_home)
    r = analyze.explain(con, week="2024-09-27", metric="billed")  # any day in the week
    assert r["week"] == "2024-09-23" and r["week_choice"] == "week you asked for"
    with pytest.raises(Exception):
        analyze.explain(con, category="NoSuchCategory")


def test_auto_metric_detects_rounded_effective_cost(tmp_path):
    from conftest import row, write_csv
    rows = [row("2024-09-16", 0.0, qty=1), row("2024-09-17", 1.37, eff=1.0, qty=1), row("2024-09-18", 2.61, eff=3.0, qty=1),
            row("2024-09-24", 4.11, eff=4.0, qty=1), row("2024-09-25", 0.73, eff=1.0, qty=1),
            row("2024-09-30", 1.13, qty=1)]
    h = store.home(tmp_path / "w")
    store.load(h, write_csv(tmp_path / "f.csv", rows))
    r = analyze.explain(store.connect(h))
    assert r["metric"]["metric"] == "billed" and "rounded" in r["metric"]["note"]
    r2 = analyze.explain(store.connect(h), metric="effective")
    assert r2["metric"]["metric"] == "effective" and r2["metric"]["note"].startswith("Warning")


def test_every_query_reruns_to_the_same_result(sample_home):
    con = store.connect(sample_home, read_only=True)
    r = analyze.explain(con)
    assert len(r["queries"]) >= 15
    for q in r["queries"]:
        rows = [[analyze._jsonable(v) for v in row] for row in con.execute(q["sql"]).fetchall()]
        assert analyze.same_result(rows[:50], q["result"]), q["id"]


def test_total_matches_an_independent_python_sum(sample_home):
    """Re-derive the headline from the raw CSV with the csv module, no DuckDB involved."""
    r = analyze.explain(store.connect(sample_home, read_only=True))
    col = "BilledCost" if r["metric"]["metric"] == "billed" else "EffectiveCost"
    cur_w, prev_w = dt.date.fromisoformat(r["week"]), dt.date.fromisoformat(r["prev_week"])
    sums = {cur_w: 0.0, prev_w: 0.0}
    with gzip.open(store.sample_path(), "rt", newline="") as f:
        for rec in csv.DictReader(f):
            if rec["ServiceCategory"] != "Compute":
                continue
            d = dt.datetime.fromisoformat(rec["ChargePeriodStart"]).date()
            wk = d - dt.timedelta(days=d.weekday())
            if wk in sums and rec[col] not in ("NULL", ""):
                sums[wk] += float(rec[col])
    assert r["total"]["prev"] == pytest.approx(sums[prev_w], abs=1e-6)
    assert r["total"]["cur"] == pytest.approx(sums[cur_w], abs=1e-6)


def test_bundled_sample_checks_pass(sample_home):
    r = analyze.explain(store.connect(sample_home, read_only=True))
    assert all(c["ok"] for c in r["checks"])
    assert r["metric"]["metric"] == "billed"  # the sample's EffectiveCost is rounded


def test_rejects_non_focus_file(tmp_path):
    p = tmp_path / "x.csv"
    p.write_text("a,b\n1,2\n")
    with pytest.raises(ValueError, match="missing columns"):
        store.load(store.home(tmp_path / "w"), p)
