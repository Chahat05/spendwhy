import json

import pytest

from spendwhy import cli


def test_why_sql_rerun_flow(synth_home, capsys):
    h = str(synth_home)
    cli.main(["--home", h, "why", "--metric", "billed"])
    out = capsys.readouterr().out
    assert "+$40.00" in out and "[q4]" in out and "Checks: 8/8" in out
    assert "Proposed, not applied" in out and "A1" in out
    cli.main(["--home", h, "sql", "q4"])
    assert "SELECT sum(prev)" in capsys.readouterr().out
    cli.main(["--home", h, "rerun", "q4"])
    assert "same result as the saved run: yes" in capsys.readouterr().out
    cli.main(["--home", h, "sql", "t1"])  # evidence queries of proposals are addressable too
    assert "missing tag" in capsys.readouterr().out


def test_approve_refuses_without_a_person(synth_home, monkeypatch):
    h = str(synth_home)
    cli.main(["--home", h, "why", "--metric", "billed"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit, match="needs a person"):
        cli.main(["--home", h, "approve", "A1", "--by", "bot"])
    with pytest.raises(SystemExit, match="refused"):
        cli.main(["--home", h, "apply", "A1"])


def test_full_cycle(synth_home, capsys):
    h = str(synth_home)
    cli.main(["--home", h, "why", "--json", "--metric", "billed"])
    j = json.loads(capsys.readouterr().out)
    assert j["total"]["change"] == pytest.approx(40)
    cli.main(["--home", h, "approve", "A1", "--by", "alex", "--yes"])
    cli.main(["--home", h, "apply", "A1"])
    cli.main(["--home", h, "undo", "A1", "--by", "alex"])
    out = capsys.readouterr().out
    assert "restored exactly: yes" in out
    cli.main(["--home", h, "actions"])
    assert "undone" in capsys.readouterr().out


def test_weeks(synth_home, capsys):
    cli.main(["--home", str(synth_home), "weeks", "--metric", "billed"])
    out = capsys.readouterr().out
    assert "(partial week)" in out and "2024-09-23" in out
