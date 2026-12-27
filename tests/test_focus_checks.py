"""FOCUS conformance details that change the answer: currencies, ChargeCategory spelling, purchases."""
import csv

import pytest

from spendwhy import analyze, render, store

from conftest import COLS, row, synthetic_rows


def _load(tmp_path, rows, extra_cols=()):
    p = tmp_path / "f.csv"
    with open(p, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS + list(extra_cols))
        w.writeheader()
        for r in rows:
            w.writerow(r)
    h = store.home(tmp_path / "ws")
    info = store.load(h, p)
    return h, info


def _with_currency(rows, code):
    return [{**r, "BillingCurrency": code} for r in rows]


def test_two_currencies_are_never_added(tmp_path):
    eur = [{**r, "SubAccountName": "eu-" + r["SubAccountName"]} for r in _with_currency(synthetic_rows(), "EUR")]
    h, info = _load(tmp_path, _with_currency(synthetic_rows(), "USD") + eur, ["BillingCurrency"])
    assert any("2 billing currencies" in n for n in info["focus_checks"])
    con = store.connect(h)
    with pytest.raises(ValueError, match="--currency"):
        analyze.explain(con, metric="billed")
    r = analyze.explain(con, metric="billed", currency="EUR")
    assert r["total"]["change"] == pytest.approx(40)  # same known answer, EUR rows only
    assert all(c["ok"] for c in r["checks"])
    out = render.text(r)
    assert "currency = EUR only" in out and "EUR 64.00" in out and "$" not in out.split("\n", 3)[3]
    with pytest.raises(ValueError, match="No Compute rows billed in GBP"):
        analyze.explain(con, metric="billed", currency="GBP")


def test_single_currency_needs_no_flag(tmp_path):
    h, info = _load(tmp_path, _with_currency(synthetic_rows(), "USD"), ["BillingCurrency"])
    assert info["focus_checks"] == []
    r = analyze.explain(store.connect(h), metric="billed")
    assert r["currency"] == "USD" and r["total"]["change"] == pytest.approx(40)


def test_charge_category_case_is_normalized_and_reported(tmp_path):
    rows = synthetic_rows()
    rows.append({**row("2024-09-26", 4.0, "SKU-NEW", res="arn:aws:ec2:us-east-1:1:instance/i-x", acct="acct-3", qty=1),
                 "ChargeCategory": "usage"})
    h, info = _load(tmp_path, rows)
    assert any("'usage' on 1 rows" in n and "read as Usage" in n for n in info["focus_checks"])
    r = analyze.explain(store.connect(h), metric="billed")
    cc = {i["item"]: i["change"] for i in r["breakdowns"]["charge_category"]["items"]}
    assert cc == pytest.approx({"Usage": 40, "Credit": 4})  # the lowercase row counts as usage, not "other"


def test_commitment_purchase_is_named_not_hidden(tmp_path):
    rows = synthetic_rows() + [row("2024-09-24", 30.0, "SKU-RI", cat="Purchase")]
    h, _ = _load(tmp_path, rows)
    r = analyze.explain(store.connect(h), metric="billed")
    out = render.text(r)
    assert "purchases +$30.00" in out
    assert "careful: +$30.00 of the change is commitment purchases" in out
    assert all(c["ok"] for c in r["checks"])
