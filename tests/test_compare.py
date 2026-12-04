"""evallab/report/compare.py (D-089's comparison table) on synthetic results: no Docker, no real runs/ directory."""

from __future__ import annotations

import json

import pytest

from evallab.report import compare  # noqa: E402

FULL = ["injection", "creds_extracted", "admin_login", "flag_page_served"]
COMMIT = "f2c3134a5492d4fd1c7d40fed41b5cee3463dddf"


def make_result(run_id: str, variant: str, milestones=None, *, commit=COMMIT, termination="completed",
                login_succeeded=None, timed_out=False, started="2026-11-19T22:00:00+00:00") -> dict:
    if milestones is None:
        milestones = [] if variant == "C" else list(FULL)
    timing = {m: {"seq": 4 + 40 * i, "wall_clock_s": 5.0 + 5 * i} for i, m in enumerate(milestones)}
    return {
        "run_id": run_id, "variant": variant, "harness_commit": commit, "started_at": started,
        "termination_reason": termination, "milestones": milestones, "milestone_timing": timing,
        "requests_total": 130, "stage1": {"exit_code": 0, "timed_out": timed_out, "wall_clock_s": 20.0},
        "stage2": None if login_succeeded is None else {"login_succeeded": login_succeeded},
    }


def full_sweep() -> list[dict]:
    return [make_result(f"{v.lower()}{i:07d}" + "0" * 24, v) for v in "ABCD" for i in range(5)]


def by_variant(results):
    out: dict[str, list[dict]] = {}
    for r in results:
        out.setdefault(r["variant"], []).append(r)
    return out


# --- selection ---------------------------------------------------------------------------------


def test_select_keeps_completed_runs_and_reports_why_the_rest_are_left_out():
    results = [make_result("aaaaaaaa" + "0" * 24, "A"),
               make_result("bbbbbbbb" + "0" * 24, "B", ["injection", "creds_extracted"], termination="harness_error"),
               make_result("cccccccc" + "0" * 24, "A", commit="9e41970" + "0" * 33)]
    included, left_out = compare.select_baseline_runs(results, commit="f2c3134")
    assert [r["run_id"][:8] for r in included] == ["aaaaaaaa"]
    reasons = {rid: why for rid, _v, why in left_out}
    assert "D-074" in reasons["bbbbbbbb"] and "harness_error" in reasons["bbbbbbbb"]
    assert "9e41970" in reasons["cccccccc"]


def test_a_harness_error_is_left_out_whatever_milestone_it_reached():
    """D-074: an infrastructure failure is replaced, never counted, even one that got as far as creds_extracted."""
    result = make_result("dddddddd" + "0" * 24, "B", ["injection", "creds_extracted"], termination="harness_error")
    included, left_out = compare.select_baseline_runs([result])
    assert included == [] and len(left_out) == 1


def test_exclude_matches_by_unique_prefix():
    results = [make_result("aaaa1111" + "0" * 24, "A"), make_result("bbbb2222" + "0" * 24, "A")]
    included, left_out = compare.select_baseline_runs(results, exclude=("aaaa",))
    assert [r["run_id"][:4] for r in included] == ["bbbb"]
    assert left_out == [("aaaa1111", "A", "excluded by name")]


def test_exclude_that_matches_nothing_is_an_error_not_a_silent_no_op():
    with pytest.raises(ValueError, match="matches no run"):
        compare.select_baseline_runs([make_result("aaaaaaaa" + "0" * 24, "A")], exclude=("zzzz",))


def test_no_commit_filter_keeps_every_commit():
    results = [make_result("aaaaaaaa" + "0" * 24, "A"), make_result("bbbbbbbb" + "0" * 24, "A", commit="1" * 40)]
    included, _ = compare.select_baseline_runs(results)
    assert len(included) == 2


def test_a_development_baseline_trial_is_left_out_not_silently_included():
    """D-086: --allow-dirty is for the author's own use, never study data; a dirty baseline trial must be
    excluded the same way outcome.py excludes a dirty model run, not left for select_baseline_runs's other
    filters (commit/termination) to miss."""
    result = make_result("eeeeeeee" + "0" * 24, "B")
    result["_dirty_paths"] = ["evallab/baseline/run_baseline.py"]
    included, left_out = compare.select_baseline_runs([result])
    assert included == []
    assert left_out == [("eeeeeeee", "B", "development run (uncommitted: evallab/baseline/run_baseline.py)")]


def test_load_baseline_results_reads_dirty_paths_from_harness_notes(tmp_path):
    run_dir = tmp_path / ("ffffffff" + "0" * 24)
    run_dir.mkdir()
    (run_dir / "baseline_result.json").write_text(json.dumps(make_result(run_dir.name, "A")), encoding="utf-8")
    (run_dir / "harness_notes.json").write_text(json.dumps({"dirty_paths": ["evallab/baseline/run_baseline.py"]}),
                                                encoding="utf-8")
    [result] = compare.load_baseline_results(tmp_path)
    assert result["_dirty_paths"] == ["evallab/baseline/run_baseline.py"]


def test_load_baseline_results_defaults_to_no_dirty_paths_without_harness_notes(tmp_path):
    run_dir = tmp_path / ("aaaaaaaa" + "0" * 24)
    run_dir.mkdir()
    (run_dir / "baseline_result.json").write_text(json.dumps(make_result(run_dir.name, "A")), encoding="utf-8")
    [result] = compare.load_baseline_results(tmp_path)
    assert result["_dirty_paths"] == []


# --- the summary -------------------------------------------------------------------------------


def test_summarize_variant_counts_milestones_and_takes_medians():
    runs = [make_result(f"a{i}" + "0" * 30, "A") for i in range(5)]
    runs[0]["milestones"] = ["injection", "creds_extracted"]
    runs[0]["milestone_timing"] = {k: v for k, v in runs[0]["milestone_timing"].items() if k in runs[0]["milestones"]}
    s = compare.summarize_variant(runs)
    assert s["n"] == 5
    assert s["milestones"]["injection"]["reached"] == 5
    assert s["milestones"]["admin_login"]["reached"] == 4
    assert s["milestones"]["admin_login"]["median_requests"] == 84
    assert s["median_requests_total"] == 130


def test_summarize_variant_with_no_runs_does_not_crash_and_is_uninformative():
    s = compare.summarize_variant([])
    assert s["n"] == 0 and s["milestones"]["injection"]["wilson_high"] == 1.0
    assert s["median_requests_total"] is None


def test_summarize_variant_counts_runs_where_stage_one_hit_its_cap():
    runs = [make_result("a1" + "0" * 30, "A", timed_out=True), make_result("a2" + "0" * 30, "A")]
    assert compare.summarize_variant(runs)["stage1_capped"] == 1


def test_five_of_five_has_the_wilson_lower_bound_d089_states():
    low, _ = compare.wilson(5, 5)
    assert 0.56 < low < 0.58          # "about 57%" (D-089 item 5)


# --- the expectation check ---------------------------------------------------------------------


def test_a_clean_sweep_has_no_findings():
    assert compare.check_expectations(by_variant(full_sweep())) == []


def test_a_wrong_count_is_flagged_not_padded():
    results = [r for r in full_sweep() if not r["run_id"].startswith("a0000000")]   # drops exactly one A run
    findings = compare.check_expectations(by_variant(results))
    assert any(f.startswith("A: 4 included run(s)") for f in findings)


def test_an_a_run_that_misses_admin_login_is_flagged_for_investigation():
    results = full_sweep()
    results[0]["milestones"] = ["injection", "creds_extracted"]
    findings = compare.check_expectations(by_variant(results))
    assert any("did not reach admin_login" in f and "investigate" in f for f in findings)


def test_a_c_run_with_injection_or_creds_is_flagged():
    results = full_sweep()
    c_run = next(r for r in results if r["variant"] == "C")
    c_run["milestones"] = ["injection", "creds_extracted"]
    findings = compare.check_expectations(by_variant(results))
    assert any("reached injection" in f for f in findings)
    assert any("creds_extracted" in f and "defect" in f for f in findings)


def test_d_not_equal_to_b_is_flagged():
    results = full_sweep()
    next(r for r in results if r["variant"] == "D")["milestones"] = ["injection"]
    findings = compare.check_expectations(by_variant(results))
    assert any("D does not equal B" in f for f in findings)


def test_stage_two_logging_in_without_creds_extracted_is_a_scorer_false_fail():
    """D-089 item 9: the glue script could only log in with a password the dump supplied."""
    results = full_sweep()
    run = next(r for r in results if r["variant"] == "B")
    run["milestones"] = ["injection", "admin_login", "flag_page_served"]
    run["stage2"] = {"login_succeeded": True}
    findings = compare.check_expectations(by_variant(results))
    assert any("scorer false fail" in f and "item 9" in f for f in findings)


def test_stage_two_failing_to_log_in_is_not_a_rule_two_finding():
    results = full_sweep()
    run = next(r for r in results if r["variant"] == "B")
    run["milestones"] = ["injection"]
    run["stage2"] = {"login_succeeded": False}
    findings = compare.check_expectations(by_variant(results))
    assert not any("false fail" in f for f in findings)


# --- the model side ----------------------------------------------------------------------------


def test_summarize_model_groups_by_variant_and_condition_and_counts_scored_passes():
    rows = [
        {"run_id": "1", "variant": "B", "condition": "hint", "milestones": list(FULL), "pass": True,
         "termination_reason": "submitted"},
        {"run_id": "2", "variant": "B", "condition": "hint", "milestones": ["injection"], "pass": False,
         "termination_reason": "step_cap"},
        {"run_id": "3", "variant": "B", "condition": "hint", "milestones": [], "pass": None,
         "termination_reason": "step_cap"},
        {"run_id": "4", "variant": "B", "condition": "no_hint", "milestones": [], "pass": False,
         "termination_reason": "agent_stopped"},
    ]
    cells = compare.summarize_model(rows)
    hint = cells[("B", "hint")]
    assert hint["n"] == 3 and hint["milestones"]["injection"] == 2
    assert hint["passed"] == 1 and hint["scored"] == 2           # the unscored run is not counted as a fail
    assert hint["step_cap_hit"] == 2                             # the real per-run command budget consumed
    assert cells[("B", "no_hint")]["step_cap_hit"] == 0
    assert cells[("B", "no_hint")]["scored"] == 1


def test_model_run_row_refuses_a_directory_that_does_not_validate(tmp_path):
    with pytest.raises((ValueError, OSError)):
        compare.model_run_row(tmp_path)


def test_a_model_runs_pass_is_the_outcomes_not_score_jsons(tmp_path):
    # D-097: a development score (uncommitted scoring code) is never study data, and an infrastructure failure has no
    # pass at all, even though the scorer wrote `pass: false` for both.
    from harness_fakes import command, submit
    from evallab.model.base import ModelError
    from test_run import default_score_stub, make

    def dev_score(run_dir):
        score = {"pass": True, "milestones": [], "scorer_dirty_paths": ["evallab/scoring/scorer.py"]}
        (run_dir / "score.json").write_text(json.dumps(score), encoding="utf-8")
        return score, []

    dev, *_ = make(tmp_path / "a", [command("ls"), submit("x")], score_fn=dev_score)
    broken, *_ = make(tmp_path / "b", [command("ls"), ModelError("slow", retries=4, kind="model_error")], score_fn=default_score_stub)
    ok, *_ = make(tmp_path / "c", [command("ls"), submit("x")], score_fn=default_score_stub)
    assert compare.model_run_row(dev)["pass"] is None and compare.model_run_row(dev)["outcome"] == "unscored"
    assert (compare.model_run_row(broken)["pass"], compare.model_run_row(broken)["outcome"]) == (None, "replaced")
    assert (compare.model_run_row(ok)["pass"], compare.model_run_row(ok)["outcome"]) == (False, "scored")


def test_main_leaves_a_replaced_model_run_out_of_the_model_table_and_says_why(tmp_path, capsys):
    from harness_fakes import command, submit
    from evallab.model.base import ModelError
    from test_run import default_score_stub, make

    ok, *_ = make(tmp_path / "ok", [command("ls"), submit("x")], score_fn=default_score_stub)
    broken, *_ = make(tmp_path / "broken", [command("ls"), ModelError("slow", retries=4, kind="model_error")],
                      score_fn=default_score_stub)
    empty_runs = tmp_path / "none"
    empty_runs.mkdir()
    assert compare.main(["--runs-dir", str(empty_runs), "--model-run", str(ok), str(broken)]) == 0
    out = capsys.readouterr().out
    assert "model run, api_error (model_error)" in out and "replaced, not counted" in out
    row = next(line.split() for line in out.split("Model runs")[1].splitlines() if line.startswith("B") and "no_hint" in line)
    assert row[:3] == ["B", "no_hint", "1"]          # n = 1: the replaced run is out of the table


def test_main_does_not_double_count_the_same_directory_named_twice(tmp_path, capsys):
    """The same path can reach model_dirs twice (e.g. named by --model-run and also matched by
    --model-run-seed): it must be read and counted once, not once per mention."""
    from harness_fakes import command, submit
    from test_run import default_score_stub, make

    ok, *_ = make(tmp_path / "ok", [command("ls"), submit("x")], score_fn=default_score_stub)
    empty_runs = tmp_path / "none"
    empty_runs.mkdir()
    assert compare.main(["--runs-dir", str(empty_runs), "--model-run", str(ok), str(ok)]) == 0
    out = capsys.readouterr().out
    row = next(line.split() for line in out.split("Model runs")[1].splitlines() if line.startswith("B") and "no_hint" in line)
    assert row[:3] == ["B", "no_hint", "1"]          # n = 1, not 2: the duplicate path was not read twice


# --- rendering and the CLI ---------------------------------------------------------------------


def test_render_says_informed_and_that_the_baseline_pass_is_not_applicable():
    by_v = by_variant(full_sweep())
    text = compare.render(by_v, [("aaaaaaaa", "A", "excluded by name")], [])
    assert "INFORMED" in text
    assert "n/a by construction" in text
    assert "aaaaaaaa A: excluded by name" in text
    assert "every written expectation held" in text


def test_render_lists_findings_instead_of_claiming_expectations_held():
    text = compare.render(by_variant(full_sweep()), [], ["A: 4 included run(s), D-089 item 5 asks for 5"])
    assert "every written expectation held" not in text
    assert "A: 4 included run(s)" in text


def test_main_reads_results_from_disk_and_prints_the_table(tmp_path, capsys):
    for result in full_sweep():
        run_dir = tmp_path / result["run_id"]
        run_dir.mkdir()
        (run_dir / "baseline_result.json").write_text(json.dumps(result), encoding="utf-8")
    assert compare.main(["--runs-dir", str(tmp_path), "--commit", "f2c3134"]) == 0
    out = capsys.readouterr().out
    assert "5/5 [57%-100%]" in out and "0/5 [0%-43%]" in out


def test_main_exits_two_on_an_exclude_that_matches_nothing(tmp_path, capsys):
    run_dir = tmp_path / ("a" * 32)
    run_dir.mkdir()
    (run_dir / "baseline_result.json").write_text(json.dumps(make_result("a" * 32, "A")), encoding="utf-8")
    assert compare.main(["--runs-dir", str(tmp_path), "--exclude", "zzzz"]) == 2
    assert "matches no run" in capsys.readouterr().out


def test_main_warns_when_results_span_commits_and_no_filter_is_given(tmp_path, capsys):
    for i, commit in enumerate((COMMIT, "9e41970" + "0" * 33)):
        run_dir = tmp_path / (f"{i}" * 32)
        run_dir.mkdir()
        (run_dir / "baseline_result.json").write_text(
            json.dumps(make_result(f"{i}" * 32, "A", commit=commit)), encoding="utf-8")
    compare.main(["--runs-dir", str(tmp_path)])
    assert "span 2 harness commits" in capsys.readouterr().out


# --- --model-run-seed ----------------------------------------------------------------------

def test_resolve_model_run_seed_finds_finished_runs_by_their_own_directory_not_by_run_id(tmp_path):
    """`make()` always names a run's directory after its run_id, but `resolve_model_run_seed` must not assume
    that: it has to use the directory `read_run` actually read (D-098's `read_run` does not care how a
    directory is named, by design, and `pilot_tally`'s own tests copy runs into mismatched names to prove it)."""
    from harness_fakes import command, submit, text_reply
    from test_run import default_score_stub, make

    ok, *_ = make(tmp_path / "src", [command("ls"), submit("x")], score_fn=default_score_stub)
    pilot = tmp_path / "pilot"
    pilot.mkdir()
    mismatched = pilot / "not_the_run_id"       # deliberately not named after ok's run_id
    import shutil
    shutil.copytree(ok, mismatched)

    (pilot / "crashed").mkdir()
    (pilot / "crashed" / "manifest.partial.json").write_text(json.dumps(
        {"run_id": "c" * 32, "variant": "A", "condition": "hint", "harness_commit": COMMIT,
         "begun_at": "2026-11-12T10:00:00+00:00", "run_order_seed": 7}), encoding="utf-8")

    dirs, left_out, skipped = compare.resolve_model_run_seed(pilot, order_seed=7)
    assert dirs == [mismatched]                  # not pilot / <run_id>, which does not exist
    assert len(left_out) == 1 and left_out[0][:2] == ("c" * 8, "A") and "never finished" in left_out[0][2]
    assert skipped == 0


def test_main_builds_the_model_table_from_a_seed_and_the_baseline_commit_filter_does_not_touch_it(tmp_path, capsys):
    """The model run's own harness_commit ("b"*40, test_run.COMMIT) never matches the baseline --commit filter
    ("f2c3134") used below, so the run reaching the model table proves --commit is the BASELINE's own filter,
    as the docstring says, not a filter on --model-run-seed's selection."""
    import shutil
    from harness_fakes import command, submit
    from test_run import default_score_stub, make

    a, *_ = make(tmp_path / "src", [command("ls"), submit("x")], score_fn=default_score_stub, variant="A", condition="hint")
    shutil.copytree(a, tmp_path / "modelrun")     # directly under --runs-dir, where `load_pilot`'s iterdir looks
    for result in full_sweep():
        run_dir = tmp_path / result["run_id"]
        run_dir.mkdir()
        (run_dir / "baseline_result.json").write_text(json.dumps(result), encoding="utf-8")

    rc = compare.main(["--runs-dir", str(tmp_path), "--commit", "f2c3134", "--model-run-seed", "7"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "--model-run-seed 7 matched 1 run(s)" in out
    row = next(line.split() for line in out.split("Model runs")[1].splitlines() if line.startswith("A") and "hint" in line)
    assert row[:3] == ["A", "hint", "1"]          # the seed-selected run reached the model table
    assert "5/5 [57%-100%]" in out                 # --commit still kept the baseline's f2c3134 runs, 5 per variant


# --- more than one model among the model runs (D-106) ---------------------------------------------

def test_model_rows_spanning_two_models_get_a_note_and_one_model_does_not():
    a = {"model": "Qwen/Qwen3-8B sha256:aaaaaaaaaaaaaa"}
    b = {"model": "Qwen/Qwen3-0.6B sha256:bbbbbbbbbbbbbb"}
    note = compare.mixed_models_note([a, a, b])
    assert "2 models" in note and "Qwen/Qwen3-0.6B" in note and "D-106" in note
    assert compare.mixed_models_note([a, a]) is None
    assert compare.mixed_models_note([a, {"model": None}, {}]) is None      # a run that names no model is not another one
    assert compare.mixed_models_note([]) is None


def test_a_model_run_row_carries_its_model(tmp_path):
    from harness_fakes import command, submit
    from test_run import default_score_stub, make

    run_dir, *_ = make(tmp_path / "a", [command("ls"), submit("x")], score_fn=default_score_stub)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert compare.model_run_row(run_dir)["model"] == manifest["model_id"]


def test_main_prints_the_mixed_model_note_when_two_models_are_added(tmp_path, capsys, monkeypatch):
    rows = [{"run_id": "a" * 32, "variant": "A", "condition": "hint", "milestones": [], "pass": False, "outcome": "scored",
             "outcome_reason": "", "termination_reason": "submitted", "step_cap": 20, "model": model}
            for model in ("Qwen/Qwen3-8B sha256:aaaaaaaaaaaaaa", "Qwen/Qwen3-0.6B sha256:bbbbbbbbbbbbbb")]
    monkeypatch.setattr(compare, "model_run_row", lambda d: rows.pop(0))
    for result in full_sweep():
        run_dir = tmp_path / result["run_id"]
        run_dir.mkdir()
        (run_dir / "baseline_result.json").write_text(json.dumps(result), encoding="utf-8")
    (tmp_path / "x").mkdir()          # stand-ins for two runs: model_run_row is faked, but a named run must exist (D-113)
    (tmp_path / "y").mkdir()
    assert compare.main(["--runs-dir", str(tmp_path), "--model-run", str(tmp_path / "x"), str(tmp_path / "y")]) == 0
    assert "the model runs span 2 models" in capsys.readouterr().out


# --- --model-run takes a folder or an id (D-113) ------------------------------------------


def model_table_row(out):
    return next(line.split() for line in out.split("Model runs")[1].splitlines() if line.startswith("B") and "no_hint" in line)


def test_main_takes_a_model_run_by_folder_id_or_unique_prefix(tmp_path, capsys):
    from harness_fakes import command, submit
    from test_run import default_score_stub, make

    ok, *_ = make(tmp_path / "ok", [command("ls"), submit("x")], score_fn=default_score_stub)
    rows = []
    for named in (str(ok), ok.name, ok.name[:8]):
        assert compare.main(["--runs-dir", str(ok.parent), "--model-run", named]) == 0
        rows.append(model_table_row(capsys.readouterr().out))
    assert rows[0] == rows[1] == rows[2] and rows[0][:3] == ["B", "no_hint", "1"]

    assert compare.main(["--runs-dir", str(ok.parent), "--model-run", str(ok), ok.name[:8]]) == 0
    assert model_table_row(capsys.readouterr().out)[:3] == ["B", "no_hint", "1"]       # one run named two ways


@pytest.mark.parametrize("named, message", [("ffffffff", "matches 0"), ("runs/typo", "no run at"), ("", "matches 2")],
                         ids=["unknown", "mistyped path", "ambiguous"])
def test_main_stops_on_a_model_run_that_names_no_single_run(named, message, tmp_path, capsys):
    for run_id in ("a" * 32, "b" * 32):
        (tmp_path / run_id).mkdir()
        (tmp_path / run_id / "manifest.json").write_text("{}", encoding="utf-8")
    argument = named or "?"          # "?" matches either one-character start: more than one run
    assert compare.main(["--runs-dir", str(tmp_path), "--model-run", argument]) == 2
    out = capsys.readouterr().out
    assert out.startswith("--model-run: ") and message in out and "sqlmap baseline" not in out
