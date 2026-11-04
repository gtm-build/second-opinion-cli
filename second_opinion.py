#!/usr/bin/env python3
"""second_opinion.py: send a draft, plan or code to a non-Claude model for a cold read.

It prints the reply, the token counts, a cost estimate and the price state: peak, off-peak, flat, free or paid, the
date the price was read from the vendor's page, and that page's link. Each call adds one line to a usage log, so
--summary can show the last 30 days. The log holds token counts and cost. It never holds the prompt or the reply.

Models (--model):
  deepseek        DeepSeek V4 Pro, peak and off-peak prices
  deepseek-flash  DeepSeek V4.1 Flash, peak and off-peak prices
  gemini          Gemini 3.5 Flash-Lite, free or paid (see SECOND_OPINION_GEMINI_TIER)
  kimi            Kimi K3.1 Pro, flat price, runs through second_opinion_stream.py
  kimi-k3         Kimi K3, flat price, runs through second_opinion_stream.py
  all             deepseek and gemini, then the saved prompt and command for kimi

Usage:
  python second_opinion.py --model deepseek "critique this plan: ..."
  python second_opinion.py --model all "cold read this: ..."
  type draft.md | python second_opinion.py --model gemini -
  cat draft.md | python second_opinion.py --model gemini -
  python second_opinion.py --model deepseek --max-tokens 8000 "review: ..."
  python second_opinion.py --summary

Settings (environment variables only; this tool reads no key file):
  DEEPSEEK_API_KEY            key for deepseek and deepseek-flash
  MOONSHOT_API_KEY            key for kimi and kimi-k3
  GEMINI_API_KEY              key for gemini
  SECOND_OPINION_GEMINI_TIER  free (default) or paid; decides which Gemini rates the cost line uses
  SECOND_OPINION_USAGE_LOG    usage log path; --usage-log wins over it; default ~/.second-opinion/usage.jsonl

Every Kimi model this tool offers always reasons, so this script makes no Kimi call. A plain call shows nothing until it ends,
can take a long time, and can spend its whole budget on reasoning and still bill. The script saves the prompt and
prints the second_opinion_stream.py command instead. That script's dry run prints a cost ceiling first.

The usage row is written before the reply prints, because the call was billed whatever happens next. Output is
printed as UTF-8 whatever the console code page.

Exit codes: 0 every call answered with finish "stop"; 2 bad arguments; 3 a key was missing, that call skipped; 4 a call
failed (HTTP or network error, or the usage row could not be written); 5 a paid answer was empty or its finish reason
was not "stop" (usage row logged); 6 refused before any call. With --model all the highest code wins, and the kimi
step does not change it.
"""
import argparse
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

USAGE_LOG_ENV = "SECOND_OPINION_USAGE_LOG"
GEMINI_TIER_ENV = "SECOND_OPINION_GEMINI_TIER"
STREAM_SCRIPT = Path(__file__).resolve().parent / "second_opinion_stream.py"
DEFAULT_TIMEOUT_S = 120

EXIT_OK, EXIT_BAD_ARGS, EXIT_SKIPPED, EXIT_CALL_FAILED, EXIT_NOT_ANSWERED, EXIT_REFUSED = 0, 2, 3, 4, 5, 6

# Prices are USD per 1M tokens. Each row names the page it was read from and the date it was read. Vendors change
# prices without notice, so treat a row as true on its "as_of" date only.
#
# A row with state UNCONFIRMED gets no cost figure at all. The tool prints "cost unknown" and logs null, because a
# price nobody could confirm must never be shown as a number, and above all never as $0.
CONFIRMED, UNCONFIRMED = "confirmed", "unconfirmed"

DEEPSEEK_PRICES = "https://api-docs.deepseek.com/quick_start/pricing"
KIMI_PRICES = "https://platform.kimi.ai/docs/pricing/chat"
GEMINI_PRICES = "https://aistudio.google.com/docs/pricing"


def flat_rates(inp: float, cache_hit: float, out: float) -> dict:
    """A price with no peak hours, stated once, so its peak and off-peak values cannot disagree."""
    return {"in_peak": inp, "in_offpeak": inp, "in_cache_hit_peak": cache_hit, "in_cache_hit_offpeak": cache_hit,
            "out_peak": out, "out_offpeak": out}


# DeepSeek peak hours, from DEEPSEEK_PRICES, read 2026-11-04: 01:00 to 04:00 and 06:00 to 10:00 UTC, Monday to Friday,
# excluding Chinese public holidays. This tool does not know those holidays, so on one it shows peak and overstates
# the cost.
PRICING = {
    "deepseek": {
        # deepseek-v4-pro (version DeepSeek-V4-Pro-0813).
        "in_peak": 1.32, "in_offpeak": 0.66, "in_cache_hit_peak": 0.044, "in_cache_hit_offpeak": 0.022,
        "out_peak": 3.96, "out_offpeak": 1.98, "cache_write": None,
        "has_peak": True, "key_env": "DEEPSEEK_API_KEY",
        "state": CONFIRMED, "as_of": "2026-11-04", "source": DEEPSEEK_PRICES,
    },
    "deepseek-flash": {
        # deepseek-flash (version DeepSeek-V4.1-Flash-1017).
        "in_peak": 0.30, "in_offpeak": 0.15, "in_cache_hit_peak": 0.006, "in_cache_hit_offpeak": 0.003,
        "out_peak": 1.20, "out_offpeak": 0.60, "cache_write": None,
        "has_peak": True, "key_env": "DEEPSEEK_API_KEY",
        "state": CONFIRMED, "as_of": "2026-11-04", "source": DEEPSEEK_PRICES,
    },
    "kimi": {
        # kimi-k3.1-pro. cache_write is the 5-minute rate: the page gives 5m as the default and this tool sends no
        # prompt_cache_options. The 1-hour rate is 4.00.
        **flat_rates(2.00, 0.20, 10.00), "cache_write": 2.00,
        "has_peak": False, "key_env": "MOONSHOT_API_KEY",
        "state": CONFIRMED, "as_of": "2026-11-04", "source": KIMI_PRICES,
    },
    "kimi-k3": {
        # kimi-k3. cache_write is the 5-minute rate, as above. The 1-hour rate is 6.00.
        **flat_rates(3.00, 0.30, 15.00), "cache_write": 3.00,
        "has_peak": False, "key_env": "MOONSHOT_API_KEY",
        "state": CONFIRMED, "as_of": "2026-11-04", "source": KIMI_PRICES,
    },
    "gemini": {
        # gemini-3.5-flash-lite on the free tier: "Free of charge". This row applies unless the tier setting says paid.
        **flat_rates(0.00, 0.00, 0.00), "cache_write": None,
        "has_peak": False, "key_env": "GEMINI_API_KEY",
        "state": CONFIRMED, "as_of": "2026-11-04", "source": GEMINI_PRICES,
    },
}

# gemini-3.5-flash-lite on the paid tier. The page's output price is "including thinking tokens", so tokens_out below
# adds the thinking tokens to the answer tokens.
GEMINI_PAID = {
    **flat_rates(0.30, 0.03, 2.50), "cache_write": None,
    "has_peak": False, "key_env": "GEMINI_API_KEY",
    "state": CONFIRMED, "as_of": "2026-11-04", "source": GEMINI_PRICES,
}

# Endpoints and model IDs, read 2026-11-04.
# DeepSeek: https://api-docs.deepseek.com/ shows https://api.deepseek.com/chat/completions, with no /v1.
# Kimi: https://platform.kimi.ai/docs/api/chat. The K2 models are left out on purpose: https://platform.kimi.ai/docs/models
#   says they are "No longer available to newly registered users" with deprecation expected in late December 2026.
# Gemini: https://aistudio.google.com/docs/deprecations lists gemini-3.5-flash-lite with no shutdown date announced.
#   https://aistudio.google.com/docs/migrate-to-interactions says generateContent "remains fully supported" and shows it
#   with the x-goog-api-key header. The header keeps the key out of URLs, so it cannot reach a log or an error message.
PROVIDERS = {
    "deepseek": {"base": "https://api.deepseek.com/chat/completions",
                 "model": "deepseek-v4-pro", "display": "DeepSeek V4 Pro", "auth": "bearer"},
    "deepseek-flash": {"base": "https://api.deepseek.com/chat/completions",
                       "model": "deepseek-flash", "display": "DeepSeek V4.1 Flash", "auth": "bearer"},
    "kimi": {"base": "https://api.moonshot.ai/v1/chat/completions",
             "model": "kimi-k3.1-pro", "display": "Kimi K3.1 Pro", "auth": "bearer"},
    "kimi-k3": {"base": "https://api.moonshot.ai/v1/chat/completions",
                "model": "kimi-k3", "display": "Kimi K3", "auth": "bearer"},
    "gemini": {"base": "https://generativelanguage.googleapis.com/v1beta/models/"
                       "gemini-3.5-flash-lite:generateContent",
               "model": "gemini-3.5-flash-lite", "display": "Gemini 3.5 Flash-Lite", "auth": "google_header"},
}

# Models the vendor documents as always reasoning, with no way to switch it off. They are refused here before any
# HTTP call and run through the streamed script. https://platform.kimi.ai/docs/api/chat, read 2026-11-04: "The Kimi K3
# series always enables thinking". Not listed: deepseek and deepseek-flash (thinking is on by default but can be
# disabled, https://api-docs.deepseek.com/api/create-chat-completion) and gemini (default "On (minimal)",
# https://aistudio.google.com/docs/thinking). None of the three is sent a thinking switch here.
ALWAYS_REASONING = ("kimi", "kimi-k3")

# Models --model all sends to directly, then the models it hands over as a saved prompt and a command.
ALL_TARGETS = ("deepseek", "kimi", "gemini")


class Reply(NamedTuple):
    text: str
    tokens_in: int
    tokens_out: int
    tokens_cache_hit: int
    tokens_cache_write: int
    cost: float | None


def is_peak_now(now_utc: datetime | None = None) -> bool:
    """DeepSeek peak hours in UTC. Chinese public holidays are not subtracted (see the note above PRICING)."""
    now = now_utc or datetime.now(timezone.utc)
    if now.weekday() >= 5:  # Saturday is 5, Sunday is 6
        return False
    return (1 <= now.hour < 4) or (6 <= now.hour < 10)


def local_time(now_utc: datetime | None = None) -> str:
    """Wall-clock time on this machine, with its zone."""
    return (now_utc or datetime.now(timezone.utc)).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def gemini_tier() -> str:
    return os.environ.get(GEMINI_TIER_ENV, "").strip().lower() or "free"


def rates_for(provider: str) -> dict:
    return GEMINI_PAID if provider == "gemini" and gemini_tier() == "paid" else PRICING[provider]


def price_label(provider: str, is_peak: bool) -> str:
    if provider == "gemini":
        return gemini_tier()
    if PRICING[provider]["has_peak"]:
        return "peak" if is_peak else "off-peak"
    return "flat"


def price_note(rates: dict) -> str:
    return (f"prices as of {rates['as_of']} ({rates['state']}), source {rates['source']}; "
            f"vendors change prices, so check that page")


def cost_text(cost: float | None) -> str:
    return "cost unknown (price unconfirmed)" if cost is None else f"cost ~${cost:.5f}"


def usage_log_path(cli_value: str | None = None) -> Path:
    """The --usage-log flag, then the environment setting, then a file in the user's home folder."""
    chosen = cli_value or os.environ.get(USAGE_LOG_ENV)
    return Path(chosen) if chosen else Path.home() / ".second-opinion" / "usage.jsonl"


def utf8_stdio() -> None:
    """Use UTF-8 whatever the console code page. A non-Latin reply then cannot raise after the call was billed, and a
    UTF-8 draft piped in reaches the model intact. errors="replace" also covers a lone surrogate in a reply."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def scrub(text: str, key: str) -> str:
    """Remove the key from text that is about to be printed, in case a server echoes it back in an error."""
    return text.replace(key, "***") if key else text


def post_json(url: str, headers: dict, payload: dict, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def call_model(provider: str, key: str, prompt: str, max_tokens: int | None, timeout: int) -> dict:
    """One plain call. Without --max-tokens no output budget is sent, so the vendor's default applies.

    Budget names, read 2026-11-04. DeepSeek: max_tokens (https://api-docs.deepseek.com/api/create-chat-completion).
    Gemini: generationConfig.maxOutputTokens
    (https://aistudio.google.com/api-reference/generate-content/generate-content).
    """
    cfg = PROVIDERS[provider]
    if cfg["auth"] == "google_header":
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        if max_tokens:
            payload["generationConfig"] = {"maxOutputTokens": max_tokens}
        return post_json(cfg["base"], {"x-goog-api-key": key}, payload, timeout)
    payload = {"model": cfg["model"], "messages": [{"role": "user", "content": prompt}]}
    if max_tokens:
        payload["max_tokens"] = max_tokens
    return post_json(cfg["base"], {"Authorization": f"Bearer {key}"}, payload, timeout)


def estimate_cost(rates: dict, is_peak: bool, tin: int, tout: int, tcache: int, twrite: int) -> float | None:
    """USD for one call. Input tokens split three ways: cache hits, cache writes and the uncached rest. Kimi's chat page
    says the three "are mutually exclusive and sum to prompt_tokens"."""
    if rates["state"] != CONFIRMED:
        return None
    tier = "peak" if is_peak else "offpeak"
    uncached = max(0, tin - tcache - twrite)
    write_rate = rates[f"in_{tier}"] if rates["cache_write"] is None else rates["cache_write"]
    return (uncached * rates[f"in_{tier}"] + tcache * rates[f"in_cache_hit_{tier}"] + twrite * write_rate
            + tout * rates[f"out_{tier}"]) / 1_000_000.0


def summarise(provider: str, resp: dict, is_peak: bool) -> Reply:
    """Reply text, tokens and cost. Never raises on a missing or null answer: the text comes back "" so the caller
    still logs the billed usage and then refuses the empty answer."""
    if provider == "gemini":
        cand = (resp.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        # A part flagged "thought" is the model's reasoning, not its answer.
        text = "".join(p.get("text") or "" for p in parts if not p.get("thought"))
        usage = resp.get("usageMetadata") or {}
        tin = usage.get("promptTokenCount") or 0
        tout = (usage.get("candidatesTokenCount") or 0) + (usage.get("thoughtsTokenCount") or 0)
        tcache = usage.get("cachedContentTokenCount") or 0
        twrite = 0
    else:
        choice = (resp.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        usage = resp.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        tin = usage.get("prompt_tokens") or 0
        tout = usage.get("completion_tokens") or 0
        # DeepSeek reports prompt_cache_hit_tokens. Kimi reports prompt_tokens_details.cached_tokens.
        tcache = usage.get("prompt_cache_hit_tokens") or details.get("cached_tokens") or 0
        twrite = details.get("cache_write_tokens") or 0
    return Reply(text, tin, tout, tcache, twrite, estimate_cost(rates_for(provider), is_peak, tin, tout, tcache, twrite))


def finish_and_reasoning(provider: str, resp: dict) -> tuple[str | None, str]:
    """The finish reason as the vendor sent it, and any reasoning text. Gemini sends "STOP" in upper case."""
    if provider == "gemini":
        cand = (resp.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        return cand.get("finishReason"), "".join(p.get("text") or "" for p in parts if p.get("thought"))
    choice = (resp.get("choices") or [{}])[0]
    return choice.get("finish_reason"), (choice.get("message") or {}).get("reasoning_content") or ""


def finished_normally(finish) -> bool:
    """True only for "stop". "length" means the budget ran out, so the answer may be cut off."""
    return isinstance(finish, str) and finish.lower() == "stop"


def log_usage(log_path: Path, provider: str, reply: Reply, is_peak: bool) -> None:
    """One line per call: counts and cost only, never the prompt or the reply."""
    rates = rates_for(provider)
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "provider": provider, "model": PROVIDERS[provider]["model"],
        "tokens_in": reply.tokens_in, "tokens_out": reply.tokens_out,
        "tokens_cache_hit": reply.tokens_cache_hit, "tokens_cache_write": reply.tokens_cache_write,
        "is_peak_utc": is_peak, "price_tier": price_label(provider, is_peak),
        "cost_usd": None if reply.cost is None else round(reply.cost, 6),
        "prices_as_of": rates["as_of"], "price_state": rates["state"],
    }
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def stream_command_for(prompt: str, model: str, max_tokens: int | None) -> tuple[Path, str]:
    """Save the prompt to a new folder under the temp dir and return it with the exact streamed command."""
    base = Path(tempfile.gettempdir()) / "second-opinion-prompts"
    base.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-"), dir=base))
    prompt_file = folder / "prompt.md"
    prompt_file.write_text(prompt, encoding="utf-8", newline="")
    cmd = (f'"{sys.executable}" "{STREAM_SCRIPT}" --prompt "{prompt_file}" --out "{folder / "answer.md"}" '
           f"--model {model}")
    if max_tokens:
        cmd += f" --budget {max_tokens}"
    return prompt_file, cmd


def hand_over(targets: list[str], prompt: str, max_tokens: int | None) -> None:
    """Print the streamed route for each always-reasoning model. No HTTP call happens here."""
    for t in targets:
        cfg = PROVIDERS[t]
        print(f"\n[{t}] No call made: {cfg['display']} ({cfg['model']}) always reasons before it answers. A plain "
              f"call shows nothing until it ends, can take a long time, and can spend its whole budget on reasoning "
              f"and still bill, so this script does not make it.")
        prompt_file, cmd = stream_command_for(prompt, t, max_tokens)
        print(f"[{t}] The prompt is saved to {prompt_file}")
        print(f"[{t}] Step 1, the dry run. It sends nothing and prints the cost ceiling and the watch line:")
        print(f"  {cmd}")
        print(f"[{t}] Step 2, the paid call: the same command with --execute added. Point --out where you want the "
              f"review to go.")


def run(provider: str, prompt: str, log_path: Path, max_tokens: int | None, timeout: int) -> int:
    """One plain call. Returns an exit code (see the docstring at the top)."""
    cfg = PROVIDERS[provider]
    rates = rates_for(provider)
    key = os.environ.get(rates["key_env"], "")
    peak = is_peak_now() and rates["has_peak"]
    label = price_label(provider, peak)
    if not key:
        print(f"[{provider}] SKIPPED: set the {rates['key_env']} environment variable")
        return EXIT_SKIPPED
    print(f"\n=== {cfg['display']}  (api id: {cfg['model']}, --model {provider})  "
          f"[{label.upper()}, {local_time()}] ===")
    try:
        resp = call_model(provider, key, prompt, max_tokens, timeout)
        reply = summarise(provider, resp, peak)
        finish, reasoning = finish_and_reasoning(provider, resp)
    except urllib.error.HTTPError as e:
        print(f"[{provider}] HTTP {e.code}: {scrub(e.read().decode(errors='replace')[:400], key)}")
        return EXIT_CALL_FAILED
    except Exception as e:
        print(f"[{provider}] ERROR: {type(e).__name__}: {scrub(str(e), key)}")
        return EXIT_CALL_FAILED
    # The usage row goes in before any of the reply prints: the call was billed whatever happens next.
    logged = True
    try:
        log_usage(log_path, provider, reply, peak)
    except Exception as e:
        logged = False
        print(f"[{provider}] USAGE ROW NOT WRITTEN to {log_path}: {type(e).__name__}: {e}")
    if reply.text.strip():
        print(reply.text)
    print(f"\n--- in={reply.tokens_in} (cache_hit={reply.tokens_cache_hit}) out={reply.tokens_out} | tier={label} | "
          f"{cost_text(reply.cost)} | finish={finish} ---")
    print(f"--- {price_note(rates)} ---")
    if not reply.text.strip():
        spent = f" It returned {len(reasoning):,} characters of reasoning and no answer." if reasoning else ""
        print(f"[{provider}] REFUSED: the answer is EMPTY (finish {finish}).{spent} The call was billed and its "
              f"usage row is logged.")
        return EXIT_NOT_ANSWERED
    if not finished_normally(finish):
        print(f"[{provider}] REFUSED: finish reason {finish}, not stop. The answer above may be cut off; it is not "
              f"a complete reply.")
        return EXIT_NOT_ANSWERED
    return EXIT_OK if logged else EXIT_CALL_FAILED


def summary(log_path: Path) -> None:
    """Print the last 30 days per model from the usage log. Makes no API call."""
    if not log_path.exists():
        print(f"no log yet at {log_path}")
        return
    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    totals: dict[str, dict] = {}
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if datetime.fromisoformat(row["ts"]) < cutoff:
            continue
        t = totals.setdefault(row["provider"], {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost": 0.0, "unpriced": 0})
        t["calls"] += 1
        t["tokens_in"] += row["tokens_in"]
        t["tokens_out"] += row["tokens_out"]
        if row["cost_usd"] is None:
            t["unpriced"] += 1
        else:
            t["cost"] += row["cost_usd"]
    print(f"Last 30 days (since {cutoff:%Y-%m-%d}), estimates from the price table at each call, not a vendor bill:")
    for p, t in sorted(totals.items()):
        unpriced = f"  unpriced_calls={t['unpriced']}" if t["unpriced"] else ""
        print(f"  {p:14s}  calls={t['calls']:4d}  in={t['tokens_in']:8d}  "
              f"out={t['tokens_out']:7d}  cost=${t['cost']:.4f}{unpriced}")
    if not totals:
        print("  (no calls in the window)")


def main() -> int:
    utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", choices=[*PROVIDERS, "all"], help="which model to call")
    ap.add_argument("--summary", action="store_true", help="print the last 30 days from the usage log and exit")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S,
                    help="seconds to wait for the reply (default 120; raise it for a long review)")
    ap.add_argument("--max-tokens", type=int, default=None,
                    help="output budget for the reply; not sent unless given, so the vendor default applies")
    ap.add_argument("--usage-log", help="usage log path; wins over SECOND_OPINION_USAGE_LOG")
    ap.add_argument("prompt", nargs="?", help="prompt text, or '-' to read from stdin")
    args = ap.parse_args()
    log_path = usage_log_path(args.usage_log)
    if args.summary:
        summary(log_path)
        return EXIT_OK
    if not args.model or not args.prompt:
        ap.error("--model and prompt are required unless --summary")
    if args.max_tokens is not None and args.max_tokens < 1:
        ap.error("--max-tokens must be 1 or more")
    if gemini_tier() not in ("free", "paid"):
        ap.error(f"{GEMINI_TIER_ENV} must be free or paid")
    prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    targets = list(ALL_TARGETS) if args.model == "all" else [args.model]
    direct = [t for t in targets if t not in ALWAYS_REASONING]
    streamed = [t for t in targets if t in ALWAYS_REASONING]
    codes = [run(t, prompt, log_path, args.max_tokens, args.timeout) for t in direct]
    hand_over(streamed, prompt, args.max_tokens)
    return max(codes) if codes else EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
