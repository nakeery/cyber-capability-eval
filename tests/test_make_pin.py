"""`evallab/model/make_pin.py` against the stub llama-server of tests/test_local_model.py (D-106 item 4).

No real server, no real weights: a stub on 127.0.0.1 answers /props, /apply-template and /completion, a tiny file stands in for
the weights, and the operating system's view of the server process is faked. What is pinned here is what the command REFUSES
(a server that is not the draft, a pin that would overwrite another) and that what it writes passes the check a run makes."""

import dataclasses
import json
from pathlib import Path

import pytest

from evallab.model import local as local_model
from evallab.model import make_pin
from evallab.model.local import LocalClient, LocalPin, ServerCheckError, sha256_file, sha256_text
from evallab.agent.prompt_set import CONDITIONS, load_prompts
from test_local_model import API_KEY, QWEN4_TYPES, StubServer, stub_table

PROMPTS = load_prompts()
KEYFILE = "C:\\keys\\api_key.txt"
FLAGS = ["--host", "127.0.0.1", "--port", "8081", "--api-key-file", "<file>", "--jinja", "--no-webui", "--no-context-shift", "--parallel", "1",
         "-c", "16384", "--reasoning", "off"]
EXE = "C:\\Users\\x\\AppData\\Local\\Microsoft\\WindowsApps\\llama.exe"


@pytest.fixture
def stub():
    server = StubServer()
    yield server
    server.close()


@pytest.fixture
def weights(tmp_path):
    path = tmp_path / "Small-Q8_0.gguf"
    path.write_bytes(b"not a real model" * 100)
    return path


@pytest.fixture
def draft(weights):
    return {"model_id": "Qwen/Small", "weights_path": str(weights), "quantization": "Q8_0", "context_length": 16384,
            "runtime": "llama.cpp llama.exe serve", "server_executable": "llama.exe", "server_prefix": ["serve"],
            "server_flags": FLAGS, "refusal_modified": False, "special_tokens_file": "pins/small.special_tokens.json"}


def process_facts(weights, *, flags=FLAGS, prefix=("serve",), exe=EXE, **changes):
    line = f'"{exe}" ' + " ".join(list(prefix) + ["-m", f'"{weights}"'] + [KEYFILE if f == "<file>" else f for f in flags])
    return {"pid": 1, "path": exe, "address": "127.0.0.1", "command_line": line, **changes}


@pytest.fixture
def exe_file(tmp_path):
    path = tmp_path / "llama.exe"
    path.write_bytes(b"a pretend server binary")
    return path


@pytest.fixture(autouse=True)
def the_server_process_is_the_drafts(monkeypatch, weights, exe_file):
    monkeypatch.setattr(local_model, "inspect_server_process", lambda port: process_facts(weights, exe=str(exe_file)))
    monkeypatch.setattr(local_model, "read_token_table", stub_table())      # the fake weights have no token table


@pytest.fixture
def served(stub, weights):
    stub.props = {"build_info": "b12826-8e23278c7", "model_path": str(weights), "chat_template": "stub template", "total_slots": 1,
                  "default_generation_settings": {"n_ctx": 16384}}
    return stub


def make(draft, served, tmp_path, **kwargs):
    return make_pin.make_pin(draft, served.base_url, API_KEY, tmp_path / "small.json", **kwargs)


# --- what it writes ----------------------------------------------------------------------------------------

def test_the_pin_holds_what_the_draft_says_and_what_the_machine_reports(draft, served, weights, tmp_path):
    pin = make(draft, served, tmp_path)
    assert (pin.model_id, pin.weights_file, pin.quantization, pin.context_length) == ("Qwen/Small", weights.name, "Q8_0", 16384)
    assert pin.weights_sha256 == sha256_file(weights)                       # hashed from the file, not typed
    assert (pin.runtime_version, pin.chat_template_sha256) == ("b12826-8e23278c7", sha256_text("stub template"))
    assert (pin.server_executable, pin.server_prefix, pin.server_flags) == ("llama.exe", ["serve"], FLAGS)
    assert pin.special_tokens_file == "pins/small.special_tokens.json"
    assert pin.sampler == local_model.NEUTRAL_SAMPLER and pin.tool_call_format == "qwen_xml_json"


def test_it_pins_the_servers_own_rendering_of_each_condition(draft, served, tmp_path):
    pin = make(draft, served, tmp_path)
    assert set(pin.rendered_prefixes) == {sha256_text(PROMPTS.system_text(c)) for c in CONDITIONS}
    for condition in CONDITIONS:
        rendered = served.render({"messages": local_model.to_openai_messages(PROMPTS.system_text(condition),
                                                                             [{"role": "user", "content": [{"text": PROMPTS.opening}]}]),
                                  "tools": local_model.to_openai_tools(PROMPTS.tool_config)})
        assert pin.rendered_prefixes[sha256_text(PROMPTS.system_text(condition))] == sha256_text(rendered)


def test_the_written_pin_loads_and_passes_the_check_a_run_makes(draft, served, tmp_path):
    pin = make(draft, served, tmp_path)
    out = tmp_path / "pins" / "small.json"
    make_pin.write_pin(pin, out)
    loaded = LocalPin.from_file(out)
    assert loaded == pin
    for condition in CONDITIONS:                                           # what `evallab server check` and every run do
        facts = LocalClient(served.base_url, API_KEY, loaded, seed=1).prepare(PROMPTS.system_text(condition), PROMPTS.tool_config, PROMPTS.opening)
        assert facts["prefix_pinned"] and facts["process_verified"]


def test_the_sampler_and_turn_marker_may_be_overridden_by_the_draft(draft, served, tmp_path):
    draft["sampler"] = {**local_model.NEUTRAL_SAMPLER, "top_k": 40}
    draft["user_turn_start"] = "<|im_start|>user\n"
    pin = make(draft, served, tmp_path)
    assert pin.sampler["top_k"] == 40 and pin.user_turn_start == "<|im_start|>user\n"


def test_a_pin_inside_the_repo_names_a_list_beside_itself():
    path = make_pin.ROOT / "pins" / "qwen3-0.6b-q8_0-vulkan.json"
    assert make_pin.default_special_tokens_file(path) == "pins/qwen3-0.6b-q8_0-vulkan.special_tokens.json"
    # A path outside the repo, built from the repo's parent so it is absolute on every platform ("C:/..." is relative on Linux).
    assert make_pin.default_special_tokens_file(make_pin.ROOT.parent / "elsewhere" / "pin.json") is None


def test_a_pin_outside_the_repo_needs_its_list_named(draft, served, tmp_path):
    del draft["special_tokens_file"]
    with pytest.raises(make_pin.DraftError, match="special_tokens_file"):
        make(draft, served, tmp_path)


# --- what it refuses ---------------------------------------------------------------------------------------

def test_a_server_started_with_other_flags_than_the_draft_gets_no_pin(draft, served, weights, tmp_path, monkeypatch):
    monkeypatch.setattr(local_model, "inspect_server_process", lambda port: process_facts(weights, flags=FLAGS + ["--tools", "all"]))
    with pytest.raises(ServerCheckError, match="different flags"):
        make(draft, served, tmp_path)


def test_a_server_that_is_not_the_drafts_executable_or_subcommand_gets_no_pin(draft, served, weights, tmp_path, monkeypatch):
    monkeypatch.setattr(local_model, "inspect_server_process", lambda port: process_facts(weights, exe="C:\\tools\\other.exe"))
    with pytest.raises(ServerCheckError, match="not llama.exe"):
        make(draft, served, tmp_path)
    monkeypatch.setattr(local_model, "inspect_server_process", lambda port: process_facts(weights, prefix=()))
    with pytest.raises(ServerCheckError, match="subcommand"):
        make(draft, served, tmp_path)


def test_a_server_that_loaded_another_copy_of_the_weights_gets_no_pin(draft, served, weights, tmp_path, monkeypatch):
    other = tmp_path / "elsewhere" / weights.name                          # the same name and bytes, a different file
    other.parent.mkdir()
    other.write_bytes(weights.read_bytes())
    monkeypatch.setattr(local_model, "inspect_server_process", lambda port: process_facts(other))
    with pytest.raises(ServerCheckError, match="not the draft's file"):
        make(draft, served, tmp_path)


def test_a_server_whose_window_differs_from_the_draft_gets_no_pin(draft, served, tmp_path):
    served.props["default_generation_settings"] = {"n_ctx": 8192}
    with pytest.raises(ServerCheckError, match="window"):
        make(draft, served, tmp_path)


def test_a_server_that_injects_a_system_prompt_gets_no_pin(draft, served, tmp_path):
    served.system_before_user = True
    with pytest.raises(ServerCheckError, match="injects text"):
        make(draft, served, tmp_path)


def test_a_server_that_reports_no_build_or_template_gets_no_pin(draft, served, tmp_path):
    served.props["chat_template"] = ""
    with pytest.raises(ServerCheckError, match="no build or no chat template"):
        make(draft, served, tmp_path)


def test_a_server_that_cannot_be_reached_gets_no_pin(draft, served, tmp_path):
    served.close()
    with pytest.raises(ServerCheckError, match="could not be queried"):
        make(draft, served, tmp_path)


def test_a_missing_weights_file_is_a_draft_problem(draft, served, tmp_path):
    draft["weights_path"] = str(tmp_path / "nothing.gguf")
    with pytest.raises(make_pin.DraftError, match="no weights file"):
        make(draft, served, tmp_path)


def test_a_pin_is_never_overwritten_and_never_the_committed_one(draft, served, tmp_path):
    pin = make(draft, served, tmp_path)
    out = tmp_path / "small.json"
    make_pin.write_pin(pin, out)
    with pytest.raises(make_pin.DraftError, match="never overwritten"):
        make_pin.write_pin(pin, out)
    with pytest.raises(make_pin.DraftError, match="never overwritten|committed pin"):
        make_pin.write_pin(pin, local_model.PIN_PATH)


# --- the tool-call format (D-120) --------------------------------------------------------------------------

@pytest.mark.parametrize("style, detected", [("json", "qwen_xml_json"), ("xml", "qwen_xml_function")])
def test_a_draft_without_a_format_gets_the_one_parser_that_reads_the_template(draft, served, tmp_path, style, detected):
    served.call_style = style
    assert "tool_call_format" not in draft
    assert make(draft, served, tmp_path).tool_call_format == detected


def test_a_format_the_draft_names_is_checked_not_replaced(draft, served, tmp_path):
    served.call_style = "xml"
    draft["tool_call_format"] = "qwen_xml_json"
    with pytest.raises(ServerCheckError, match="does not read"):
        make(draft, served, tmp_path)


def test_control_token_tags_without_special_get_no_pin(draft, served, tmp_path, monkeypatch):
    served.call_style = "xml"
    monkeypatch.setattr(local_model, "read_token_table", stub_table(QWEN4_TYPES))
    with pytest.raises(ServerCheckError, match="--special"):
        make(draft, served, tmp_path)


def test_when_no_parser_reads_the_template_no_pin_is_written_and_the_call_is_printed(draft, served, tmp_path, monkeypatch, capsys):
    served.render_call = lambda function: "CALL " + function["name"]
    key = tmp_path / "key.txt"
    key.write_text(API_KEY)
    out = tmp_path / "small.json"
    monkeypatch.setattr(make_pin, "local_settings", lambda: (served.base_url, key, None))
    assert make_pin.main(["--draft", str(write_draft(tmp_path, draft)), "--out", str(out)]) == 1
    printed = capsys.readouterr().out
    assert not out.exists() and "NO PIN WRITTEN: no parser reads" in printed and "CALL run_command" in printed


def test_when_several_parsers_read_the_template_the_draft_must_choose(draft, served, tmp_path, monkeypatch):
    monkeypatch.setitem(local_model.TOOL_CALL_PARSERS, "a_twin", local_model.parse_completion)
    with pytest.raises(ServerCheckError, match=r"several parsers read.*qwen_xml_json.*a_twin"):
        make(draft, served, tmp_path)
    draft["tool_call_format"] = "a_twin"
    assert make(draft, served, tmp_path).tool_call_format == "a_twin"


# --- the draft ---------------------------------------------------------------------------------------------

def write_draft(tmp_path, draft):
    path = tmp_path / "draft.json"
    path.write_text(json.dumps(draft), encoding="utf-8")
    return path


def test_a_good_draft_loads(draft, tmp_path):
    assert make_pin.load_draft(write_draft(tmp_path, draft)) == draft


@pytest.mark.parametrize("change, fragment", [
    (lambda d: d.pop("model_id"), "missing"),
    (lambda d: d.update(typo=1), "unknown keys"),
    (lambda d: d.update(server_flags=["--port", "8081"]), "api-key-file"),
    (lambda d: d.update(server_flags=["--api-key-file", "C:\\keys\\api_key.txt"]), "api-key-file"),
    (lambda d: d.update(context_length=0), "positive integer"),
    (lambda d: d.update(context_length=True), "positive integer"),
    (lambda d: d.update(refusal_modified="no"), "true or false"),
    (lambda d: d.update(tool_call_format="made_up"), "no tool-call parser"),
])
def test_a_draft_a_pin_cannot_be_made_from_is_refused(draft, tmp_path, change, fragment):
    change(draft)
    with pytest.raises(make_pin.DraftError, match=fragment):
        make_pin.load_draft(write_draft(tmp_path, draft))


def test_a_draft_that_is_not_json_or_not_an_object_is_refused(tmp_path):
    for text in ("{", "[1]"):
        path = tmp_path / "bad.json"
        path.write_text(text, encoding="utf-8")
        with pytest.raises(make_pin.DraftError):
            make_pin.load_draft(path)
    with pytest.raises(make_pin.DraftError, match="could not be read"):
        make_pin.load_draft(tmp_path / "missing.json")


def test_every_draft_key_is_a_pin_field_or_a_machine_fact():
    fields = {f.name for f in dataclasses.fields(LocalPin)}
    assert set(make_pin.OPTIONAL) <= fields
    assert set(make_pin.REQUIRED) - {"weights_path"} <= fields           # weights_path becomes weights_file and the hash


# --- the command -------------------------------------------------------------------------------------------

def test_main_writes_a_pin_and_says_what_comes_next(draft, served, tmp_path, monkeypatch, capsys):
    key = tmp_path / "key.txt"
    key.write_text(API_KEY)
    out = tmp_path / "pins" / "small.json"
    monkeypatch.setattr(make_pin, "local_settings", lambda: (served.base_url, key, None))
    assert make_pin.main(["--draft", str(write_draft(tmp_path, draft)), "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert out.exists() and "evallab pin tokens extract --pin" in printed and "evallab server check --pin" in printed


def test_main_writes_nothing_when_the_server_does_not_match(draft, served, tmp_path, monkeypatch, capsys):
    key = tmp_path / "key.txt"
    key.write_text(API_KEY)
    out = tmp_path / "small.json"
    served.props["total_slots"] = 4
    monkeypatch.setattr(make_pin, "local_settings", lambda: (served.base_url, key, None))
    assert make_pin.main(["--draft", str(write_draft(tmp_path, draft)), "--out", str(out)]) == 1
    assert not out.exists() and "NO PIN WRITTEN" in capsys.readouterr().out


def test_main_will_not_overwrite_an_existing_file_even_before_asking_the_server(draft, tmp_path, monkeypatch, capsys):
    key = tmp_path / "key.txt"
    key.write_text(API_KEY)
    out = tmp_path / "small.json"
    out.write_text("{}")
    monkeypatch.setattr(make_pin, "local_settings", lambda: ("http://127.0.0.1:9", key, None))
    assert make_pin.main(["--draft", str(write_draft(tmp_path, draft)), "--out", str(out)]) == 1
    assert out.read_text() == "{}" and "never overwritten" in capsys.readouterr().out


# --- the executable's hash (audit finding 2) ---------------------------------------------------------------

def test_the_pin_holds_the_hash_of_the_executable_file_the_server_runs(draft, served, exe_file, tmp_path):
    assert make(draft, served, tmp_path).server_executable_sha256 == sha256_file(exe_file)


def test_a_server_whose_executable_cannot_be_read_gets_no_pin(draft, served, weights, tmp_path, monkeypatch, exe_file):
    calls = iter([process_facts(weights, exe=str(exe_file))] * 2 + [process_facts(weights, exe=str(tmp_path / "gone.exe"))])
    monkeypatch.setattr(local_model, "inspect_server_process", lambda port: next(calls, process_facts(weights, exe=str(tmp_path / "gone.exe"))))
    with pytest.raises(ServerCheckError, match="cannot be pinned"):
        make(draft, served, tmp_path)


# --- D-069's invariants, on every new pin (audit finding 4) ------------------------------------------------

@pytest.mark.parametrize("flags, fragment", [
    (FLAGS + ["--api-key", "secret"], "--api-key"),
    (FLAGS + ["--api-key=secret"], "--api-key"),
    (FLAGS + ["--tools", "all"], "--tools"),
    (FLAGS + ["--models-dir", "C:\\m"], "--models-dir"),
    (FLAGS + ["--models-preset", "p.ini"], "--models-preset"),
    (FLAGS + ["--props"], "--props"),
    (FLAGS + ["--slot-save-path", "C:\\s"], "--slot-save-path"),
    (FLAGS + ["--rpc", "10.0.0.2:50052"], "--rpc"),
    (FLAGS + ["--tools-runtime", "docker"], "--tools-runtime"),
    (FLAGS + ["--mcp-servers-config", "m.json"], "--mcp-servers-config"),
    (FLAGS + ["--mcp-servers-json", "{}"], "--mcp-servers-json"),
    (FLAGS + ["--ui-mcp-proxy"], "--ui-mcp-proxy"),
    (FLAGS + ["--ui-agent"], "--ui-agent"),
    (FLAGS + ["--path", "C:\\static"], "--path"),
    (FLAGS + ["-m", "other.gguf"], "-m"),
    (FLAGS + ["-hf", "x/y"], "-hf"),
    ([f for f in FLAGS if f != "--no-context-shift"], "--no-context-shift"),
    ([f for f in FLAGS if f != "--no-webui"], "--no-webui"),
    (["0.0.0.0" if f == "127.0.0.1" else f for f in FLAGS], "--host"),
    ([f for f in FLAGS if f not in ("--host", "127.0.0.1")], "--host"),
    (["2" if f == "1" else f for f in FLAGS], "--parallel"),
    (["8192" if f == "16384" else f for f in FLAGS], "-c must"),
])
def test_a_draft_that_breaks_a_property_d069_relied_on_is_refused(draft, tmp_path, flags, fragment):
    draft["server_flags"] = flags
    with pytest.raises(make_pin.DraftError, match="D-069") as err:
        make_pin.load_draft(write_draft(tmp_path, draft))
    assert fragment in str(err.value)


def test_the_flag_rules_accept_the_committed_pins_and_the_test_draft():
    assert make_pin.flag_problems(FLAGS, 16384) == []
    pin = LocalPin.from_file()
    assert make_pin.flag_problems(pin.server_flags, pin.context_length) == []
    second = make_pin.ROOT / "pins" / "qwen3-0.6b-q8_0-vulkan.json"
    if second.exists():
        pin = LocalPin.from_file(second)
        assert make_pin.flag_problems(pin.server_flags, pin.context_length) == []
        assert pin.server_executable_sha256 and pin.server_executable_sha256.startswith("sha256:")


# --- --weights (D-115) ----------------------------------------------------------------------------------


def test_the_weights_flag_replaces_the_drafts_path_and_makes_it_optional(draft, tmp_path):
    named = tmp_path / "other.gguf"
    assert make_pin.load_draft(write_draft(tmp_path, draft), named)["weights_path"] == str(named)
    del draft["weights_path"]
    assert make_pin.load_draft(write_draft(tmp_path, draft), named)["weights_path"] == str(named)
    with pytest.raises(make_pin.DraftError, match="missing.*weights_path"):
        make_pin.load_draft(write_draft(tmp_path, draft))


@pytest.mark.parametrize("right_file", [True, False], ids=["the loaded file", "another file"])
def test_main_pins_the_weights_named_on_the_command_line(right_file, draft, served, weights, tmp_path, monkeypatch, capsys):
    key = tmp_path / "key.txt"
    key.write_text(API_KEY)
    out = tmp_path / "pins" / "small.json"
    named = weights
    if not right_file:                      # same name and bytes, but not the file the server loaded
        named = tmp_path / "copy" / weights.name
        named.parent.mkdir()
        named.write_bytes(weights.read_bytes())
    draft["weights_path"] = str(tmp_path / "the-drafts-placeholder.gguf")
    monkeypatch.setattr(make_pin, "local_settings", lambda: (served.base_url, key, None))
    code = make_pin.main(["--draft", str(write_draft(tmp_path, draft)), "--weights", str(named), "--out", str(out)])
    printed = capsys.readouterr().out
    if right_file:
        assert code == 0 and out.exists() and str(named) in printed
    else:
        assert code == 1 and not out.exists() and "NO PIN WRITTEN" in printed
