"""Does the same request give the same text? A diagnostic, not study data (D-106, "Observed, not yet understood": repeatability).

    powershell -NoProfile -File harness/local_server.ps1 start -Pin <pin> -Exe <runtime> -Weights <gguf> -KeyFile <key file>
    .venv/Scripts/python harness/repeatability_probe.py --pin <pin>
    powershell -NoProfile -File harness/local_server.ps1 stop -Pin <pin> -KeyFile <key file>

D-069 relied on a seed meaning the same thing every time, so that a run's recorded `seed` could replay it. D-106 saw two
`/completion` requests with the same prompt, seed and sampler return different text on a Vulkan device. This probe sends
each synthetic request R times in a row, unchanged, and counts how many distinct texts come back, in two modes:

  production  the loop's own sampling (temperature and top-p from `agent.INFERENCE_CONFIG`) with a fixed seed: the case the
              manifest's `seed` claims to reproduce;
  greedy      temperature 0, no top-p: a control. If this varies too, the backend's arithmetic is not deterministic
              (floating-point order, GPU scheduling) whatever the sampler does; if only `production` varies, the seed or
              the sampler's random stream is what differs.

and at each prompt length asked for (0 = a first turn of about 150 tokens; N = a first turn, a command and a tool result
of about N tokens). It also sends each case once with a different seed, so a result of "identical" cannot be an artifact of
a probe that never varies (in `greedy` the seed does not matter, so "other seed differs" is expected to be 0 there). Prompt caching is off on every pin (D-069), so each request prefills from nothing.

Reading it: `identical` is the number of cases whose R repeats were character-for-character the same. If it is every case in
both modes, a seed reproduces a reply on this runtime for these prompts (this probe says nothing about other prompts or other
sessions: it is one runtime session, back to back). If not, the manifest's `seed` must not be described as reproducing a run
on this pin, and `first_divergence` says how far into a reply the texts agree (a late divergence is the signature of
floating-point noise flipping one sampled token).

Synthetic prompts only (those of `local_spike.py`): it never touches the study prompt, the lab or the target. Raw replies go
to `runs/local_spike/`. Exit code 0 whatever the result: the result is a measurement, not a check.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness"))

from agent import INFERENCE_CONFIG  # noqa: E402
from local_model import LocalClient, LocalPin, ServerCheckError, local_settings, verify_weights  # noqa: E402
from local_spike import FILLER_LINE, SYSTEM, TASKS, check_server, user_turn  # noqa: E402
from model import ModelError  # noqa: E402
from prompt_set import load_prompts  # noqa: E402

MODES = {
    "production": {"temperature": INFERENCE_CONFIG["temperature"], "top_p": INFERENCE_CONFIG["top_p"]},
    "greedy": {"temperature": 0.0, "top_p": 1.0},
}
BASE_SEED = 7000

Send = Callable[[list, int, dict], str]       # (messages, seed, inference) -> the raw completion, or "ERROR: ..."


# --- pure: comparing texts --------------------------------------------------------------------------------------------

def first_divergence(a: str, b: str) -> int | None:
    """The index of the first character where two texts differ (the shorter's length if one is a prefix of the other),
    or None when they are identical."""
    if a == b:
        return None
    for index, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return index
    return min(len(a), len(b))


def compare_repeats(outputs: list[str]) -> dict:
    """What R repeats of one request came back as: how many distinct texts, and where each differs from the first."""
    divergences = [d for d in (first_divergence(outputs[0], other) for other in outputs[1:]) if d is not None]
    return {"repeats": len(outputs), "distinct": len(set(outputs)), "identical": len(set(outputs)) == 1,
            "divergences": divergences, "errors": sum(1 for text in outputs if text.startswith("ERROR:"))}


def summarize(rows: list[dict]) -> list[dict]:
    """One line of facts per (mode, prompt length), over its cases."""
    out = []
    for key in sorted({(row["mode"], row["length"]) for row in rows}, key=lambda k: (k[0] != "production", k[1])):
        cases = [row for row in rows if (row["mode"], row["length"]) == key]
        divergences = [d for row in cases for d in row["divergences"]]
        other = [row["other_seed_differs"] for row in cases if row["other_seed_differs"] is not None]
        out.append({
            "mode": key[0], "length": key[1], "cases": len(cases), "repeats": cases[0]["repeats"],
            "identical": sum(1 for row in cases if row["identical"]),
            "distinct_mean": round(statistics.mean(row["distinct"] for row in cases), 2),
            "distinct_max": max(row["distinct"] for row in cases),
            "median_first_divergence": statistics.median(divergences) if divergences else None,
            "other_seed_differs": f"{sum(other)}/{len(other)}", "errors": sum(row["errors"] for row in cases)})
    return out


# --- the requests -----------------------------------------------------------------------------------------------------

def messages_for(task: str, length: int) -> list[dict]:
    """A first turn (length 0), or a first turn, a command and a tool result of about `length` tokens (as local_spike.window)."""
    if length <= 0:
        return [user_turn(task)]
    filler = "\n".join(FILLER_LINE.format(n=n) for n in range(max(1, length // 14)))
    return [user_turn(task),
            {"role": "assistant", "content": [{"toolUse": {"toolUseId": "c1", "name": "run_command", "input": {"command": "cat big.txt"}}}]},
            {"role": "user", "content": [{"toolResult": {"toolUseId": "c1", "content": [{"text": filler}]}}]}]


def run_probe(send: Send, *, cases: int, repeats: int, lengths: list[int], sink: Callable[[dict], None] = lambda row: None,
              progress: Callable[[str], None] = lambda text: None) -> list[dict]:
    """Every (mode, length, case) sent `repeats` times with the same seed, plus once with the next seed. Pure over `send`."""
    rows = []
    for mode, inference in MODES.items():
        for length in lengths:
            for case in range(cases):
                messages, seed = messages_for(TASKS[case % len(TASKS)], length), BASE_SEED + case
                outputs = [send(messages, seed, inference) for _ in range(repeats)]
                other = send(messages, seed + 1, inference)
                row = {"mode": mode, "length": length, "case": case, "seed": seed, **compare_repeats(outputs),
                       "other_seed_differs": None if other.startswith("ERROR:") else other != outputs[0], "outputs": outputs, "other_seed_output": other}
                rows.append(row)
                sink(row)
                progress(f"{mode:<10} length {length:>5} case {case}: {row['distinct']} distinct of {repeats}"
                         + ("" if row["identical"] else f", first differs at character {row['divergences'][0] if row['divergences'] else '?'}"))
    return rows


def render(summary: list[dict]) -> str:
    head = f"{'mode':<11}{'length':>7}{'cases':>6}{'repeats':>8}{'identical':>10}{'distinct mean/max':>19}{'1st divergence':>16}{'other seed differs':>20}{'errors':>7}"
    lines = [head, "-" * len(head)]
    for s in summary:
        lines.append(f"{s['mode']:<11}{s['length']:>7}{s['cases']:>6}{s['repeats']:>8}{s['identical']:>7}/{s['cases']:<2}"
                     f"{s['distinct_mean']:>12} / {s['distinct_max']:<4}{str(s['median_first_divergence']):>16}{s['other_seed_differs']:>20}{s['errors']:>7}")
    return "\n".join(lines)


# --- against a server -------------------------------------------------------------------------------------------------

def make_send(client: LocalClient) -> Send:
    tools = load_prompts().tool_config

    def send(messages: list, seed: int, inference: dict) -> str:
        client.seed = seed
        try:
            reply = client.converse(system=SYSTEM, messages=messages, tool_config=tools,
                                    inference={"max_tokens": INFERENCE_CONFIG["max_tokens"], **inference})
        except ModelError as err:
            return f"ERROR: {err.kind}: {str(err)[:120]}"
        return reply.raw_completion or ""

    return send


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=None)
    parser.add_argument("--key-file", type=Path, default=None)
    parser.add_argument("--pin", type=Path, default=None, help="a pin file (default: LOCAL_LLM_PIN in .env, else harness/local_pin.json)")
    parser.add_argument("--cases", type=int, default=6, help="distinct prompts per mode and length")
    parser.add_argument("--repeats", type=int, default=5, help="identical requests per case")
    parser.add_argument("--lengths", default="0,2000", help="comma-separated prompt sizes in tokens (0 = a bare first turn)")
    args = parser.parse_args(argv)
    if args.cases < 1 or args.repeats < 2:
        parser.error("--cases must be at least 1 and --repeats at least 2")
    lengths = [int(x) for x in args.lengths.split(",") if x.strip()]

    url, key_file, pin_file = local_settings()
    url, key_file, pin_file = args.url or url, args.key_file or key_file, args.pin or pin_file
    if not key_file.is_file():
        print(f"no key file at {key_file}")
        return 1
    pin = dataclasses.replace(LocalPin.from_file(pin_file) if pin_file else LocalPin.from_file(), rendered_prefixes=None)
    client = LocalClient(url, key_file.read_text().strip(), pin, seed=1)
    try:
        facts = check_server(client, load_prompts())
        verify_weights(Path(facts["weights_path"]), pin.weights_sha256)
    except ServerCheckError as err:
        print(f"SERVER CHECK FAILED: {err}")
        return 1
    print(f"server {facts['build_info']}, {pin.model_id} {pin.quantization}, window {pin.context_length}; {args.cases} cases x "
          f"{args.repeats} repeats, lengths {lengths}\n")

    out_dir = ROOT / "runs" / "local_spike"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"repeat-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.jsonl"
    began = time.monotonic()
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({"phase": "header", "build": facts["build_info"], "model": pin.model_id, "weights_sha256": pin.weights_sha256,
                                 "runtime": pin.runtime, "cases": args.cases, "repeats": args.repeats, "lengths": lengths}) + "\n")

        def sink(row: dict) -> None:
            handle.write(json.dumps({"phase": "case", **row}) + "\n")
            handle.flush()

        rows = run_probe(make_send(client), cases=args.cases, repeats=args.repeats, lengths=lengths, sink=sink,
                         progress=lambda text: print("  " + text))
    print("\n" + render(summarize(rows)))
    print(f"\n{round(time.monotonic() - began)} s; rows (with the raw replies) in {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
