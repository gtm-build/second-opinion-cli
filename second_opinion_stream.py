#!/usr/bin/env python3
"""second_opinion_stream.py: one streamed cold read from Kimi, for reviews that outrun a single wait.

Every Kimi model this tool offers always reasons, with effort "max" by default, so a long review can take a long time. An
unstreamed call sends nothing until it is done, so it hits a read timeout and shows no progress. Streamed, the
reasoning and the answer land on disk as they arrive, and a progress line goes to a log you can watch.

Dry run by default: it prints what it would send, the paths, a cost ceiling and the watch line. Add --execute to make
the paid call. The key comes from the MOONSHOT_API_KEY environment variable and is never printed.

Exit codes: 0 a complete answer was written to --out; 1 the call failed, the answer was empty, the finish reason was
not "stop" or the usage row could not be written; 2 bad arguments; 3 no key. --out is written only for a complete answer; otherwise the partial answer and
the reasoning stay in the work folder. The usage row is logged before --out is written whenever a usage chunk arrived,
including when the stream broke after it.

  python second_opinion_stream.py --prompt draft.md --out review.md [--model kimi] [--execute]
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import second_opinion as core  # noqa: E402

EXIT_FAILED = 1
STREAM_TIMEOUT_S = 600

# Request parameters from https://platform.kimi.ai/docs/api/chat, read 2026-11-04. reasoning_effort is "low", "high" or
# "max", default "max". max_completion_tokens "defaults to 131072" for K3 series models. stream_options.include_usage
# adds the final usage chunk, the only place the cache read and write counts arrive when streaming.
K3_DEFAULT_BUDGET = 131072


def watch_line(path: Path) -> str:
    return f'Get-Content "{path}" -Tail 3 -Wait' if os.name == "nt" else f'tail -f "{path}"'


def main() -> int:
    core.utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prompt", required=True, help="prompt file (UTF-8)")
    ap.add_argument("--out", required=True, help="where the verbatim answer is written; refused if it already exists")
    ap.add_argument("--model", choices=list(core.ALWAYS_REASONING), default="kimi")
    ap.add_argument("--effort", choices=["low", "high", "max"], default="max", help="reasoning_effort")
    ap.add_argument("--budget", type=int, default=K3_DEFAULT_BUDGET,
                    help="max_completion_tokens, reasoning included")
    ap.add_argument("--work", help="folder for the progress log and the partial files (default: next to --out, "
                                   "in a folder named <out stem>.work)")
    ap.add_argument("--every", type=int, default=30, help="seconds between progress lines")
    ap.add_argument("--usage-log", help="usage log path; wins over SECOND_OPINION_USAGE_LOG")
    ap.add_argument("--execute", action="store_true", help="send the call; without it nothing is sent")
    args = ap.parse_args()

    prompt_path, out = Path(args.prompt), Path(args.out)
    work = Path(args.work) if args.work else out.with_name(out.stem + ".work")
    progress_log = work / "progress.log"
    part_answer = work / "answer.partial.md"
    part_reason = work / "reasoning.partial.md"
    log_path = core.usage_log_path(args.usage_log)

    cfg = core.PROVIDERS[args.model]
    rates = core.rates_for(args.model)
    key = os.environ.get(rates["key_env"], "")
    if not prompt_path.exists():
        print(f"prompt file not found: {prompt_path}")
        return core.EXIT_BAD_ARGS
    prompt = prompt_path.read_text(encoding="utf-8")
    est_in = len(prompt.encode("utf-8")) // 4
    ceiling = core.estimate_cost(rates, False, est_in, args.budget, 0, 0)

    print(f"model {cfg['model']}, reasoning_effort {args.effort}, max_completion_tokens {args.budget:,}, streamed")
    print(f"key present: {bool(key)}; prompt {prompt_path} ({len(prompt):,} chars, about {est_in:,} tokens at "
          f"4 bytes per token)")
    print("cost ceiling: unknown (price unconfirmed)" if ceiling is None
          else f"cost ceiling: USD {ceiling:.2f} (estimated input plus the full budget)")
    print(core.price_note(rates))
    print(f"answer -> {out}")
    print(f"progress log -> {progress_log}")
    print("watch line (elapsed seconds, reasoning size and answer size, live):")
    print(f"  {watch_line(progress_log)}")
    for p in (out, progress_log, part_answer, part_reason):
        if p.exists():
            print(f"{p} exists; move it aside first, this script never overwrites")
            return core.EXIT_BAD_ARGS
    if not args.execute:
        print("DRY RUN: nothing sent.")
        return core.EXIT_OK
    if not key:
        print(f"no key: set the {rates['key_env']} environment variable")
        return core.EXIT_SKIPPED
    work.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)  # before the paid call, not after it

    def progress(line: str) -> None:
        print(line, flush=True)
        with progress_log.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")

    payload = {"model": cfg["model"], "messages": [{"role": "user", "content": prompt}],
               "max_completion_tokens": args.budget, "reasoning_effort": args.effort,
               "stream": True, "stream_options": {"include_usage": True}}
    req = urllib.request.Request(cfg["base"], data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    started = datetime.now(timezone.utc)
    progress(f"{started:%H:%M:%S} UTC started | {cfg['model']} | effort {args.effort} | budget {args.budget:,}")
    answer, reasoning, usage, finish, broke = [], [], None, None, None
    last = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=STREAM_TIMEOUT_S) as r, \
                part_answer.open("w", encoding="utf-8") as fa, part_reason.open("w", encoding="utf-8") as fr:
            for raw in r:
                line = raw.decode("utf-8").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for ch in chunk.get("choices", []):
                    d = ch.get("delta", {})
                    if d.get("reasoning_content"):
                        reasoning.append(d["reasoning_content"])
                        fr.write(d["reasoning_content"])
                        fr.flush()
                    if d.get("content"):
                        answer.append(d["content"])
                        fa.write(d["content"])
                        fa.flush()
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
                if time.monotonic() - last > args.every:
                    last = time.monotonic()
                    el = (datetime.now(timezone.utc) - started).total_seconds()
                    progress(f"{el:5.0f} s | reasoning {sum(map(len, reasoning)):,} chars | "
                             f"answer {sum(map(len, answer)):,} chars")
    except urllib.error.HTTPError as e:
        broke = f"HTTP {e.code}: {core.scrub(e.read().decode('utf-8', errors='replace')[:600], key)}"
    except Exception as e:
        broke = (f"STREAM BROKE: {type(e).__name__}: {core.scrub(str(e), key)}. "
                 f"Partials kept: {part_answer}, {part_reason}")
    if broke:
        progress(broke)

    secs = (datetime.now(timezone.utc) - started).total_seconds()
    text = "".join(answer)
    logged = True
    if usage:
        # Logged before anything else is reported or written: the call was billed whatever happens next. A log that
        # cannot be written must not cost the answer, so the run carries on and reports the failure at the end.
        reply = core.summarise(args.model, {"choices": [{"message": {"content": text}}], "usage": usage}, False)
        try:
            core.log_usage(log_path, args.model, reply, False)
        except Exception as e:
            logged = False
            progress(f"USAGE ROW NOT WRITTEN to {log_path}: {type(e).__name__}: {e}")
        cost_line = (f"Tokens in {reply.tokens_in}, out {reply.tokens_out}, cache hit {reply.tokens_cache_hit}, "
                     f"cache write {reply.tokens_cache_write}. {core.cost_text(reply.cost).capitalize()}.")
    else:
        cost_line = "No usage chunk arrived, so the cost is not known from the stream; check the Moonshot console."
    if broke:
        progress(f"{secs:5.0f} s | FAILED | finish {finish} | {cost_line}")
        return EXIT_FAILED
    progress(f"{secs:5.0f} s | DONE | finish {finish} | answer {len(text):,} chars | "
             f"reasoning {sum(map(len, reasoning)):,} chars | {cost_line}")
    progress(core.price_note(rates))
    if not text.strip():
        progress("EMPTY ANSWER: nothing written to --out. Partials kept in the work folder.")
        return EXIT_FAILED
    if not core.finished_normally(finish):
        # "length" means the budget ran out.
        progress(f"REFUSED: finish reason {finish}, not stop, so the answer may be cut off. Nothing written to --out; "
                 f"the partial answer is kept in {part_answer}.")
        return EXIT_FAILED
    header = (f"# {cfg['display']} cold read, {started:%Y-%m-%d %H:%M} UTC\n\n"
              f"Model `{cfg['model']}`, reasoning effort {args.effort}, one streamed call, {secs:.0f} s. {cost_line} "
              f"Finish reason: {finish}. Prompt: `{prompt_path.name}`.\nThe reply below is the model's answer, "
              f"verbatim; its reasoning is kept apart in `{part_reason}`.\n\n---\n\n")
    body = header + text.rstrip() + "\n"
    out.write_text(body, encoding="utf-8")
    ok = out.read_text(encoding="utf-8") == body
    progress(f"WRITTEN {out} | read back identical: {ok}")
    return core.EXIT_OK if ok and logged else EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
