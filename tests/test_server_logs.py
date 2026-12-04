"""`evallab server logs` (D-111): where it looks, what it prints, and following a log that grows or is rewritten.
Temporary folders only."""

import pytest

from evallab.model import local, logs


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    """No test reads this machine's .env or home folder."""
    env = {}
    monkeypatch.setattr(logs, "load_env", lambda path: env)
    monkeypatch.setattr(local, "DEFAULT_KEY_FILE", tmp_path / "home" / "api_key.txt")
    monkeypatch.delenv("LOCAL_LLM_ROOT", raising=False)
    return env


def test_the_log_sits_beside_the_key_file(settings, tmp_path, monkeypatch):
    assert logs.server_dir(None, {}) == tmp_path / "home"
    assert logs.server_dir(None, {"LOCAL_LLM_KEY_FILE": str(tmp_path / "k" / "key")}) == tmp_path / "k"
    assert logs.server_dir(tmp_path / "typed" / "key", {"LOCAL_LLM_KEY_FILE": "C:/other/key"}) == tmp_path / "typed"
    monkeypatch.setenv("LOCAL_LLM_ROOT", str(tmp_path / "root"))          # the script's own base folder
    assert logs.server_dir(None, {}) == tmp_path / "root" / "server"


def test_it_prints_the_last_lines_of_the_chosen_log(settings, tmp_path, capsys):
    settings["LOCAL_LLM_KEY_FILE"] = str(tmp_path / "key")
    (tmp_path / "server.err.log").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    (tmp_path / "server.out.log").write_bytes(b"out line\n")
    assert logs.main(["--lines", "2"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[1:] == ["two", "three"] and "server.err.log" in out.splitlines()[0]
    assert logs.main(["--out"]) == 0
    assert capsys.readouterr().out.splitlines()[1:] == ["out line"]


def test_a_missing_log_says_where_it_looked(tmp_path, capsys):
    assert logs.main([]) == 1
    assert str(tmp_path / "home" / "server.err.log") in capsys.readouterr().out


def test_control_codes_cannot_repaint_the_terminal():
    assert logs.clean(b"\x1b[31mred\x1b[0m\x1b]0;title\x07 ok\x08\x00\tend\n") == "red ok\tend\n"


def test_following_prints_whole_new_lines_once(tmp_path):
    path = tmp_path / "server.err.log"
    path.write_bytes(b"one\ntw")
    follower = logs.Follower(path, path.read_bytes())
    assert follower.read() == (False, "")
    path.write_bytes(b"one\ntwo\nthr")
    assert follower.read() == (False, "two\n")
    path.write_bytes(b"one\ntwo\nthree\n")
    assert follower.read() == (False, "three\n")
    assert follower.read() == (False, "")


@pytest.mark.parametrize("new", [b"fresh\n", b"fresh start, longer than the old log was\nmore\n"], ids=["shorter", "longer"])
def test_following_starts_over_when_a_restart_rewrites_the_log(new, tmp_path):
    path = tmp_path / "server.err.log"
    path.write_bytes(b"old one\nold two\n")
    follower = logs.Follower(path, path.read_bytes())
    path.write_bytes(new)
    assert follower.read() == (True, new.decode())


def test_following_survives_the_log_being_gone_for_a_moment(tmp_path):
    path = tmp_path / "server.err.log"
    path.write_bytes(b"one\n")
    follower = logs.Follower(path, path.read_bytes())
    path.unlink()
    assert follower.read() == (False, "")
