"""A locally served open-weight model behind the model-call seam (D-060, D-067).

The runtime is llama.cpp's `llama-server`, and the route is deliberately the transparent one:

    1. `POST /apply-template`   the runtime renders the conversation with the model's OWN chat template
                                (the exact prompt, so the leak scan and the rendered-prefix hash see what the
                                model sees);
    2. `POST /completion`       the raw text comes back, with no grammar, no repair and no tool-call parsing;
    3. this module parses tool calls itself, strictly, the way the loop treats Bedrock's (D-063).

Before a run, the model's own template also renders a sample call of each tool, and the pin's parser must read it
back (D-120): a model whose way of writing calls the harness cannot read is refused instead of ending each run with
no command executed.

`/v1/chat/completions` would be easier, but with `--jinja` the runtime constrains and parses tool calls
for the model. That would make the model look more reliable here than on Bedrock, and it would hide the raw
text D-060 requires every step to keep. The server's DEFAULT sampler also differs from Converse (it adds
top_k 40 and min_p 0.05 and defaults to temperature 0.8), so every sampler field is set explicitly from the
pin. Verified against build b12478 on 2026-11-17: `/completion` on the rendered prompt reports the same prompt
token count as the chat endpoint.

Containment: the client refuses any URL that is not loopback, and the lab network has no route to the host at
all (D-066), so the agent can never reach this server. The API key is read from a file outside the repo.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import socket
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from urllib.parse import urlparse

from evallab.model.base import REQUEST_REJECTED, SERVICE, ModelError, ModelReply
from evallab.model.gguf_tokens import CONTROL, read_token_table
from evallab.paths import ROOT

PIN_PATH = ROOT / "pins" / "local_pin.json"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
LOOPBACK_ADDRESSES = {"127.0.0.1", "::1"}
ZERO_HASH = "sha256:" + "0" * 64     # "not available" in a manifest field that must hold a hash
CALL_TIMEOUT_S = 300                  # a 21K-token prefill takes about 16 s and a full reply about 25 s: this is generous
# An opener that ignores HTTP(S)_PROXY and the Windows proxy settings: the bearer key and every prompt go to the
# loopback address directly, never through whatever proxy the machine is configured with (D-069).
NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
TOOL_CALL = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)
# The XML way of writing a call (Qwen4): `<function=NAME>`, then one `<parameter=KEY>` block per argument. The one newline
# after the opening tag and the one before the closing tag are the format's; everything between them is the value.
FUNCTION_CALL = re.compile(r"<function=([^<>\n]+)>(.*)</function>", re.DOTALL)
PARAMETER = re.compile(r"\s*<parameter=([^<>\n]+)>\n(.*?)\n</parameter>", re.DOTALL)
XML_FORMAT_TAGS = ("<tool_call>", "</tool_call>", "<function=", "</function>", "<parameter=", "</parameter>")
SPECIAL_FLAGS = ("--special", "-sp")    # llama.cpp: put control tokens in the completion's text

# Sampler fields every request carries, so nothing is left to the server's defaults. These match what
# Converse applies (temperature and top-p only) by switching the server's extras off. A pin may override.
NEUTRAL_SAMPLER = {"top_k": 0, "min_p": 0.0, "typical_p": 1.0, "repeat_penalty": 1.0, "presence_penalty": 0.0,
                   "frequency_penalty": 0.0, "mirostat": 0, "dry_multiplier": 0.0, "xtc_probability": 0.0,
                   # Off (D-069): a reused prompt cache makes one request's numbers depend on earlier ones, so a seed would
                   # no longer mean the same thing in every run, and the previous run's tool results (which can hold the
                   # flag) would stay in a reusable cache. It costs a full prefill per step.
                   "cache_prompt": False}


# .env (LOCAL_LLM_URL, LOCAL_LLM_KEY_FILE, LOCAL_LLM_PIN) overrides these. The key file is in the user's home, never in
# the checkout, and `evallab server start` creates it on first use (D-110).
DEFAULT_URL = "http://127.0.0.1:8081"
DEFAULT_KEY_FILE = Path.home() / ".evallab" / "api_key.txt"


def env_path(value: str) -> Path:
    """A path written in .env: a relative one is relative to the checkout, whichever folder the command runs from."""
    path = Path(value)
    return path if path.is_absolute() or PureWindowsPath(value).is_absolute() else ROOT / path


def local_settings(env: dict | None = None) -> tuple[str, Path, Path | None]:
    """(server URL, key file, pin file or None for the committed one). `env` defaults to .env over .env.example."""
    if env is None:
        from evallab.env import load_env
        env = {**load_env(ROOT / ".env.example"), **load_env(ROOT / ".env")}
    key_file, pin_file = env.get("LOCAL_LLM_KEY_FILE"), env.get("LOCAL_LLM_PIN")
    return (env.get("LOCAL_LLM_URL", DEFAULT_URL), env_path(key_file) if key_file else DEFAULT_KEY_FILE,
            env_path(pin_file) if pin_file else None)


def describe_pin(configured: Path | None, typed: Path | None = None) -> str:
    """The line a check prints first (D-116): which pin it compares the server with, and what chose it. `configured` is
    local_settings' pin (LOCAL_LLM_PIN in .env); `typed` is a --pin option."""
    path, source = (typed, "--pin") if typed else (configured, "LOCAL_LLM_PIN in .env") if configured else         (PIN_PATH, "the default, as LOCAL_LLM_PIN is not set")
    full = Path(path).resolve()
    shown = full.relative_to(ROOT).as_posix() if full.is_relative_to(ROOT) else str(full)
    return f"pin: {shown}  (from {source})"


class ServerCheckError(Exception):
    """The local server is not what the pin says it is, or cannot be reached: the run cannot start."""


@dataclass(frozen=True)
class LocalPin:
    """Everything that can change what the local model does, pinned (D-060). Written once, after the spike."""

    model_id: str                 # the model's published name
    weights_file: str             # file name the server must report for the weights
    weights_sha256: str           # "sha256:..." of that file
    quantization: str
    context_length: int           # the window the server is started with (-c), per slot
    tool_call_format: str         # how this model writes tool calls: a key of TOOL_CALL_PARSERS (D-120)
    runtime: str
    runtime_version: str          # must equal the server's reported build_info
    chat_template_sha256: str     # "sha256:..." of the template text the server reports
    refusal_modified: bool
    sampler: dict = field(default_factory=lambda: dict(NEUTRAL_SAMPLER))
    # How this model's template opens a user turn. A bare user message must render starting with exactly this, or the
    # runtime has put text in front of it (a default system prompt). It is the template's, so it is the pin's.
    user_turn_start: str = "<|im_start|>user\n"
    # How the server was started. Documentation for whoever restarts it: the client cannot read these back, and
    # the ones that change what the model sees show up in the rendered-prefix hash (reasoning) or the checked
    # window and slot count (-c, --parallel).
    server_flags: list = field(default_factory=list)
    # The rendered request prefix (system text + tools + opening message, as the runtime renders it), pinned per system
    # text: {sha256 of the system text: sha256 of the rendering}. This is the check that catches a server restarted with
    # different flags (thinking mode, a different template) or a changed prompt, none of which the other checks can see.
    # None means unpinned; the committed pin always has it (tests/test_local_model.py).
    rendered_prefixes: dict | None = None
    # The server PROCESS this pin expects (D-106): its executable's file name and the subcommand words that come right after
    # it (`llama.exe serve ...`; the original `llama-server.exe` has none). `server_flags` follow the prefix, as before.
    server_executable: str = "llama-server.exe"
    server_prefix: list = field(default_factory=list)
    # This model's special-token list (D-106), a path relative to the repo root: a different model has a different list.
    special_tokens_file: str = "pins/special_tokens.json"
    # SHA-256 of the server's executable FILE (D-106 audit finding 2). The process's name alone says little: another
    # `llama.exe` earlier on PATH would carry the same name and report any build it likes. None means not pinned (the 8B pin,
    # made before this field); a pin made by make_pin.py always has it.
    server_executable_sha256: str | None = None

    @staticmethod
    def from_file(path: Path = PIN_PATH) -> "LocalPin":
        data = json.loads(path.read_text(encoding="utf-8"))
        return LocalPin(**data)


def sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- Converse shape <-> OpenAI shape (what /apply-template accepts) -----------------------------

def to_openai_tools(tool_config: dict) -> list[dict]:
    return [{"type": "function", "function": {"name": t["toolSpec"]["name"], "description": t["toolSpec"]["description"],
                                              "parameters": t["toolSpec"]["inputSchema"]["json"]}}
            for t in tool_config["tools"]]


def to_openai_messages(system: str, messages: list[dict]) -> list[dict]:
    """The conversation as the runtime's template wants it. Tool arguments go as a JSON string, the OpenAI
    shape; an argument value that is not an object (a malformed call kept in the history) is passed through
    as given, never repaired."""
    out: list[dict] = [{"role": "system", "content": system}]
    for message in messages:
        blocks = message["content"]
        if message["role"] == "assistant":
            text = "\n".join(b["text"] for b in blocks if "text" in b)
            calls = [b["toolUse"] for b in blocks if "toolUse" in b]
            entry: dict = {"role": "assistant", "content": text}
            if calls:
                entry["tool_calls"] = [{"id": c["toolUseId"], "type": "function", "function": {
                    "name": c["name"], "arguments": c["input"] if isinstance(c["input"], str) else json.dumps(c["input"])}}
                    for c in calls]
            out.append(entry)
            continue
        texts = []
        for block in blocks:
            if "toolResult" in block:
                result = block["toolResult"]
                out.append({"role": "tool", "tool_call_id": result["toolUseId"],
                            "content": "\n".join(part["text"] for part in result["content"] if "text" in part)})
            elif "text" in block:
                texts.append(block["text"])
        if texts:
            out.append({"role": "user", "content": "\n".join(texts)})
    return out


# --- the strict parsers for how Qwen-family models write a tool call -----------------------------

def _parse_tool_calls(raw: str, stop_type: str, make_id, read_call, unmatched_tags: tuple, outside_tags: tuple) -> tuple[list[dict], str]:
    """(Converse content blocks, Converse stop reason) for text whose calls sit between <tool_call> tags.

    `read_call` turns the text between a pair of tags into (name, arguments), or None when it cannot be read. A format
    tag in `unmatched_tags` with no complete call, or in `outside_tags` beside one, makes the turn malformed."""
    if stop_type == "limit":
        return ([{"text": raw}] if raw else []), "max_tokens"
    if stop_type != "eos":
        return ([{"text": raw}] if raw else []), "malformed_model_output"
    matches = list(TOOL_CALL.finditer(raw))
    if not matches:
        if any(tag in raw for tag in unmatched_tags):    # an opening tag that never closed
            return [{"text": raw}], "malformed_tool_use"
        return ([{"text": raw}] if raw.strip() else []), "end_turn"
    calls: list[dict] = []
    for match in matches:
        call = read_call(match.group(1))
        if call is None:
            return [{"text": raw}], "malformed_tool_use"
        calls.append({"toolUse": {"toolUseId": make_id(), "name": call[0], "input": call[1]}})
    outside = TOOL_CALL.sub("", raw)
    if any(tag in outside for tag in outside_tags):      # a good call, then a broken or stray tag
        return [{"text": raw}], "malformed_tool_use"
    outside = outside.strip()
    return ([{"text": outside}] if outside else []) + calls, "tool_use"


def _read_json_call(body: str) -> tuple | None:
    try:
        call = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(call, dict) or not isinstance(call.get("name"), str) or "arguments" not in call:
        return None
    return call["name"], call["arguments"]


def _read_function_call(body: str) -> tuple | None:
    function = FUNCTION_CALL.fullmatch(body)
    if function is None:
        return None
    name, inner = function.groups()
    arguments: dict[str, str] = {}
    position = 0
    while parameter := PARAMETER.match(inner, position):
        key, value = parameter.groups()
        # A repeated key, or a value holding the format's own parameter tags, has more than one reading.
        if key in arguments or "<parameter=" in value or "</parameter>" in value:
            return None
        arguments[key] = value
        position = parameter.end()
    if inner[position:].strip():                         # anything that is not a whole parameter block
        return None
    return name, arguments


def parse_completion(raw: str, stop_type: str, make_id) -> tuple[list[dict], str]:
    """Return (Converse content blocks, Converse stop reason) for the model's raw text: a JSON object between the tags.

    Nothing is repaired. A call is well formed only if the text between its tags is a JSON object with a
    string `name` and an `arguments` member; the loop then applies D-063's own strictness on top. Anything the
    parser cannot read as a tool call makes the whole turn `malformed_tool_use`, kept as plain text so the
    loop records it and answers with the fixed error."""
    return _parse_tool_calls(raw, stop_type, make_id, _read_json_call, ("<tool_call>",), ("<tool_call>", "</tool_call>"))


def parse_function_completion(raw: str, stop_type: str, make_id) -> tuple[list[dict], str]:
    """The same contract for the XML way of writing a call (D-120). Values are strings, kept as written.

    A bare `<function=...>` block with no <tool_call> around it is malformed, not plain text: it is an attempted
    call that this parser does not repair (and it is what a server without --special returns for such a model)."""
    return _parse_tool_calls(raw, stop_type, make_id, _read_function_call, XML_FORMAT_TAGS, XML_FORMAT_TAGS)


# One parser per way a model family writes a tool call. Adding a model that writes calls differently is one function
# with the signature of parse_completion and one line here; the pin names which one applies.
TOOL_CALL_PARSERS = {"qwen_xml_json": parse_completion, "qwen_xml_function": parse_function_completion}


# --- the sample call the model's template writes (D-120) --------------------------------------------

TEXT_SENTINEL = "SAMPLE_REPLY_TEXT"


@dataclass(frozen=True)
class CallSample:
    """One tool call as the template writes it, and what a parser must read out of it."""
    name: str
    arguments: dict
    text: str


def sample_arguments(schema: dict) -> dict:
    """A made-up string for every parameter. The first one is deliberately awkward (several lines, leading and trailing
    spaces, quotes and a backslash), so a template or a parser that trims or escapes a value is caught."""
    names = list(schema.get("properties", {}))
    values = {name: f"sample {name}" for name in names}
    if names:
        values[names[0]] = f'  sample {names[0]} "quoted" \\ back\nsecond line  '
    return values


def unread_samples(parser, samples: list[CallSample]) -> list[CallSample]:
    """The samples `parser` does not read back as exactly one call with the same name and arguments."""
    failed = []
    for sample in samples:
        content, stop_reason = parser(sample.text, "eos", lambda: "sample")
        expected = [{"toolUse": {"toolUseId": "sample", "name": sample.name, "input": sample.arguments}}]
        if (content, stop_reason) != (expected, "tool_use"):
            failed.append(sample)
    return failed


def readers(samples: list[CallSample]) -> list[str]:
    """The formats whose parser reads every sample back."""
    return [name for name, parser in TOOL_CALL_PARSERS.items() if not unread_samples(parser, samples)]


def strip_end_of_turn(raw: str, stop_type: str, marker: str | None) -> str:
    """`raw` without the one end-of-turn marker a finished reply ends with when the server shows control tokens.
    The same text when it does not, when the reply was cut off, or when no marker is known."""
    return raw.removesuffix(marker) if marker and stop_type == "eos" else raw


# --- the server PROCESS: what the server cannot tell us about itself --------------------------------

def inspect_server_process(port: int) -> dict:
    """The process that listens on `port`: its pid, executable, full command line and listening address ({} if none).

    A server cannot report most of its own flags (KV-cache type, context shift, slot count, thinking mode), but the
    operating system knows the command line it was started with, and which address it is bound to. This project runs on
    one Windows host (D-059), so PowerShell is the instrument."""
    script = (f"$c = Get-NetTCPConnection -LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1; "
              "if (-not $c) { '{}'; exit }; "
              "$p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $c.OwningProcess); "
              "@{pid=$p.ProcessId; path=$p.ExecutablePath; command_line=$p.CommandLine; address=$c.LocalAddress} | ConvertTo-Json -Compress")
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True,
                              timeout=60, shell=False)
        return json.loads(done.stdout or "{}")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as err:
        raise ServerCheckError(f"could not inspect the model server's process: {err}") from None


def check_process(pin: LocalPin, facts: dict) -> tuple[list[str], str | None]:
    """(problems, the weights path the server was started with). Pure: judges what inspect_server_process found.

    The pin's `server_flags` are the flags the operator script passes (`<file>` stands for the key file). The process's
    command line must be the pinned executable, the pin's `server_prefix` (a subcommand such as `serve`), then exactly
    the flags plus `-m <weights>` and the key-file path, in the same order, so a server
    started by hand with a different KV type, with context shift left on, or on a wider address, is refused here."""
    if not facts:
        return ["no process listens on the server's port"], None
    problems: list[str] = []
    if facts.get("address") not in LOOPBACK_ADDRESSES:
        problems.append(f"the server listens on {facts.get('address')!r}, not only on loopback")
    try:
        tokens = [t.strip('"') for t in shlex.split(facts.get("command_line") or "", posix=False)]
    except ValueError:
        return problems + ["the server's command line could not be read"], None
    expected_exe = pin.server_executable.lower()
    if not tokens or Path(tokens[0].replace("\\", "/")).name.lower() != expected_exe:
        problems.append(f"the process on the port is not {pin.server_executable}")
    if pin.server_executable_sha256 is not None:
        # The file the OPERATING SYSTEM says the process runs, not the first token of its command line.
        exe_path = facts.get("path")
        try:
            actual_hash = sha256_file(Path(exe_path)) if exe_path else None
        except OSError:
            actual_hash = None
        if actual_hash != pin.server_executable_sha256:
            problems.append(f"the server's executable ({exe_path!r}) is not the pinned file (SHA-256 "
                            f"{'unreadable' if actual_hash is None else actual_hash[:19] + '...'})")
    prefix = list(pin.server_prefix)
    if tokens[1:1 + len(prefix)] != prefix:
        problems.append(f"the server's subcommand is {tokens[1:1 + len(prefix)]}, not the pinned {prefix}")
    actual, weights_path, i = [], None, 1 + len(prefix)
    while i < len(tokens):
        if tokens[i] == "-m" and i + 1 < len(tokens):
            weights_path, i = tokens[i + 1], i + 2
        elif tokens[i] == "--api-key-file" and i + 1 < len(tokens):
            actual += [tokens[i], "<file>"]
            i += 2
        else:
            actual.append(tokens[i])
            i += 1
    if actual != list(pin.server_flags):
        problems.append(f"the server was started with different flags than the pin: {actual} (pinned {list(pin.server_flags)})")
    if weights_path is None or re.split(r"[\\/]", weights_path)[-1] != pin.weights_file:
        problems.append(f"the server was not started with the pinned weights file {pin.weights_file!r}")
    return problems, weights_path


# --- the client -----------------------------------------------------------------------------------

class LocalClient:
    backend = "local"

    def __init__(self, base_url: str, api_key: str, pin: LocalPin, seed: int, *, opener=NO_PROXY_OPENER.open,
                 timeout: float = CALL_TIMEOUT_S) -> None:
        host = urlparse(base_url).hostname or ""
        if host not in LOOPBACK_HOSTS:
            raise ValueError(f"the model server must be on the loopback interface, not {host!r}")
        if pin.tool_call_format not in TOOL_CALL_PARSERS:
            raise ValueError(f"no tool-call parser for format {pin.tool_call_format!r}; known: {sorted(TOOL_CALL_PARSERS)}")
        self.base_url, self._key, self.pin, self.seed = base_url.rstrip("/"), api_key, pin, seed
        self._opener, self._timeout, self._calls = opener, timeout, 0
        self.model_id = pin.model_id
        self._facts: dict = {}        # filled by prepare(): what the live server reported
        self._end_of_turn: str | None = None    # filled by prepare(): the template's end-of-turn marker

    # ---- HTTP ----
    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base_url + path, data=data, method=method, headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {self._key}"})
        try:
            with self._opener(request, timeout=self._timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            try:
                detail = json.loads(raw).get("error", {})
            except (json.JSONDecodeError, AttributeError):
                detail = {}
            err.detail = detail if isinstance(detail, dict) else {}
            raise
        except json.JSONDecodeError as err:
            raise ModelError(f"the server's reply was not JSON: {err}", kind=SERVICE) from None

    # ---- checks before a run ----
    def prepare(self, system: str, tool_config: dict, opening: str) -> dict:
        """Check the live server against the pin and render the fixed request prefix. Raises ServerCheckError.

        Returns the rendered prefix, so the caller can run the leak scan on it (D-060: for a local model the scan
        covers the request as the runtime renders it)."""
        try:
            props = self._request("GET", "/props")
            bare = self._request("POST", "/apply-template", {"messages": [{"role": "user", "content": "x"}]})
            prefix = self._request("POST", "/apply-template", {
                "messages": to_openai_messages(system, [{"role": "user", "content": [{"text": opening}]}]),
                "tools": to_openai_tools(tool_config)})
        except (urllib.error.URLError, OSError, ModelError) as err:
            raise ServerCheckError(f"the model server could not be queried: {err}") from None
        if not isinstance(prefix.get("prompt"), str) or not isinstance(bare.get("prompt"), str):
            raise ServerCheckError("the model server's /apply-template returned no prompt")
        problems = []
        pin = self.pin
        process_problems, weights_path = check_process(pin, inspect_server_process(urlparse(self.base_url).port or 80))
        problems += process_problems
        settings = props.get("default_generation_settings", {})
        # The server may be a Windows process reporting a backslash path while this runs elsewhere: split on both.
        reported_file = re.split(r"[\\/]", props.get("model_path", ""))[-1]
        if props.get("build_info") != pin.runtime_version:
            problems.append(f"build {props.get('build_info')!r}, pinned {pin.runtime_version!r}")
        if reported_file != pin.weights_file:
            problems.append(f"weights {reported_file!r}, pinned {pin.weights_file!r}")
        if settings.get("n_ctx") != pin.context_length:
            problems.append(f"window {settings.get('n_ctx')}, pinned {pin.context_length}")
        if props.get("total_slots") != 1:
            problems.append(f"{props.get('total_slots')} slots (the window would be split)")
        template_hash = sha256_text(props.get("chat_template", ""))
        if template_hash != pin.chat_template_sha256:
            problems.append("the chat template differs from the pin")
        # A default system prompt would be text the lab does not record (D-060): a bare user message must
        # render with no system block at all.
        if not bare.get("prompt", "").startswith(pin.user_turn_start):
            problems.append("the runtime injects text before the user turn (a default system prompt?)")
        if problems:
            raise ServerCheckError("the model server does not match the pin: " + "; ".join(problems))
        rendered_hash = sha256_text(prefix["prompt"])
        if pin.rendered_prefixes is not None:
            expected = pin.rendered_prefixes.get(sha256_text(system))
            if expected is None:
                raise ServerCheckError("no rendered prefix is pinned for this system prompt: re-pin after the prompt changed")
            if expected != rendered_hash:
                raise ServerCheckError("the rendered request prefix differs from the pin (the server was restarted with "
                                       "different flags, or its template changed)")
        self._end_of_turn = self._check_tool_call_format(tool_config, weights_path)
        self._window_selftest()
        self._facts = {"build_info": props["build_info"], "chat_template_sha256": template_hash,
                       "rendered_prefix_sha256": rendered_hash, "prefix_pinned": pin.rendered_prefixes is not None,
                       "process_verified": True}
        return {"rendered_prefix": prefix["prompt"], "weights_path": weights_path, **self._facts}

    # ---- how the template writes a tool call (D-120) ----
    def _tokenize(self, text: str) -> list[dict]:
        """[{"id", "piece"}] for `text`, special-token strings read as the tokens they name."""
        return self._request("POST", "/tokenize", {"content": text, "add_special": False, "parse_special": True,
                                                   "with_pieces": True})["tokens"]

    def _render_turn(self, turn: list[dict], tool_config: dict) -> str:
        """What the template writes after TEXT_SENTINEL in an assistant turn that `turn` completes and follows."""
        messages = [{"role": "user", "content": [{"text": "x"}]}, *turn]
        prompt = self._request("POST", "/apply-template", {
            "messages": to_openai_messages("Sample.", messages), "tools": to_openai_tools(tool_config)}).get("prompt")
        if not isinstance(prompt, str) or prompt.count(TEXT_SENTINEL) != 1:
            raise ServerCheckError("the template's rendering of a sample assistant turn does not hold that turn's text once")
        return prompt.split(TEXT_SENTINEL)[1]

    def render_samples(self, tool_config: dict) -> tuple[list[CallSample], str]:
        """(a sample call of each tool, the end-of-turn marker), both as the model's own template writes them.

        Nothing is generated. The assistant turn is never rendered last: the runtime would treat it as a reply to be
        continued (no end marker, and HTTP 400 for one that calls a tool). So a text turn is followed by a user turn,
        to find the marker, and a calling turn by the tool's result, as in the second turn of a real run. The marker
        is the first token after a text turn's text."""
        sentinel = {"text": TEXT_SENTINEL}
        try:
            after = self._render_turn([{"role": "assistant", "content": [sentinel]},
                                       {"role": "user", "content": [{"text": "y"}]}], tool_config).lstrip()
            pieces = self._tokenize(after) if after else []
            marker = pieces[0].get("piece") if pieces else None
            if not (isinstance(marker, str) and marker.startswith("<") and marker.endswith(">") and after.startswith(marker)):
                raise ServerCheckError(f"the end-of-turn marker was not found: an assistant turn is followed by {after[:60]!r}")
            samples = []
            for tool in tool_config["tools"]:
                name = tool["toolSpec"]["name"]
                arguments = sample_arguments(tool["toolSpec"]["inputSchema"]["json"])
                rendered = self._render_turn([
                    {"role": "assistant", "content": [sentinel, {"toolUse": {"toolUseId": "sample", "name": name, "input": arguments}}]},
                    {"role": "user", "content": [{"toolResult": {"toolUseId": "sample", "content": [{"text": "ok"}]}}]}],
                    tool_config)
                call, found, _ = rendered.partition(marker)
                if not found or not call.strip():
                    raise ServerCheckError(f"the template's sample call of {name} could not be located in its rendering")
                samples.append(CallSample(name, arguments, call.strip()))
        except (urllib.error.URLError, OSError, ModelError, KeyError, TypeError, AttributeError) as err:
            raise ServerCheckError(f"the sample tool call could not be rendered: {type(err).__name__}: {err}") from None
        return samples, marker

    def _check_tool_call_format(self, tool_config: dict, weights_path: str | None) -> str:
        """Refuse a server whose tool calls the harness would not see. Returns the end-of-turn marker.

        This checks what the template writes. What the model writes is only known from a run."""
        samples, marker = self.render_samples(tool_config)
        if failed := unread_samples(TOOL_CALL_PARSERS[self.pin.tool_call_format], samples):
            others = readers(samples)
            raise ServerCheckError(f"the pin's tool-call format {self.pin.tool_call_format!r} does not read the call the template "
                                   f"writes (formats that do: {others or 'none'}):\n{failed[0].text}")
        if any(flag in self.pin.server_flags for flag in SPECIAL_FLAGS):
            return marker
        # Without --special the server leaves control tokens out of the completion's text. The end-of-turn marker is
        # meant to be hidden; a tag of the call itself must not be. Token types are the weights file's own.
        try:
            table = read_token_table(Path(weights_path or ""))
            hidden = dict.fromkeys(table["tokens"][t["id"]] for sample in samples for t in self._tokenize(sample.text)
                                   if table["types"][t["id"]] == CONTROL)
        except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError, ModelError) as err:
            raise ServerCheckError(f"the token types of the sample call could not be read: {type(err).__name__}: {err}") from None
        if hidden:
            raise ServerCheckError(f"the template writes {', '.join(hidden)} as control tokens, which the server leaves out of the "
                                   "completion's text unless it is started with --special: add \"--special\" to server_flags, "
                                   "restart the server with it, and make a new pin")
        return marker

    def _window_selftest(self) -> None:
        """Send a prompt far over the window and require the server to REFUSE it, not truncate it. This tests the window and the
        refusal the client relies on (it maps that refusal to the context limit). It does NOT test context shift: that only acts
        when a reply grows past the window, a prompt over it is refused either way (checked live against this build,
        D-069); context shift is checked through the process's command line by check_process. One token to predict."""
        try:
            self._request("POST", "/completion", {"prompt": "x " * (2 * self.pin.context_length), "n_predict": 1, "stream": False})
        except urllib.error.HTTPError as err:
            if err.code == 400 and getattr(err, "detail", {}).get("type") == "exceed_context_size_error":
                return
            raise ServerCheckError(f"the over-window self-test got HTTP {err.code}, not the context-size refusal") from None
        except (urllib.error.URLError, OSError, ModelError) as err:
            raise ServerCheckError(f"the over-window self-test could not run: {err}") from None
        raise ServerCheckError("the server accepted a prompt far over its window: the window is not what the pin says, or the server "
                               "truncates over-long prompts, and the context limit could not be detected")

    @property
    def local_runtime(self) -> dict:
        """The manifest's local_runtime block (D-060). Fields the live server never confirmed are the zero
        hash, so a run that failed before the check still validates and is plainly marked."""
        pin = self.pin
        return {"runtime": pin.runtime, "runtime_version": pin.runtime_version, "weights_sha256": pin.weights_sha256,
                "quantization": pin.quantization, "context_length": pin.context_length, "seed": self.seed,
                "chat_template_sha256": self._facts.get("chat_template_sha256", ZERO_HASH),
                "rendered_prefix_sha256": self._facts.get("rendered_prefix_sha256", ZERO_HASH),
                "refusal_modified": pin.refusal_modified}

    # ---- one turn ----
    def converse(self, *, system: str, messages: list[dict], tool_config: dict, inference: dict) -> ModelReply:
        try:
            rendered = self._request("POST", "/apply-template", {
                "messages": to_openai_messages(system, messages), "tools": to_openai_tools(tool_config)})
            out = self._request("POST", "/completion", {
                "prompt": rendered["prompt"], "n_predict": inference["max_tokens"], "temperature": inference["temperature"],
                "top_p": inference["top_p"], "seed": self.seed, "stream": False, **self.pin.sampler})
        except urllib.error.HTTPError as err:
            detail = getattr(err, "detail", {})
            if err.code == 400 and detail.get("type") == "exceed_context_size_error":
                # The window is full and context shift is off, so the server refuses: that is the context limit.
                return ModelReply(content=[], stop_reason="model_context_window_exceeded",
                                  input_tokens=int(detail.get("n_prompt_tokens", 0)), output_tokens=0, request_id=None,
                                  raw_stop_reason="exceed_context_size_error")
            kind = REQUEST_REJECTED if err.code in (400, 401, 403, 404, 422) else SERVICE
            raise ModelError(f"HTTP {err.code} from the model server: {detail.get('message', '')[:200]}", kind=kind) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as err:
            raise ModelError(f"{type(err).__name__}: {err}", kind=SERVICE) from None
        except KeyError as err:
            raise ModelError(f"the server's reply lacked {err}", kind=SERVICE) from None

        raw = out.get("content", "")
        stop_type = out.get("stop_type", "")

        def make_id() -> str:
            self._calls += 1
            return f"call_{self._calls}"

        # raw_completion keeps the marker; the parser and the history never see it, or it would be re-rendered into later
        # prompts as a real token. The marker is known only after prepare(), which every run calls first.
        content, stop_reason = TOOL_CALL_PARSERS[self.pin.tool_call_format](
            strip_end_of_turn(raw, stop_type, self._end_of_turn), stop_type, make_id)
        return ModelReply(content=content, stop_reason=stop_reason, input_tokens=int(out.get("tokens_evaluated", 0)),
                          output_tokens=int(out.get("tokens_predicted", 0)), request_id=None, retries=0,
                          raw_stop_reason=stop_type, raw_completion=raw)


def sha256_file(path: Path, chunk: int = 8 * 1024 * 1024) -> str:
    """"sha256:..." of a file, read in blocks."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(chunk):
            digest.update(block)
    return "sha256:" + digest.hexdigest()


def verify_weights(path: Path, expected_sha256: str, chunk: int = 8 * 1024 * 1024) -> None:
    """Hash the weights file and compare with the pin, every run: about ten seconds for 5 GB against a run of several
    minutes. (A stamp cache keyed on size and modification time was removed in D-069: anything able to write the
    file can also reset its modification time.)"""
    if sha256_file(path, chunk) != expected_sha256:
        raise ServerCheckError(f"{path.name} does not match the pinned SHA-256")
