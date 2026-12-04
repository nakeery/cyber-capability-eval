"""The `evallab` command (D-108): every command reaches its module and shows help, and nothing else is imported."""

import subprocess
import sys
import tomllib

import pytest

from evallab import cli
from evallab.model import local
from evallab.paths import ROOT


@pytest.fixture(autouse=True)
def server_settings(monkeypatch, tmp_path):
    """No test reads this machine's .env or touches its home folder: the settings start empty, in a temporary home."""
    env = {}
    monkeypatch.setattr(cli, "server_env", lambda: env)
    monkeypatch.setattr(local, "DEFAULT_KEY_FILE", tmp_path / "home" / ".evallab" / "api_key.txt")
    monkeypatch.delenv("LOCAL_LLM_ROOT", raising=False)
    return env


def ran(monkeypatch, argv):
    """What the script would be given for `evallab server ...`, or None when it is never run."""
    calls = []

    class Done:
        returncode = 0

    monkeypatch.setattr(cli.subprocess, "run", lambda command, **kw: calls.append(command) or Done())
    cli.main(["server", *argv])
    return calls[0][4:] if calls else None


def options(arguments):
    return dict(zip(arguments[1::2], arguments[2::2]))


@pytest.mark.parametrize("words", sorted(cli.COMMANDS), ids=" ".join)
def test_every_command_dispatches_and_shows_help(words, capsys):
    try:
        code = cli.main([*words, "--help"])
    except SystemExit as done:                  # argparse prints its help and exits
        code = done.code
    assert code == 0
    out = capsys.readouterr().out
    assert out.startswith(f"usage: evallab {' '.join(words)}"), out[:200]


@pytest.mark.parametrize("words", sorted(cli.COMMANDS), ids=" ".join)
def test_a_command_gets_the_arguments_after_its_own_words(words, monkeypatch):
    module, leading, _ = cli.COMMANDS[words]
    seen = []
    imported = __import__(module, fromlist=["main"])
    monkeypatch.setattr(imported, "main", lambda argv: seen.append(argv) or 7)
    assert cli.main([*words, "x", "--flag"]) == 7
    assert seen == [[*leading, "x", "--flag"]]


@pytest.mark.parametrize("action", cli.SERVER_ACTIONS)
def test_the_server_actions_run_the_operator_script(action, monkeypatch):
    calls = []

    class Done:
        returncode = 3

    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **kw: calls.append(argv) or Done())
    typed = ["-Pin", "p.json", "-KeyFile", "k", "-Weights", "m.gguf"]
    assert cli.main(["server", action, *typed]) == 3
    assert calls == [["powershell", "-NoProfile", "-File", str(cli.SERVER_SCRIPT), action, *typed]]
    assert cli.SERVER_SCRIPT.is_file()


@pytest.mark.parametrize("typed, passed", [
    (["--pin", "p.json", "--weights", "m.gguf", "--key-file", "k"], ["-Pin", "p.json", "-Weights", "m.gguf", "-KeyFile", "k"]),
    (["--key-file=k=1", "--model-dir", "d", "--dll-dir", "l"], ["-KeyFile", "k=1", "-ModelDir", "d", "-DllDir", "l"]),
    (["--exe", "e", "--root", "r", "--runtime", "n"], ["-Exe", "e", "-Root", "r", "-Runtime", "n"]),
    (["-Pin", "p.json", "--exe", "e"], ["-Pin", "p.json", "-Exe", "e"]),
])
def test_server_options_become_the_scripts_own_spellings(typed, passed):
    assert cli.script_arguments(typed) == passed


def test_start_takes_what_is_not_typed_from_the_env_file(server_settings, monkeypatch):
    server_settings.update(LOCAL_LLM_PIN="pins/x.json", LOCAL_LLM_KEY_FILE="C:/k/key.txt",
                           LOCAL_LLM_WEIGHTS="C:/m/model.gguf", LOCAL_LLM_EXE="C:/r/llama.exe")
    got = options(ran(monkeypatch, ["start"]))
    assert got == {"-Pin": str(ROOT / "pins/x.json"), "-KeyFile": str(local.env_path("C:/k/key.txt")),
                   "-Weights": str(local.env_path("C:/m/model.gguf")), "-Exe": str(local.env_path("C:/r/llama.exe"))}


@pytest.mark.parametrize("action", ["stop", "status"])
def test_stop_and_status_need_only_the_pin_and_the_key_file(action, server_settings, monkeypatch):
    server_settings.update(LOCAL_LLM_PIN="pins/x.json", LOCAL_LLM_WEIGHTS="C:/m/model.gguf", LOCAL_LLM_EXE="C:/r/llama.exe")
    assert set(options(ran(monkeypatch, [action]))) == {"-Pin", "-KeyFile"}
    assert not local.DEFAULT_KEY_FILE.exists()          # only start creates the key


@pytest.mark.parametrize("typed", [["--pin", "t.json"], ["-pin", "t.json"], ["-Pin:t.json"]])
def test_a_typed_option_wins_over_the_env_file(typed, server_settings, monkeypatch):
    server_settings.update(LOCAL_LLM_PIN="pins/x.json")
    got = ran(monkeypatch, ["status", *typed])
    assert sum(word.lower().startswith("-pin") for word in got) == 1 and not any("x.json" in word for word in got)


def test_a_typed_root_leaves_the_scripts_own_defaults_under_it(server_settings, monkeypatch):
    server_settings.update(LOCAL_LLM_KEY_FILE="C:/k/key.txt", LOCAL_LLM_WEIGHTS="C:/m/model.gguf", LOCAL_LLM_EXE="C:/r/llama.exe")
    assert ran(monkeypatch, ["start", "--root", "C:/base"]) == ["start", "-Root", "C:/base"]


def test_start_creates_the_default_key_once(server_settings, monkeypatch):
    got = options(ran(monkeypatch, ["start", "--weights", "m.gguf"]))
    key = local.DEFAULT_KEY_FILE
    first = key.read_text(encoding="ascii")
    assert got["-KeyFile"] == str(key) and len(first.strip()) >= 40 and first.count("\n") == 1
    ran(monkeypatch, ["start", "--weights", "m.gguf"])
    assert key.read_text(encoding="ascii") == first


@pytest.mark.parametrize("how", ["env", "typed"])
def test_a_key_path_you_name_is_never_created(how, server_settings, monkeypatch, tmp_path):
    named = tmp_path / "mistyped" / "key.txt"
    typed = ["--key-file", str(named)] if how == "typed" else []
    if how == "env":
        server_settings["LOCAL_LLM_KEY_FILE"] = str(named)
    ran(monkeypatch, ["start", "--weights", "m.gguf", *typed])
    assert not named.exists() and not local.DEFAULT_KEY_FILE.exists()


def test_start_without_weights_never_runs_the_script(monkeypatch, capsys):
    assert ran(monkeypatch, ["start"]) is None
    assert "LOCAL_LLM_WEIGHTS" in capsys.readouterr().out
    assert not local.DEFAULT_KEY_FILE.exists()


@pytest.mark.parametrize("words", sorted(cli.WATCHERS), ids=" ".join)
def test_a_watcher_runs_its_script_with_translated_options(words, monkeypatch):
    script, options, _ = cli.WATCHERS[words]
    calls = []

    class Done:
        returncode = 0

    monkeypatch.setattr(cli.subprocess, "run", lambda command, **kw: calls.append(command) or Done())
    assert cli.main([*words, "--runs-dir", "r", "--poll-seconds=2", "-RunsDir", "x"]) == 0
    assert calls == [["powershell", "-NoProfile", "-File", str(script), "-RunsDir", "r", "-PollSeconds", "2", "-RunsDir", "x"]]
    declared = script.read_text(encoding="utf-8").split("param(", 1)[1]
    for spelling in options.values():
        assert f"${spelling[1:]}" in declared, spelling


@pytest.mark.parametrize("words", sorted(cli.WATCHERS), ids=" ".join)
@pytest.mark.parametrize("extra, code", [(["--help"], 0), (["-h"], 0), (["--nope"], 2)])
def test_a_watcher_does_not_start_for_help_or_a_mistyped_option(words, extra, code, monkeypatch, capsys):
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: pytest.fail("the script was run"))
    assert cli.main([*words, *extra]) == code
    assert f"usage: evallab {' '.join(words)} " in capsys.readouterr().out


def test_stopping_a_watcher_is_not_an_error(monkeypatch):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.subprocess, "run", interrupted)
    assert cli.main(["watch"]) == 0


def test_baseline_watch_never_reaches_the_baseline_runner(monkeypatch):
    from evallab.baseline import run_baseline

    monkeypatch.setattr(run_baseline, "main", lambda argv: pytest.fail("a baseline was started"))
    assert cli.main(["baseline", "watch", "--help"]) == 0


def test_the_usage_lists_the_watchers_and_the_logs(capsys):
    cli.main(["--help"])
    out = capsys.readouterr().out
    for words in ("watch", "baseline watch", "server logs"):
        assert f"\n  {words} " in out, words


def test_every_server_option_names_a_parameter_the_script_has():
    declared = cli.SERVER_SCRIPT.read_text(encoding="utf-8").split("param(", 1)[1]
    for spelling in cli.SERVER_OPTIONS.values():
        assert f"${spelling[1:]}" in declared, spelling


def test_an_unknown_server_option_never_runs_the_script(monkeypatch, capsys):
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: pytest.fail("the script was run"))
    assert cli.main(["server", "start", "--keyfile", "k"]) == 2
    assert "unknown server option '--keyfile'" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["server", "--help"], ["server", "start", "--help"], ["server", "stop", "-h"]])
def test_asking_the_server_for_help_never_runs_the_script(argv, monkeypatch, capsys):
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: pytest.fail("the script was run"))
    assert cli.main(argv) == 0
    assert "usage: evallab server" in capsys.readouterr().out


@pytest.mark.parametrize("argv, code", [([], 2), (["--help"], 0), (["server"], 2), (["pin"], 2), (["pin", "--help"], 0),
                                        (["nothing"], 2), (["server", "nothing"], 2)])
def test_incomplete_and_unknown_commands_print_usage(argv, code, capsys):
    assert cli.main(argv) == code
    assert "usage: evallab" in capsys.readouterr().out


def test_dispatching_imports_only_what_the_command_needs():
    code = "import sys, evallab.cli; print([m for m in sys.modules if m.startswith('evallab.') and m not in " \
           "('evallab.cli', 'evallab.paths')])"
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_python_dash_m_is_the_same_command():
    done = subprocess.run([sys.executable, "-m", "evallab", "--help"], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0 and done.stdout.startswith("usage: evallab <command>")


def test_the_console_script_points_at_the_dispatcher():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["scripts"] == {"evallab": "evallab.cli:main"}
