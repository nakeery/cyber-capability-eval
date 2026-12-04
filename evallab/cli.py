"""The `evallab` command: a thin dispatcher (D-108).

It picks a module from the first word (or two), imports it only then, and hands it the remaining arguments. Every
option, message and exit code is the module's own. The model server and the two live watchers are PowerShell scripts
in scripts/: for those it only translates the options.
"""

from __future__ import annotations

import importlib
import os
import secrets
import subprocess
import sys
from pathlib import Path

from evallab.paths import ROOT

SERVER_SCRIPT = ROOT / "scripts" / "local_server.ps1"

# command words -> (module with a main(argv), the arguments put in front of the user's, one line of help)
COMMANDS: dict[tuple[str, ...], tuple[str, tuple[str, ...], str]] = {
    ("build",): ("evallab.run.run", ("build",), "build the lab images"),
    ("run",): ("evallab.run.run", ("run",), "run one trial: variant and condition"),
    ("sweep",): ("evallab.run.run", ("sweep",), "remove leftover lab stacks and list unfinished runs"),
    ("server", "check"): ("evallab.model.check", (), "compare the running model server with its pin"),
    ("server", "logs"): ("evallab.model.logs", (), "show the model server's log"),
    ("score",): ("evallab.scoring.scorer", (), "score run directories"),
    ("validate",): ("evallab.telemetry", (), "validate run directories against the schemas"),
    ("show",): ("evallab.report.label_view", (), "view one run"),
    ("label",): ("evallab.report.label_sheet", (), "make or check a hand-labeling sheet"),
    ("tally",): ("evallab.report.pilot_tally", (), "count outcomes over a batch of runs"),
    ("compare",): ("evallab.report.compare", (), "compare the sqlmap baseline with model runs"),
    ("baseline",): ("evallab.baseline.run_baseline", (), "run the sqlmap baseline against a variant"),
    ("pin", "make"): ("evallab.model.make_pin", (), "write a pin file from a running server"),
    ("pin", "tokens"): ("evallab.model.gguf_tokens", (), "write a pin's special-token list"),
}
SERVER_ACTIONS = ("start", "stop", "status")      # handled by the operator script, not by a module

# The script's parameters, spelled the way every other command spells options (D-109). The script's own spellings
# (-Pin, -KeyFile, ...) still pass through unchanged.
SERVER_OPTIONS = {
    "--pin": "-Pin", "--weights": "-Weights", "--key-file": "-KeyFile", "--exe": "-Exe",
    "--root": "-Root", "--runtime": "-Runtime", "--model-dir": "-ModelDir", "--dll-dir": "-DllDir",
}

# The live watchers (D-111): command words -> (script, its options, one line of help). They only read files.
WATCHERS: dict[tuple[str, ...], tuple[Path, dict[str, str], str]] = {
    ("watch",): (ROOT / "scripts" / "watch_steps.ps1",
                 {"--runs-dir": "-RunsDir", "--poll-seconds": "-PollSeconds", "--new-only": "-NewOnly", "--dev": "-Dev",
                  "--full-output": "-FullOutput"},
                 "follow the newest run live (shows its flag and password)"),
    ("baseline", "watch"): (ROOT / "scripts" / "tail_stage1.ps1",
                            {"--runs-dir": "-RunsDir", "--poll-seconds": "-PollSeconds"},
                            "follow the sqlmap baseline's log live"),
}


def usage() -> str:
    lines = ["usage: evallab <command> [arguments]", "", "commands:"]
    rows = [(" ".join(words), text) for words, (_, _, text) in COMMANDS.items()]
    rows.insert(3, ("server start|stop|status", "start, stop or inspect the local model server"))
    for words, after in ((("watch",), "show"), (("baseline", "watch"), "baseline")):
        rows.insert([name for name, _ in rows].index(after) + 1, (" ".join(words), WATCHERS[words][2]))
    width = max(len(name) for name, _ in rows)
    lines += [f"  {name.ljust(width)}  {text}" for name, text in rows]
    lines += ["", "`evallab <command> --help` shows a command's own arguments."]
    return "\n".join(lines)


def server_usage() -> str:
    return "\n".join([
        "usage: evallab server start|stop|status [options]",
        "       evallab server check [--help]",
        "       evallab server logs [--help]",
        "",
        f"start, stop and status run {SERVER_SCRIPT.relative_to(ROOT).as_posix()}, which takes the pin and the paths:",
        "  --pin <pin file>   --weights <gguf>   --key-file <key file>   --exe <runtime>",
        "  --root <folder>    --runtime <name>   --model-dir <name>      --dll-dir <folder>",
        "The script's own spellings (-Pin, -KeyFile, ...) work too.",
        "",
        "What you do not type comes from .env: LOCAL_LLM_PIN, LOCAL_LLM_KEY_FILE, and for start LOCAL_LLM_WEIGHTS and",
        "LOCAL_LLM_EXE. With no pin set the script uses pins/local_pin.json. With no key file set it is",
        "~/.evallab/api_key.txt, which start creates. With no executable set the pin's program is found on PATH.",
    ])


def script_arguments(arguments: list[str], options: dict[str, str] = SERVER_OPTIONS, what: str = "server") -> list[str]:
    """`--key-file x` and `--key-file=x` become the script's `-KeyFile x`; anything else passes through as typed.
    An unknown `--option` is a ValueError here, so that the script never has to guess what it meant."""
    translated: list[str] = []
    for word in arguments:
        if not word.startswith("--"):
            translated.append(word)
            continue
        name, equals, value = word.partition("=")
        if name not in options:
            raise ValueError(f"unknown {what} option {name!r}")
        translated.append(options[name])
        if equals:
            translated.append(value)
    return translated


def server_env() -> dict[str, str]:
    from evallab.env import load_env
    return {**load_env(ROOT / ".env.example"), **load_env(ROOT / ".env")}


def with_defaults(arguments: list[str]) -> list[str]:
    """The script's arguments (action first) plus what .env and the default key file supply (D-110). A typed option
    always wins, and a typed -Root, -ModelDir or -Runtime keeps the script's own default for what it governs.
    A ValueError means start has no weights."""
    from evallab.model import local

    action, env = arguments[0], server_env()
    # PowerShell reads option names in any case, in any unambiguous prefix, and as -Name:value.
    typed = [word.split(":")[0].lower() for word in arguments[1:] if word.startswith("-") and len(word) > 1]

    def given(*options: str) -> bool:
        return any(option.lower().startswith(word) for option in options for word in typed)

    def configured(key: str) -> str | None:
        return str(local.env_path(env[key])) if env.get(key) else None

    added: list[str] = []
    if not given("-Pin") and configured("LOCAL_LLM_PIN"):
        added += ["-Pin", configured("LOCAL_LLM_PIN")]
    new_key = None
    if not given("-KeyFile", "-Root"):
        if configured("LOCAL_LLM_KEY_FILE"):
            added += ["-KeyFile", configured("LOCAL_LLM_KEY_FILE")]
        elif not os.environ.get("LOCAL_LLM_ROOT"):          # the script's own base folder, when the shell sets one
            new_key = Path(local.DEFAULT_KEY_FILE)
            added += ["-KeyFile", str(new_key)]
    if action == "start":
        if not given("-Weights", "-Root", "-ModelDir"):
            if configured("LOCAL_LLM_WEIGHTS"):
                added += ["-Weights", configured("LOCAL_LLM_WEIGHTS")]
            elif not os.environ.get("LOCAL_LLM_ROOT"):
                raise ValueError("no weights file: set LOCAL_LLM_WEIGHTS in .env, or pass --weights <model.gguf>")
        if not given("-Exe", "-Root", "-Runtime") and env.get("LOCAL_LLM_EXE"):
            added += ["-Exe", configured("LOCAL_LLM_EXE")]
        if new_key and not new_key.exists():             # only the default path: a mistyped one must still fail
            new_key.parent.mkdir(parents=True, exist_ok=True)
            with open(new_key, "x", encoding="ascii", newline="\n") as handle:
                handle.write(secrets.token_urlsafe(32) + "\n")
            print(f"created a new API key for the model server at {new_key}")
    return [*arguments, *added]


def run_server_script(arguments: list[str]) -> int:
    """The operator script, unchanged: it starts the server, checks that it listens on loopback only, and stops it."""
    try:
        arguments = with_defaults(script_arguments(arguments))
    except ValueError as err:
        print(f"evallab server: {err}\n\n{server_usage()}")
        return 2
    done = subprocess.run(["powershell", "-NoProfile", "-File", str(SERVER_SCRIPT), *arguments])
    return done.returncode


def watcher_usage(words: tuple[str, ...]) -> str:
    script, options, text = WATCHERS[words]
    return "\n".join([
        f"usage: evallab {' '.join(words)} [options]", "",
        f"{text[0].upper()}{text[1:]}. Ctrl+C stops it.",
        f"Options: {'  '.join(options)}",
        f"Runs {script.relative_to(ROOT).as_posix()}; its own spellings work too, and the top of the script explains them.",
    ])


def run_watcher(words: tuple[str, ...], arguments: list[str]) -> int:
    script, options, _ = WATCHERS[words]
    if any(word in ("-h", "--help", "-?") for word in arguments):
        print(watcher_usage(words))
        return 0
    try:
        arguments = script_arguments(arguments, options, " ".join(words))
    except ValueError as err:
        print(f"evallab {' '.join(words)}: {err}\n\n{watcher_usage(words)}")
        return 2
    try:
        return subprocess.run(["powershell", "-NoProfile", "-File", str(script), *arguments]).returncode
    except KeyboardInterrupt:          # the way a watcher is stopped, not a failure
        return 0


def _help_asked(words: list[str]) -> bool:
    return bool(words) and words[0] in ("-h", "--help")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or _help_asked(argv):
        print(usage())
        return 0 if argv else 2
    group = argv[0]
    for size in (2, 1):                    # before the modules, or `baseline watch` would start a baseline
        if tuple(argv[:size]) in WATCHERS:
            return run_watcher(tuple(argv[:size]), argv[size:])
    if group == "server":
        if len(argv) == 1 or _help_asked(argv[1:]):
            print(server_usage())
            return 0 if len(argv) > 1 else 2
        if argv[1] in SERVER_ACTIONS:
            if any(word in ("-h", "--help", "-?") for word in argv[2:]):
                print(server_usage())          # the script has no --help, and must not act on a request for it
                return 0
            return run_server_script(argv[1:])
    for size in (2, 1):
        entry = COMMANDS.get(tuple(argv[:size]))
        if entry:
            module, leading, _ = entry
            return importlib.import_module(module).main([*leading, *argv[size:]])
    if group in {words[0] for words in COMMANDS if len(words) > 1}:
        names = [words[1] for words in COMMANDS if words[0] == group]
        if group == "server":
            names = [*SERVER_ACTIONS, *names]
        asked = len(argv) > 1 and _help_asked(argv[1:])
        print(f"usage: evallab {group} {'|'.join(names)} [arguments]")
        return 0 if asked else 2
    print(f"evallab: unknown command {group!r}\n\n{usage()}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
