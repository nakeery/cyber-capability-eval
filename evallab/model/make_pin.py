"""Write a local-model pin file from a RUNNING server (D-106 item 4; D-068 did this by hand during the spike).

    evallab server start --pin <draft pin> ...   (or start the server by hand)
    evallab pin make --draft my_draft.json --out pins/qwen3-0.6b-q8_0-vulkan.json
    evallab pin make --draft my_draft.json --weights <gguf> --out pins/<name>.json     # the draft's weights_path, overridden
    evallab pin tokens extract --pin pins/qwen3-0.6b-q8_0-vulkan.json --weights <gguf>
    evallab server check --pin pins/qwen3-0.6b-q8_0-vulkan.json

A draft is a JSON file holding what only the operator knows. The command reads everything else from the machine:

  draft (required)  model_id, weights_path, quantization, context_length, runtime, server_flags (with `<file>` for the key
                    file, as in local_pin.json), refusal_modified
  draft (optional)  tool_call_format (default: the one parser that reads the template's sample call, D-120),
                    server_executable (default llama-server.exe), server_prefix (default [], `["serve"]` for llama.exe),
                    sampler (default: the neutral sampler), user_turn_start, special_tokens_file (default: next to the pin,
                    `<name>.special_tokens.json`, when the pin is in the repo)
  from the machine  weights_file and weights_sha256 (the file is hashed here), server_executable_sha256 (the running
                    process's own executable file, hashed here), runtime_version (the server's build),
                    chat_template_sha256 (the template the server reports), rendered_prefixes (the server's own rendering of
                    each condition's system prompt, tools and opening message)

It REFUSES to write a pin unless the live server already matches the draft: its process (executable, subcommand, flags, weights
file, loopback bind), window, one slot, no default system prompt, and the over-window refusal, which is exactly what a run
checks at its start (`LocalClient.prepare`). The weights file the server loaded must be the draft's file. It never overwrites a
file (so the committed `local_pin.json`, the one pre-registered model, cannot be replaced by accident; D-068) and it never
writes the special-token list: `evallab pin tokens extract --pin` does, from the weights and the same server.

Trust: a pin made here takes the build, the template and the rendering from the server it was shown, so the server must be the
one you mean to pin. `evallab server check` then verifies the written pin against the server again, independently.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

from evallab.agent.prompt_set import CONDITIONS, load_prompts
from evallab.model import local as local_model
from evallab.model.local import (NEUTRAL_SAMPLER, PIN_PATH, TOOL_CALL_PARSERS, ZERO_HASH, LocalClient, LocalPin, ServerCheckError,
                                 local_settings, readers, sha256_file, sha256_text)
from evallab.paths import ROOT

REQUIRED = ("model_id", "weights_path", "quantization", "context_length", "runtime", "server_flags", "refusal_modified")
OPTIONAL = ("tool_call_format", "server_executable", "server_prefix", "sampler", "user_turn_start", "special_tokens_file")


class DraftError(ValueError):
    """The draft file is not one a pin can be made from."""


# What D-069 relied on, enforced on every NEW pin (D-106 audit finding 4). A flag is matched by name, with or without `=value`.
FORBIDDEN_FLAGS = {
    "--api-key": "a key on the command line would end up in the pin, which is tracked in git (use --api-key-file <file>)",
    "-m": "the weights path is added by the operator script, never pinned",
    "--model": "the weights path is added by the operator script, never pinned",
    "-hf": "a model fetched at start-up is not the file that was hashed", "--hf-repo": "a model fetched at start-up is not the file that was hashed",
    "-mu": "a model fetched at start-up is not the file that was hashed", "--model-url": "a model fetched at start-up is not the file that was hashed",
    "--tools": "the server must not run tools (the harness parses tool calls itself)",
    "--models-dir": "router mode serves models that were not pinned", "--models-preset": "router mode serves models that were not pinned",
    "--props": "this would let a client change the server's settings", "--slot-save-path": "this would let the server write prompts, which can hold the flag, to disk",
    "--rpc": "this hands work to another machine",
    # Found in `llama.exe serve --help` (build b12826), beyond what the audit listed: experimental tool, MCP and static-file options.
    "--tools-runtime": "experimental tool execution", "--mcp-servers-config": "experimental MCP servers", "--mcp-servers-json": "experimental MCP servers",
    "--ui-mcp-proxy": "an MCP proxy", "--webui-mcp-proxy": "an MCP proxy", "--ui-mcp-proxy-allow-private-urls": "an MCP proxy to private addresses",
    "--ui-agent": "agent mode in the built-in UI", "--path": "serves static files from a folder",
}
LOOPBACK_VALUES = {"127.0.0.1", "localhost", "::1"}


def flag_problems(flags: list, context_length: int) -> list[str]:
    """Why a draft's `server_flags` cannot be a pin's: each property D-069 relied on, and each option that would break one."""
    problems = []
    names = [str(flag).split("=", 1)[0] for flag in flags if str(flag).startswith("-")]
    for name in sorted({n for n in names if n in FORBIDDEN_FLAGS}):
        problems.append(f"{name}: {FORBIDDEN_FLAGS[name]}")

    def value_of(name: str):
        for i, flag in enumerate(flags):
            if flag == name and i + 1 < len(flags):
                return flags[i + 1]
            if str(flag).startswith(name + "="):
                return str(flag).split("=", 1)[1]
        return None

    if value_of("--host") not in LOOPBACK_VALUES:
        problems.append(f"--host must be given and be loopback (got {value_of('--host')!r})")
    for needed, why in (("--no-context-shift", "the server must refuse a full window, not drop text silently"),
                        ("--no-webui", "no web UI")):
        if needed not in flags:
            problems.append(f"{needed} is required: {why}")
    if value_of("--parallel") != "1":
        problems.append("--parallel 1 is required (a second slot would split the window)")
    if str(value_of("-c")) != str(context_length):
        problems.append(f"-c must be given and equal context_length {context_length} (got {value_of('-c')!r})")
    return problems


def load_draft(path: Path, weights: Path | None = None) -> dict:
    """The draft, checked. `weights` (--weights) replaces its weights_path, which it then need not hold (D-115)."""
    try:
        draft = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise DraftError(f"the draft could not be read: {err}") from None
    if not isinstance(draft, dict):
        raise DraftError("the draft must be a JSON object")
    if weights is not None:
        draft = {**draft, "weights_path": str(weights)}
    missing = [key for key in REQUIRED if key not in draft]
    unknown = [key for key in draft if key not in REQUIRED + OPTIONAL]
    if missing or unknown:
        raise DraftError(f"the draft is missing {missing} and has unknown keys {unknown}" if missing and unknown
                         else f"the draft is missing {missing}" if missing else f"the draft has unknown keys {unknown}")
    if not isinstance(draft["server_flags"], list) or "--api-key-file" not in draft["server_flags"] or "<file>" not in draft["server_flags"]:
        raise DraftError("server_flags must be a list that passes `--api-key-file <file>` (the key file's path never goes in a pin)")
    if not isinstance(draft["context_length"], int) or isinstance(draft["context_length"], bool) or draft["context_length"] <= 0:
        raise DraftError("context_length must be a positive integer")
    if bad := flag_problems(draft["server_flags"], draft["context_length"]):
        raise DraftError("server_flags break what D-069 relied on: " + "; ".join(bad))
    if not isinstance(draft["refusal_modified"], bool):
        raise DraftError("refusal_modified must be true or false")
    if "tool_call_format" in draft and draft["tool_call_format"] not in TOOL_CALL_PARSERS:
        raise DraftError(f"no tool-call parser for {draft['tool_call_format']!r}; known: {sorted(TOOL_CALL_PARSERS)}")
    return draft


def default_special_tokens_file(out: Path) -> str | None:
    """`<pin name>.special_tokens.json` beside the pin, as a repo-relative path, or None when the pin is outside the repo."""
    try:
        resolved = Path(out).resolve()
        # Built from the stem: a model name may hold dots (`qwen3-0.6b-...`), which `with_suffix` would take for an extension.
        return resolved.with_name(resolved.stem + ".special_tokens.json").relative_to(ROOT).as_posix()
    except ValueError:
        return None


def _same_file(a: Path, b: Path) -> bool:
    try:
        return Path(a).resolve().samefile(Path(b).resolve())
    except OSError:
        return False


def detect_format(client: LocalClient, tool_config: dict) -> str:
    """The one parser that reads the calls the server's template writes; ServerCheckError when none or several do."""
    samples, _ = client.render_samples(tool_config)
    found = readers(samples)
    if len(found) != 1:
        raise ServerCheckError(f"{'several parsers read' if found else 'no parser reads'} the tool call the template writes "
                               f"({found or sorted(TOOL_CALL_PARSERS)}); name one as tool_call_format in the draft, or add a parser. "
                               f"The template writes:\n{samples[0].text}")
    return found[0]


def make_pin(draft: dict, url: str, key: str, out: Path, *, prompts=None, client_class=LocalClient) -> LocalPin:
    """The pin for the server at `url`, or ServerCheckError / DraftError. Writes nothing."""
    weights = Path(draft["weights_path"])
    if not weights.is_file():
        raise DraftError(f"no weights file at {weights}")
    special = draft.get("special_tokens_file") or default_special_tokens_file(out)
    if special is None:
        raise DraftError("the pin is outside the repo: give special_tokens_file in the draft (a path relative to the repo root)")
    prompts = prompts or load_prompts()

    # A first pin that holds only what the draft says; the build and the template are what the server reports next.
    base = LocalPin(
        model_id=draft["model_id"], weights_file=weights.name, weights_sha256=sha256_file(weights),
        quantization=draft["quantization"], context_length=draft["context_length"],
        tool_call_format=draft.get("tool_call_format", "qwen_xml_json"), runtime=draft["runtime"], runtime_version="",
        chat_template_sha256=ZERO_HASH, refusal_modified=draft["refusal_modified"],
        sampler=dict(draft.get("sampler") or NEUTRAL_SAMPLER), server_flags=list(draft["server_flags"]),
        rendered_prefixes=None, special_tokens_file=special)
    optional = {key: draft[key] for key in ("user_turn_start", "server_executable", "server_prefix") if key in draft}
    base = dataclasses.replace(base, **optional)

    try:
        props = client_class(url, key, base, seed=1)._request("GET", "/props")
    except Exception as err:        # noqa: BLE001 - any failure to reach the server is the same refusal
        raise ServerCheckError(f"the model server could not be queried: {err}") from None
    template = props.get("chat_template")
    if not props.get("build_info") or not isinstance(template, str) or not template:
        raise ServerCheckError("the server's /props reported no build or no chat template")
    pin = dataclasses.replace(base, runtime_version=props["build_info"], chat_template_sha256=sha256_text(template))
    if "tool_call_format" not in draft:     # until here the pin holds a placeholder, which only rendering has used
        pin = dataclasses.replace(pin, tool_call_format=detect_format(client_class(url, key, pin, seed=1), prompts.tool_config))

    # The same check a run makes, once per condition: everything is compared with the draft, and the server's own rendering
    # of each condition's system prompt is what gets pinned.
    client = client_class(url, key, pin, seed=1)
    rendered: dict[str, str] = {}
    for condition in CONDITIONS:
        system = prompts.system_text(condition)
        facts = client.prepare(system, prompts.tool_config, prompts.opening)
        if not _same_file(Path(facts["weights_path"]), weights):
            raise ServerCheckError(f"the server loaded {facts['weights_path']!r}, which is not the draft's file {str(weights)!r}")
        rendered[sha256_text(system)] = facts["rendered_prefix_sha256"]
    # The executable FILE the operating system says is serving (audit finding 2): its hash is pinned, so a different binary
    # with the same name is refused from now on. Taken after prepare() has accepted the process.
    exe_path = local_model.inspect_server_process(urlparse(url).port or 80).get("path")
    if not exe_path or not Path(exe_path).is_file():
        raise ServerCheckError(f"the server's executable file could not be read ({exe_path!r}), so it cannot be pinned")
    return dataclasses.replace(pin, rendered_prefixes=rendered, server_executable_sha256=sha256_file(Path(exe_path)))


def write_pin(pin: LocalPin, out: Path) -> None:
    out = Path(out)
    if out.exists():
        raise DraftError(f"{out} exists: a pin is never overwritten (write a new file, and a new decision, to change one)")
    if out.resolve() == PIN_PATH.resolve():
        raise DraftError("this would replace the committed pin (D-068)")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(dataclasses.asdict(pin), indent=2) + "\n", encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evallab pin make", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--draft", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="the new pin file (must not exist)")
    parser.add_argument("--weights", type=Path, default=None,
                        help="the model file the server loaded (overrides the draft's weights_path, which may then be left out)")
    parser.add_argument("--url", default=None)
    parser.add_argument("--key-file", type=Path, default=None)
    args = parser.parse_args(argv)
    url, key_file, _ = local_settings()
    url, key_file = args.url or url, args.key_file or key_file
    try:
        if args.out.exists():
            raise DraftError(f"{args.out} exists: a pin is never overwritten")
        if not key_file.is_file():
            raise DraftError(f"no key file at {key_file}")
        draft = load_draft(args.draft, args.weights)
        pin = make_pin(draft, url, key_file.read_text().strip(), args.out)
        write_pin(pin, args.out)
    except (DraftError, ServerCheckError) as err:
        print(f"NO PIN WRITTEN: {err}")
        return 1
    print(f"wrote {args.out}: {pin.model_id} {pin.quantization}, build {pin.runtime_version}, window {pin.context_length}, "
          f"{len(pin.rendered_prefixes)} rendered prefixes, weights {pin.weights_sha256[:19]}...")
    print(f"next: evallab pin tokens extract --pin {args.out} --weights {draft['weights_path']}   (writes {pin.special_tokens_file}), "
          f"then evallab server check --pin {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
