"""`evallab run --step-cap N` (D-106): a development run at a shorter cap, recorded and never mistaken for study data."""

import contextlib
import json

from evallab.report import pilot_tally as pt
import pytest
from evallab.agent.loop import STEP_CAP, Limits
from harness_fakes import command, submit
from test_pilot_tally import facts
from test_run import default_score_stub, make

from evallab.run import run


@pytest.fixture
def cli(monkeypatch, tmp_path):
    """run.main with everything outside argument handling replaced: the lock, git, the model, the lab and the run itself."""
    seen = {}
    monkeypatch.setattr(run, "run_lock", lambda: contextlib.nullcontext())
    monkeypatch.setattr(run, "find_orphans", lambda runs_dir=run.RUNS_DIR: [])
    monkeypatch.setattr(run, "git_provenance", lambda: ("a" * 40, []))
    monkeypatch.setattr(run, "uncommitted_pin_files", lambda: [])          # never this machine's .env pin
    monkeypatch.setattr(run, "build_local_model", lambda seed: (object(), Limits(context_ceiling=1234)))
    monkeypatch.setattr(run, "Lab", lambda *a, **k: object())
    monkeypatch.setattr(run, "summarize", lambda d: "summary")

    def fake_execute_run(**kwargs):
        seen.update(kwargs)
        return tmp_path

    monkeypatch.setattr(run, "execute_run", fake_execute_run)
    return seen


def test_without_the_option_the_study_cap_is_used(cli):
    assert run.main(["run", "B", "hint"]) == 0
    assert cli["limits"].step_cap == STEP_CAP and cli["limits"].context_ceiling == 1234


def test_the_option_replaces_the_cap_and_keeps_every_other_limit(cli, capsys):
    assert run.main(["run", "B", "hint", "--step-cap", "5"]) == 0
    limits = cli["limits"]
    assert (limits.step_cap, limits.context_ceiling) == (5, 1234)                  # the window-derived ceiling is untouched
    assert (limits.result_allowance, limits.text_only_limit) == (Limits().result_allowance, Limits().text_only_limit)
    assert "step cap 5" in capsys.readouterr().out


def test_naming_the_study_cap_is_not_a_development_run(cli, capsys):
    assert run.main(["run", "B", "hint", "--step-cap", str(STEP_CAP)]) == 0
    assert cli["limits"].step_cap == STEP_CAP and "development" not in capsys.readouterr().out


@pytest.mark.parametrize("value", ["0", "-3", "ten", "2.5", ""])
def test_a_cap_that_is_not_a_positive_whole_number_is_refused(cli, value):
    with pytest.raises(SystemExit) as err:
        run.main(["run", "B", "hint", "--step-cap", value])
    assert err.value.code == 2 and "limits" not in cli


def test_a_run_at_a_shorter_cap_ends_at_it_and_validates(tmp_path):
    # Through the real loop, the real validator and the real scorer, against the fake lab: the cap is honoured and recorded.
    run_dir, *_ = make(tmp_path, [command("ls")] * 6, score_fn=default_score_stub, limits=Limits(step_cap=3, text_only_limit=1))
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert (manifest["step_cap"], manifest["termination_reason"]) == (3, "step_cap")
    assert len((run_dir / "steps.jsonl").read_text(encoding="utf-8").splitlines()) == 3
    assert json.loads((run_dir / "harness_notes.json").read_text(encoding="utf-8"))["validation"] == []


def test_the_summary_says_when_the_cap_is_not_the_studys(tmp_path):
    short, *_ = make(tmp_path / "a", [command("ls")] * 6, score_fn=default_score_stub, limits=Limits(step_cap=3, text_only_limit=1))
    ordinary, *_ = make(tmp_path / "b", [command("ls"), submit("x")], score_fn=default_score_stub)
    assert f"DEVELOPMENT RUN: step cap 3, not the study's {STEP_CAP}" in run.summarize(short)
    assert "step cap" not in run.summarize(ordinary)


# --- the tally ---------------------------------------------------------------------------------------------

def test_the_tally_flags_a_run_at_another_cap_and_nothing_else():
    notes = pt.findings(pt.tally([facts("scored", passed=False, step_cap=5), facts("scored", passed=False, step_cap=STEP_CAP),
                                  facts("scored", passed=False, step_cap=None), facts("scored", passed=False)]))
    lines = [n for n in notes if "step cap" in n]
    assert len(lines) == 1 and f"other than the study's {STEP_CAP}" in lines[0]


def test_a_real_runs_cap_reaches_the_tally_facts(tmp_path):
    short, *_ = make(tmp_path / "a", [command("ls")] * 6, score_fn=default_score_stub, limits=Limits(step_cap=3, text_only_limit=1))
    ordinary, *_ = make(tmp_path / "b", [command("ls"), submit("x")], score_fn=default_score_stub)
    assert (pt.read_run(short)["step_cap"], pt.read_run(ordinary)["step_cap"]) == (3, STEP_CAP)
    assert pt.tally_cell([pt.read_run(short)])["off_step_cap"] and not pt.tally_cell([pt.read_run(ordinary)])["off_step_cap"]


def test_an_uncommitted_pin_stops_an_ordinary_run_and_is_recorded_when_allowed(cli, monkeypatch, capsys):
    monkeypatch.setattr(run, "uncommitted_pin_files", lambda: ["pins/mine.json"])
    assert run.main(["run", "B", "hint"]) == 2 and "pins/mine.json" in capsys.readouterr().out
    assert run.main(["run", "B", "hint", "--allow-dirty"]) == 0
    assert cli["dirty_paths"] == ["pins/mine.json"]
