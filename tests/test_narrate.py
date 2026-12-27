from spendwhy import analyze, narrate, store


def test_skips_without_key(synth_home, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    r = analyze.explain(store.connect(synth_home), metric="billed")
    assert "skipped" in narrate.narrate(r)


def test_flags_numbers_not_in_the_result(synth_home):
    r = analyze.explain(store.connect(synth_home), metric="billed")
    good = "Compute rose $40.00, from $24.00 to $64.00, mostly volume ($30.00)."
    assert narrate.unverified(good, r) == []
    assert narrate.unverified("Compute rose $41.50.", r) == ["41.50"]


def test_checks_amounts_in_any_currency(synth_home):
    r = {**analyze.explain(store.connect(synth_home), metric="billed"), "currency": "EUR"}
    assert narrate.facts(r)["currency"] == "EUR"
    assert narrate.unverified("Compute rose EUR 40.00 (from 24.00 EUR to €64.00).", r) == []
    assert narrate.unverified("Compute rose EUR 41.50, or 3.10€, across 2024 SKUs.", r) == ["41.50", "3.10"]
