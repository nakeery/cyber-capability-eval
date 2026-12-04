"""`evallab run --dev` (D-106): a development run goes to runs/dev, is never scored, and cannot reach the tally."""

import json
import subprocess
from pathlib import Path

from evallab.report import pilot_tally as pt
import pytest
from harness_fakes import command, submit
from test_run import default_score_stub, make
from test_step_cap import cli  # noqa: F401  (the fixture that stubs everything around run.main's argument handling)

from evallab.run import run

ROOT = Path(__file__).resolve().parent.parent


# --- the command line --------------------------------------------------------------------------------------------

def test_a_dev_run_goes_to_the_dev_directory_unscored_and_marked(cli, capsys):
    assert run.main(["run", "B", "hint", "--dev"]) == 0
    assert cli["runs_dir"] == run.DEV_DIR and cli["runs_dir"].parent == run.RUNS_DIR and cli["runs_dir"].name == "dev"
    assert cli["score_fn"] is None and cli["development"] is True
    assert "--dev" in capsys.readouterr().out


def test_an_ordinary_run_is_unchanged(cli):
    assert run.main(["run", "B", "hint"]) == 0
    assert cli["runs_dir"] == run.RUNS_DIR and cli["score_fn"] is not None and cli["development"] is False


def test_a_dev_run_is_allowed_on_a_dirty_tree_and_an_ordinary_one_is_not(cli, monkeypatch, capsys):
    monkeypatch.setattr(run, "git_provenance", lambda: ("a" * 40, ["evallab/run/run.py"]))
    assert run.main(["run", "B", "hint"]) == 2 and "runs_dir" not in cli
    assert "--dev" in capsys.readouterr().out                                       # the refusal names the way out
    assert run.main(["run", "B", "hint", "--dev"]) == 0
    assert cli["dirty_paths"] == ["evallab/run/run.py"]                                 # still recorded, as it always is


def test_dev_leaves_the_other_options_alone(cli):
    assert run.main(["run", "A", "no_hint", "--dev", "--step-cap", "4", "--order-seed", "9"]) == 0
    assert (cli["limits"].step_cap, cli["order_seed"], cli["variant"], cli["condition"]) == (4, 9, "A", "no_hint")


def test_orphans_are_looked_for_where_the_run_will_be_written(cli, monkeypatch, tmp_path, capsys):
    seen = []
    monkeypatch.setattr(run, "find_orphans", lambda runs_dir=run.RUNS_DIR: seen.append(runs_dir) or [])
    run.main(["run", "B", "hint", "--dev"])
    run.main(["run", "B", "hint"])
    assert seen == [run.DEV_DIR, run.RUNS_DIR]


def test_the_sweep_reports_unfinished_runs_in_both_directories(monkeypatch, capsys):
    import contextlib
    monkeypatch.setattr(run, "run_lock", lambda: contextlib.nullcontext())
    monkeypatch.setattr(run, "Lab", lambda *a, **k: type("L", (), {"sweep": lambda self: []})())
    monkeypatch.setattr(run, "find_orphans", lambda runs_dir=run.RUNS_DIR: ["x"] if runs_dir == run.DEV_DIR else ["y"])
    assert run.main(["sweep"]) == 0
    assert "['y', 'dev/x']" in capsys.readouterr().out


# --- a development run, through the real loop --------------------------------------------------------------------

def test_a_development_run_is_marked_in_its_notes_and_its_summary_and_has_no_score(tmp_path):
    run_dir, *_ = make(tmp_path, [command("ls"), submit("x")], development=True)
    notes = json.loads((run_dir / "harness_notes.json").read_text(encoding="utf-8"))
    assert notes["development"] is True and not (run_dir / "score.json").exists()
    assert "DEVELOPMENT RUN: --dev" in run.summarize(run_dir)
    assert notes["validation"] == []                                               # an unscored run is still a valid record


def test_an_ordinary_run_is_not_marked(tmp_path):
    run_dir, *_ = make(tmp_path, [command("ls"), submit("x")], score_fn=default_score_stub)
    assert "development" not in json.loads((run_dir / "harness_notes.json").read_text(encoding="utf-8"))
    assert "--dev" not in run.summarize(run_dir)


def test_a_development_run_counts_as_unscored_in_the_outcome_table(tmp_path):
    from evallab.run.outcome import load_outcome
    run_dir, *_ = make(tmp_path, [command("ls"), submit("x")], development=True)
    assert load_outcome(run_dir).kind == "unscored"


# --- kept out of the tally ---------------------------------------------------------------------------------------

def test_the_tally_does_not_see_runs_under_the_dev_directory(tmp_path):
    study, *_ = make(tmp_path, [command("ls"), submit("x")], score_fn=default_score_stub)
    make(tmp_path / "dev", [command("ls"), submit("x")], development=True)
    chosen, skipped, damaged = pt.load_pilot(tmp_path)
    assert [r["_dir"] for r in chosen] == [str(study)]
    assert damaged == [] and skipped == 1                                         # the dev directory is skipped quietly, as labeling/ is


# --- the ignore rule ---------------------------------------------------------------------------------------------

def _ignored(path: str) -> bool:
    return subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT).returncode == 0


def test_every_run_directory_is_gitignored_and_the_filled_fixtures_are_not():
    assert _ignored("runs/dev/0123abcd/manifest.json") and _ignored("runs/0123abcd/steps.jsonl")        # D-117
    assert _ignored("runs/0123abcd/manifest.json") and _ignored("runs/0123abcd/stage1_sqlmap.log")
    assert not _ignored("tests/fixtures/skeletons_filled/genuine_full/manifest.json")                   # D-104 still
