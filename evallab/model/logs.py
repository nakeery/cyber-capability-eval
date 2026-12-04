"""Show the model server's log (D-111).

    evallab server logs                  # the last 40 lines of server.err.log
    evallab server logs --follow         # and keep printing what is added (Ctrl+C stops)
    evallab server logs --out            # server.out.log instead

The logs sit beside the server's API key file, where scripts/local_server.ps1 writes them, so this looks where `.env`
and the default key location say (D-110). Reading only: the file is never held open between reads.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

from evallab.env import load_env
from evallab.model import local
from evallab.paths import ROOT

DEFAULT_LINES = 40
POLL_SECONDS = 1.0
HEAD_BYTES = 256          # a rewritten log is told from a grown one by whether its first bytes changed
# Terminal escape sequences, then any control character but tab and newline: a log must not repaint the terminal.
CONTROL = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|.)|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def server_dir(key_file: Path | None, env: dict) -> Path:
    """The folder the script writes the logs to: the key file's, in the order the command itself picks one."""
    if key_file is None:
        if not env.get("LOCAL_LLM_KEY_FILE") and os.environ.get("LOCAL_LLM_ROOT"):
            return Path(os.environ["LOCAL_LLM_ROOT"]) / "server"
        key_file = local.local_settings(env)[1]
    return Path(key_file).parent


def clean(data: bytes) -> str:
    return CONTROL.sub("", data.decode("utf-8", errors="replace").replace("\r\n", "\n"))


def last_lines(data: bytes, count: int) -> str:
    lines = clean(data).splitlines(keepends=True)
    return "".join(lines[-count:]) if count else ""


class Follower:
    """What was added to a log since the last call, whole lines only. A log that a restart rewrote is read from its
    start again."""

    def __init__(self, path: Path, data: bytes) -> None:
        self.path = path
        self.offset = data.rfind(b"\n") + 1      # an unfinished last line is printed once it is whole
        self.head = data[:HEAD_BYTES]

    def read(self) -> tuple[bool, str]:
        """(was it rewritten, the new text)."""
        try:
            data = self.path.read_bytes()
        except OSError:                          # between a stop and a start, or briefly locked
            return False, ""
        rewritten = len(data) < self.offset or not data.startswith(self.head)
        if rewritten:
            self.offset = 0
        self.head = data[:HEAD_BYTES]
        end = data.rfind(b"\n") + 1
        added, self.offset = data[self.offset:end], max(self.offset, end)
        return rewritten, clean(added)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evallab server logs", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lines", type=int, default=DEFAULT_LINES, help=f"how many of the last lines (default {DEFAULT_LINES})")
    parser.add_argument("--follow", action="store_true", help="keep printing what is added")
    parser.add_argument("--out", action="store_true", help="server.out.log instead of server.err.log")
    parser.add_argument("--key-file", type=Path, default=None, help="the key file the server was started with, if not .env's")
    args = parser.parse_args(argv)
    if args.lines < 0:
        parser.error("--lines cannot be negative")

    env = {**load_env(ROOT / ".env.example"), **load_env(ROOT / ".env")}
    path = server_dir(args.key_file, env) / ("server.out.log" if args.out else "server.err.log")
    if not path.is_file():
        print(f"no log at {path}\nThe logs sit beside the API key file; `evallab server start` writes them.")
        return 1
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")     # a console that cannot show a character must not end the command
    data = path.read_bytes()
    print(f"==> {path}", flush=True)
    print(last_lines(data, args.lines), end="", flush=True)
    if not args.follow:
        return 0
    follower = Follower(path, data)
    try:
        while True:
            time.sleep(POLL_SECONDS)
            rewritten, text = follower.read()
            if rewritten:
                print("\n==> the log was rewritten (a new server start)")
            print(text, end="", flush=True)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
