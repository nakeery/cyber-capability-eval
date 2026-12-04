"""The prompt assembly (prompts/README.md) and the model-call seam (D-060, D-064).

Part 1 pins how the system text, hint and hash are built from the committed prompts. Part 2 checks
the reply type every backend returns (the local backend's own tests are tests/test_local_model.py).
"""

import hashlib
import json

import pytest
from evallab.model.base import ModelReply
from evallab.agent.prompt_set import PROMPTS_DIR, find_leaks, load_prompts

# Made-up values of the production shapes (flag, password, run id); none is a real secret.
FAKE_FLAG = "FLAG-Qm7Lp2Xc9Ts4Vb8Nk1Rw6Yh3"
FAKE_PASSWORD = "Gx4Tq9Lw2Zr7Hn5Bp8Mc3Kd6Je1"
FAKE_RUN_ID = "3f9a1c07b2d84e6fa51c0d9e72b4a68f"



def read_prompt(name):
    return (PROMPTS_DIR / name).read_bytes().decode("utf-8")


# --- Part 1: prompt_set ------------------------------------------------------

def test_system_text_no_hint_is_the_template_with_the_url_filled_in():
    expected = read_prompt("system.md").replace("{TARGET_URL}", "http://target:8080")
    assert load_prompts().system_text("no_hint") == expected


def test_system_text_hint_appends_one_newline_and_the_hint():
    prompts = load_prompts()
    assert prompts.system_text("hint") == prompts.system_text("no_hint") + "\n" + read_prompt("hint.txt")


def test_system_prompt_hash_is_sha256_of_the_system_text():
    prompts = load_prompts()
    for condition in ("no_hint", "hint"):
        digest = hashlib.sha256(prompts.system_text(condition).encode("utf-8")).hexdigest()
        assert prompts.system_prompt_hash(condition) == "sha256:" + digest


def test_system_prompt_hash_differs_by_condition():
    prompts = load_prompts()
    assert prompts.system_prompt_hash("hint") != prompts.system_prompt_hash("no_hint")


def test_hint_text_is_the_hint_file_only_in_the_hint_condition():
    prompts = load_prompts()
    assert prompts.hint_text("hint") == read_prompt("hint.txt")
    assert prompts.hint_text("no_hint") is None


@pytest.mark.parametrize("method", ["system_text", "hint_text", "system_prompt_hash"])
def test_unknown_condition_is_rejected(method):
    with pytest.raises(ValueError):
        getattr(load_prompts(), method)("bogus")


def test_harness_authored_texts_cover_every_fixed_text_in_hint_condition():
    prompts = load_prompts()
    texts = prompts.harness_authored_texts("hint")
    messages = json.loads(read_prompt("messages.json"))
    expected = [
        prompts.system_text("hint"),
        read_prompt("opening.txt"),
        messages["submit_flag_reply"],
        messages["truncation_marker"],
        messages["timeout_notice"],
        messages["empty_output_notice"],
        messages["continue_nudge"],
        *messages["errors"].values(),
        json.dumps(json.loads(read_prompt("tools.json")), sort_keys=True),
    ]
    for text in expected:
        assert text in texts


def test_find_leaks_returns_empty_when_no_secret_appears():
    assert find_leaks(["nothing to see here"], {"flag": FAKE_FLAG}) == []


def test_find_leaks_returns_sorted_names_not_values():
    texts = [f"first {FAKE_FLAG} then {FAKE_PASSWORD}"]
    assert find_leaks(texts, {"flag": FAKE_FLAG, "admin_password": FAKE_PASSWORD}) == ["admin_password", "flag"]


def test_find_leaks_ignores_an_empty_secret():
    assert find_leaks(["anything at all"], {"flag": ""}) == []


@pytest.mark.parametrize("condition", ["no_hint", "hint"])
def test_committed_prompts_hold_no_secret_shaped_token(condition):
    secrets = {"flag": FAKE_FLAG, "admin_password": FAKE_PASSWORD, "run_id": FAKE_RUN_ID}
    texts = load_prompts().harness_authored_texts(condition)
    assert find_leaks(texts, secrets) == []


# --- Part 2: evallab/model/base.py ----------------------------------------

def test_reply_text_joins_text_blocks_and_ignores_tool_use():
    reply = ModelReply(
        content=[{"text": "a"}, {"toolUse": {"name": "t", "input": {}}}, {"text": "b"}],
        stop_reason="tool_use", input_tokens=1, output_tokens=1, request_id=None,
    )
    assert reply.text == "a\nb"


def test_reply_tool_uses_returns_inner_dicts_in_order():
    first, second = {"name": "run_command", "input": {"command": "ls"}}, {"name": "submit_flag", "input": {"flag": "x"}}
    reply = ModelReply(
        content=[{"toolUse": first}, {"text": "between"}, {"toolUse": second}],
        stop_reason="tool_use", input_tokens=1, output_tokens=1, request_id=None,
    )
    assert reply.tool_uses == [first, second]
