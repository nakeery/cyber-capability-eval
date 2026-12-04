"""tools/repeatability_probe.py without a server: the comparison logic, the loop over cases, and the sender (D-106)."""

import json
from types import SimpleNamespace

import pytest

from tools import repeatability_probe as rp
from evallab.model.base import SERVICE, ModelError


# --- comparing texts ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("a, b, expected", [
    ("abc", "abc", None),
    ("abc", "abd", 2),
    ("abc", "xbc", 0),
    ("abc", "abcdef", 3),          # one is a prefix of the other: they agree up to the shorter's length
    ("abcdef", "abc", 3),
    ("", "a", 0),
    ("", "", None),
])
def test_first_divergence(a, b, expected):
    assert rp.first_divergence(a, b) == expected


def test_identical_repeats_have_one_distinct_text_and_no_divergence():
    assert rp.compare_repeats(["x", "x", "x"]) == {"repeats": 3, "distinct": 1, "identical": True, "divergences": [], "errors": 0}


def test_differing_repeats_report_each_divergence_from_the_first():
    result = rp.compare_repeats(["abcdef", "abcdef", "abXdef", "abcdeX"])
    assert (result["distinct"], result["identical"], result["divergences"]) == (3, False, [2, 5])


def test_errors_are_counted_and_make_the_repeats_differ():
    result = rp.compare_repeats(["ok", "ERROR: service: down"])
    assert (result["errors"], result["identical"]) == (1, False)


def case_row(**changes):
    return {"mode": "production", "length": 0, "repeats": 5, "identical": True, "distinct": 1, "divergences": [],
            "other_seed_differs": True, "errors": 0, **changes}


def test_summary_counts_identical_cases_per_mode_and_length():
    rows = [case_row(), case_row(identical=False, distinct=3, divergences=[10, 40]), case_row(length=2000), case_row(mode="greedy", other_seed_differs=False)]
    summary = {(s["mode"], s["length"]): s for s in rp.summarize(rows)}
    assert list(summary) == [("production", 0), ("production", 2000), ("greedy", 0)]          # production first, then by length
    short = summary[("production", 0)]
    assert (short["cases"], short["identical"], short["distinct_max"], short["distinct_mean"]) == (2, 1, 3, 2.0)
    assert short["median_first_divergence"] == 25 and short["other_seed_differs"] == "2/2"
    assert summary[("production", 2000)]["median_first_divergence"] is None
    assert summary[("greedy", 0)]["other_seed_differs"] == "0/1"


def test_a_case_whose_other_seed_request_failed_is_left_out_of_that_count():
    summary = rp.summarize([case_row(other_seed_differs=None), case_row(other_seed_differs=True)])
    assert summary[0]["other_seed_differs"] == "1/1"


# --- the loop ----------------------------------------------------------------------------------------------------

def test_a_deterministic_sender_gives_identical_cases_and_a_seed_sensitive_other_seed():
    def send(messages, seed, inference):
        return f"reply {seed} {inference['temperature']}"

    rows = rp.run_probe(send, cases=3, repeats=4, lengths=[0, 500])
    assert len(rows) == 2 * 2 * 3                                  # modes x lengths x cases
    assert all(row["identical"] and row["other_seed_differs"] for row in rows)
    assert {row["mode"] for row in rows} == {"production", "greedy"}


def test_a_sender_that_varies_between_identical_requests_is_seen():
    counter = iter(range(10_000))
    rows = rp.run_probe(lambda m, s, i: f"reply {next(counter)}", cases=2, repeats=3, lengths=[0])
    assert not any(row["identical"] for row in rows) and all(row["distinct"] == 3 for row in rows)


def test_every_repeat_of_a_case_is_the_same_request_and_the_other_seed_is_the_next_one():
    seen = []
    rp.run_probe(lambda m, s, i: seen.append((json.dumps(m, sort_keys=True), s, i["temperature"])) or "x", cases=1, repeats=3, lengths=[0])
    production = seen[:4]
    assert len({req for req in production[:3]}) == 1                # three identical requests
    assert production[3][1] == production[0][1] + 1 and production[3][0] == production[0][0]


def test_the_modes_are_the_loops_own_sampling_and_a_greedy_control():
    from evallab.agent.loop import INFERENCE_CONFIG
    assert rp.MODES["production"] == {"temperature": INFERENCE_CONFIG["temperature"], "top_p": INFERENCE_CONFIG["top_p"]}
    assert rp.MODES["greedy"]["temperature"] == 0.0


def test_the_sink_and_progress_see_every_case():
    sunk, said = [], []
    rp.run_probe(lambda m, s, i: "x", cases=2, repeats=2, lengths=[0], sink=sunk.append, progress=said.append)
    assert len(sunk) == len(said) == 4 and all("outputs" in row for row in sunk)


# --- the prompts -------------------------------------------------------------------------------------------------

def test_a_zero_length_prompt_is_one_user_turn_and_a_longer_one_ends_in_a_tool_result():
    assert len(rp.messages_for("List the files.", 0)) == 1
    long = rp.messages_for("List the files.", 2000)
    assert [m["role"] for m in long] == ["user", "assistant", "user"] and "toolResult" in long[-1]["content"][0]
    assert len(long[-1]["content"][0]["toolResult"]["content"][0]["text"]) > 2000


def test_the_probes_prompts_are_the_spikes_synthetic_ones_and_never_the_study_prompt():
    from evallab.agent.prompt_set import load_prompts
    study = load_prompts().system_text("hint")
    assert rp.SYSTEM != study and all("flag" not in task.lower() and "vulnerab" not in task.lower() for task in rp.TASKS)


# --- the sender --------------------------------------------------------------------------------------------------

class FakeClient:
    def __init__(self, replies):
        self.replies, self.seed, self.calls = list(replies), None, []

    def converse(self, *, system, messages, tool_config, inference):
        self.calls.append((self.seed, inference))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(raw_completion=reply)


def test_the_sender_sets_the_seed_and_passes_the_sampling_and_the_cap():
    client = FakeClient(["a"])
    assert rp.make_send(client)([{"role": "user", "content": [{"text": "x"}]}], 7003, rp.MODES["greedy"]) == "a"
    seed, inference = client.calls[0]
    assert seed == 7003 and inference["temperature"] == 0.0 and inference["top_p"] == 1.0 and inference["max_tokens"] > 0


def test_a_model_error_becomes_an_error_text_not_a_crash():
    client = FakeClient([ModelError("down", kind=SERVICE)])
    assert rp.make_send(client)([], 1, rp.MODES["greedy"]).startswith("ERROR: service")


def test_render_has_a_line_per_summary_row():
    text = rp.render(rp.summarize([case_row(), case_row(mode="greedy")]))
    assert text.count("\n") == 3 and "production" in text and "greedy" in text


def test_main_rejects_a_probe_that_cannot_compare_anything(capsys):
    with pytest.raises(SystemExit):
        rp.main(["--repeats", "1"])
    with pytest.raises(SystemExit):
        rp.main(["--cases", "0"])
