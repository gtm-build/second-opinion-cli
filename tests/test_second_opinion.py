"""Offline tests for second_opinion.py and second_opinion_stream.py.

No case reaches a vendor and no case costs money. Each script run happens in a child process (fake_transport.py) that
replaces urllib.request.urlopen with a fake and blocks sockets, with proxies pointed at a dead local port, a plainly
fake key, and a temp home, temp folder and temp usage log. A few cases call the functions directly with urlopen mocked.

The child's stdout is forced to cp1252, the shape of a Windows console, so the UTF-8 handling is exercised rather than
assumed. The rates below are typed from the vendors' pages, not read from the code, so a changed rate fails a test.

Run from the repo folder: python -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import second_opinion as core  # noqa: E402

COLD = str(REPO / "second_opinion.py")
STREAM = str(REPO / "second_opinion_stream.py")
CHILD = str(Path(__file__).resolve().parent / "fake_transport.py")

FAKE_KEY = "FAKE-KEY-FOR-TESTS-ONLY"
KEY_ENVS = ("DEEPSEEK_API_KEY", "MOONSHOT_API_KEY", "GEMINI_API_KEY")
MOON, DEEP, GEM = "api.moonshot.ai", "api.deepseek.com", "generativelanguage.googleapis.com"
# Japanese and Russian words, built from code points so this file stays plain ASCII.
NONLATIN = "".join(chr(c) for c in (0x65E5, 0x672C, 0x8A9E, 0x20, 0x41F, 0x440, 0x438, 0x432, 0x435, 0x442))
PRICES_READ_ON = "2026-11-04"


class Result:
    pass


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def chat(content, finish="stop", reasoning=None, usage=None):
    msg = {"role": "assistant", "content": content}
    if reasoning is not None:
        msg["reasoning_content"] = reasoning
    return {"choices": [{"index": 0, "message": msg, "finish_reason": finish}],
            "usage": usage or {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}}


def gem(parts, finish="STOP", thoughts=None):
    cand = {"finishReason": finish, "content": {"role": "model"}}
    if parts is not None:
        cand["content"]["parts"] = [{"text": t} for t in parts]
    if thoughts is not None:
        cand["content"].setdefault("parts", []).insert(0, {"text": thoughts, "thought": True})
    return {"candidates": [cand],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}}


def J(match, body):
    return {"match": match, "kind": "json", "body": body}


def sse(content, finish, reasoning="think about it ", usage=True):
    chunks = []
    if reasoning:
        chunks.append({"choices": [{"index": 0, "delta": {"reasoning_content": reasoning}}]})
    if content:
        chunks.append({"choices": [{"index": 0, "delta": {"content": content}}]})
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    if usage is True:
        usage = {"prompt_tokens": 100, "completion_tokens": 60, "total_tokens": 160}
    if usage:
        chunks.append({"choices": [], "usage": usage})
    chunks.append("[DONE]")
    return {"match": MOON, "kind": "sse", "chunks": chunks}


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="test-second-opinion-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def new_case(self):
        return tempfile.mkdtemp(dir=self.base)

    def run_script(self, case, target, argv, replies=(), probe=None, write_probe=None, stdin=None,
                   keys=KEY_ENVS, log_env=True, extra_env=None, piped=None):
        usage = os.path.join(case, "usage.jsonl")
        calls = os.path.join(case, "calls.jsonl")
        marker = os.path.join(case, "order.txt")
        spec = {"target": target, "argv": argv, "replies": list(replies), "calls_file": calls}
        if probe:
            spec["probe"] = {"sentinel": probe, "log": usage, "marker": marker}
        if write_probe:
            spec["write_probe"] = {"target": write_probe, "log": usage, "marker": marker}
        if stdin is not None:
            spec["stdin"] = stdin
        spec_path = os.path.join(case, "spec.json")
        with open(spec_path, "w", encoding="utf-8") as fh:
            json.dump(spec, fh)
        env = dict(os.environ)
        for name in KEY_ENVS + (core.USAGE_LOG_ENV, core.GEMINI_TIER_ENV, "NO_PROXY", "no_proxy"):
            env.pop(name, None)
        env.update({name: FAKE_KEY for name in keys})
        env.update({
            "HOME": case, "USERPROFILE": case, "TEMP": case, "TMP": case, "TMPDIR": case,
            "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
            "http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
            "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0", "PYTHONDONTWRITEBYTECODE": "1",
        })
        if log_env:
            env[core.USAGE_LOG_ENV] = usage
        env.update(extra_env or {})
        p = subprocess.run([sys.executable, CHILD, spec_path], capture_output=True, env=env, cwd=case, timeout=180,
                           input=piped)
        r = Result()
        r.rc, r.case = p.returncode, case
        r.out = p.stdout.decode("utf-8", errors="replace")
        r.err = p.stderr.decode("utf-8", errors="replace")
        r.calls, r.rows = read_jsonl(calls), read_jsonl(usage)
        r.order = None
        if os.path.exists(marker):
            with open(marker, encoding="utf-8") as fh:
                r.order = int(fh.read().strip())
        self.assertNotIn(FAKE_KEY, r.out + r.err, "a key reached the output")
        return r

    def cold(self, argv, replies=(), **kw):
        return self.run_script(self.new_case(), COLD, argv, replies, **kw)

    def short(self, r):
        return "rc=%s calls=%d rows=%d out=%r err=%r" % (r.rc, len(r.calls), len(r.rows), r.out[-500:], r.err[-500:])


class PlainCallTests(Base):
    def test_normal_stop_reply(self):
        r = self.cold(["--model", "deepseek", "review this"], [J(DEEP, chat("REPLY-SENTINEL looks fine."))])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertIn("REPLY-SENTINEL looks fine.", r.out)
        self.assertIn("finish=stop", r.out)
        self.assertEqual(len(r.calls), 1)
        self.assertEqual(r.calls[0]["body"]["model"], "deepseek-v4-pro")
        self.assertEqual(r.calls[0]["url"], "https://api.deepseek.com/chat/completions")
        self.assertEqual(r.calls[0]["headers"]["authorization"], "Bearer " + FAKE_KEY)
        self.assertFalse({"max_tokens", "max_completion_tokens"} & set(r.calls[0]["body"]))
        self.assertEqual(r.calls[0]["timeout"], 120)
        self.assertEqual(len(r.rows), 1)
        self.assertEqual((r.rows[0]["provider"], r.rows[0]["tokens_out"]), ("deepseek", 50))

    def test_output_prints_price_state_date_and_source(self):
        r = self.cold(["--model", "deepseek-flash", "review"], [J(DEEP, chat("OK"))])
        self.assertRegex(r.out, r"tier=(peak|off-peak)")
        self.assertIn("prices as of %s (confirmed)" % PRICES_READ_ON, r.out)
        self.assertIn(core.DEEPSEEK_PRICES, r.out)
        self.assertEqual(r.rows[0]["prices_as_of"], PRICES_READ_ON)
        self.assertEqual(r.rows[0]["price_state"], "confirmed")

    def test_usage_row_holds_no_prompt_and_no_reply(self):
        r = self.cold(["--model", "deepseek", "PROMPT-SENTINEL"], [J(DEEP, chat("ANSWER-SENTINEL"))])
        row = json.dumps(r.rows[0])
        self.assertNotIn("PROMPT-SENTINEL", row)
        self.assertNotIn("ANSWER-SENTINEL", row)

    def test_prompt_from_stdin(self):
        r = self.cold(["--model", "deepseek", "-"], [J(DEEP, chat("OK"))], stdin="STDIN-SENTINEL")
        self.assertEqual(r.calls[0]["body"]["messages"][0]["content"], "STDIN-SENTINEL")

    def test_a_utf8_draft_piped_in_arrives_intact_on_a_cp1252_console(self):
        r = self.cold(["--model", "deepseek", "-"], [J(DEEP, chat("OK"))], piped=NONLATIN.encode("utf-8"))
        self.assertEqual(r.calls[0]["body"]["messages"][0]["content"], NONLATIN)

    def test_empty_answer_fails_and_still_logs(self):
        r = self.cold(["--model", "deepseek", "review"], [J(DEEP, chat("", "length", reasoning="r" * 500))])
        self.assertEqual(r.rc, 5, self.short(r))
        self.assertIn("REFUSED", r.out)
        self.assertIn("EMPTY", r.out)
        self.assertIn("500 characters of reasoning", r.out)
        self.assertEqual(len(r.rows), 1)

    def test_empty_answer_with_finish_stop_fails_on_its_own(self):
        r = self.cold(["--model", "deepseek", "review"], [J(DEEP, chat("   ", "stop"))])
        self.assertEqual(r.rc, 5, self.short(r))
        self.assertIn("EMPTY", r.out)
        self.assertEqual(len(r.rows), 1)

    def test_null_answer_is_refused_with_no_traceback(self):
        r = self.cold(["--model", "deepseek", "review"], [J(DEEP, chat(None, "length"))])
        self.assertEqual(r.rc, 5, self.short(r))
        self.assertEqual(len(r.rows), 1)
        self.assertNotIn("Traceback", r.err)

    def test_finish_length_fails_but_shows_the_partial(self):
        r = self.cold(["--model", "deepseek", "review"], [J(DEEP, chat("PARTIAL-SENTINEL half", "length"))])
        self.assertEqual(r.rc, 5, self.short(r))
        self.assertIn("REFUSED: finish reason length", r.out)
        self.assertIn("PARTIAL-SENTINEL", r.out)
        self.assertEqual(len(r.rows), 1)

    def test_non_latin_reply_prints_on_a_cp1252_stdout(self):
        r = self.cold(["--model", "deepseek", "review"], [J(DEEP, chat(NONLATIN))])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertIn(NONLATIN, r.out)
        self.assertNotIn("Traceback", r.err)
        self.assertEqual(len(r.rows), 1)

    def test_usage_row_is_written_before_the_reply_prints(self):
        r = self.cold(["--model", "deepseek", "review"], [J(DEEP, chat("ORDER-SENTINEL answer"))],
                      probe="ORDER-SENTINEL")
        self.assertEqual(r.order, 1, "usage rows when the reply printed: %r" % r.order)

    def test_max_tokens_deepseek(self):
        r = self.cold(["--model", "deepseek", "--max-tokens", "4096", "review"], [J(DEEP, chat("OK"))])
        self.assertEqual(r.calls[0]["body"]["max_tokens"], 4096)

    def test_max_tokens_gemini(self):
        r = self.cold(["--model", "gemini", "--max-tokens", "4096", "review"], [J(GEM, gem(["OK"]))])
        self.assertEqual(r.calls[0]["body"]["generationConfig"], {"maxOutputTokens": 4096})

    def test_no_max_tokens_sends_no_gemini_budget(self):
        r = self.cold(["--model", "gemini", "review"], [J(GEM, gem(["OK"]))])
        self.assertNotIn("generationConfig", r.calls[0]["body"])

    def test_max_tokens_zero_is_a_bad_argument(self):
        r = self.cold(["--model", "deepseek", "--max-tokens", "0", "review"], [J(DEEP, chat("OK"))])
        self.assertEqual(r.rc, 2, self.short(r))
        self.assertEqual(r.calls, [])

    def test_timeout_reaches_the_call(self):
        r = self.cold(["--model", "deepseek", "--timeout", "900", "review"], [J(DEEP, chat("OK"))])
        self.assertEqual(r.calls[0]["timeout"], 900)

    def test_http_error_exits_nonzero_with_no_usage_row(self):
        r = self.cold(["--model", "deepseek", "review"],
                      [{"match": DEEP, "kind": "http_error", "code": 401, "body": "bad key"}])
        self.assertEqual(r.rc, 4, self.short(r))
        self.assertIn("HTTP 401", r.out)
        self.assertEqual(r.rows, [])

    def test_a_key_echoed_in_an_error_is_scrubbed(self):
        r = self.cold(["--model", "deepseek", "review"],
                      [{"match": DEEP, "kind": "http_error", "code": 401, "body": "bad key " + FAKE_KEY}])
        self.assertIn("bad key ***", r.out)

    def test_missing_argument_is_a_bad_argument(self):
        self.assertEqual(self.cold(["--model", "deepseek"]).rc, 2)

    def test_help_names_the_settings(self):
        r = self.cold(["--help"])
        self.assertEqual(r.rc, 0, self.short(r))
        for word in ("--max-tokens", "--timeout", "--usage-log", "SECOND_OPINION_GEMINI_TIER", "DEEPSEEK_API_KEY"):
            self.assertIn(word, r.out)


class GeminiTests(Base):
    def test_stop_prints_the_answer(self):
        r = self.cold(["--model", "gemini", "review"], [J(GEM, gem(["GEM-SENTINEL ok"], "STOP"))])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertIn("GEM-SENTINEL ok", r.out)

    def test_the_key_goes_in_a_header_never_in_the_url(self):
        r = self.cold(["--model", "gemini", "review"], [J(GEM, gem(["OK"]))])
        self.assertEqual(r.calls[0]["headers"]["x-goog-api-key"], FAKE_KEY)
        self.assertNotIn(FAKE_KEY, r.calls[0]["url"])
        self.assertNotIn("key=", r.calls[0]["url"])

    def test_max_tokens_finish_fails(self):
        r = self.cold(["--model", "gemini", "review"], [J(GEM, gem(["cut"], "MAX_TOKENS"))])
        self.assertEqual(r.rc, 5, self.short(r))
        self.assertIn("MAX_TOKENS", r.out)

    def test_no_parts_is_refused_with_no_traceback(self):
        r = self.cold(["--model", "gemini", "review"], [J(GEM, gem(None, "MAX_TOKENS"))])
        self.assertEqual(r.rc, 5, self.short(r))
        self.assertEqual(len(r.rows), 1)
        self.assertNotIn("Traceback", r.err)

    def test_a_thought_part_is_not_part_of_the_answer(self):
        r = self.cold(["--model", "gemini", "review"], [J(GEM, gem(["ANSWER"], thoughts="THOUGHT-SENTINEL"))])
        self.assertIn("ANSWER", r.out)
        self.assertNotIn("THOUGHT-SENTINEL", r.out)

    def test_free_tier_is_the_default_and_says_so(self):
        r = self.cold(["--model", "gemini", "review"], [J(GEM, gem(["OK"]))])
        self.assertIn("tier=free", r.out)
        self.assertEqual(r.rows[0]["cost_usd"], 0.0)
        self.assertEqual(r.rows[0]["price_tier"], "free")

    def test_paid_tier_uses_the_paid_rates(self):
        r = self.cold(["--model", "gemini", "review"], [J(GEM, gem(["OK"]))],
                      extra_env={core.GEMINI_TIER_ENV: "paid"})
        self.assertIn("tier=paid", r.out)
        self.assertAlmostEqual(r.rows[0]["cost_usd"], (10 * 0.30 + 5 * 2.50) / 1e6, places=6)

    def test_a_mistyped_tier_is_a_bad_argument_not_a_silent_zero(self):
        r = self.cold(["--model", "gemini", "review"], [J(GEM, gem(["OK"]))],
                      extra_env={core.GEMINI_TIER_ENV: "payed"})
        self.assertEqual(r.rc, 2, self.short(r))
        self.assertEqual(r.calls, [])


class KimiHandOverTests(Base):
    def test_kimi_is_refused_with_no_call(self):
        r = self.cold(["--model", "kimi", "PROMPT-SENTINEL review the plan"], [J(MOON, chat("never served"))])
        self.assertEqual(r.rc, 6, self.short(r))
        self.assertEqual(r.calls, [])
        self.assertEqual(r.rows, [])
        self.assertIn("No call made", r.out)
        self.assertIn("always reasons", r.out)

    def test_the_printed_command_runs_as_printed(self):
        r = self.cold(["--model", "kimi", "PROMPT-SENTINEL review the plan"])
        m = re.search(r'"([^"]+)" "([^"]+second_opinion_stream\.py)" --prompt "([^"]+)" --out "([^"]+)" --model kimi',
                      r.out)
        self.assertIsNotNone(m, self.short(r))
        self.assertEqual(m.group(1), sys.executable)
        with open(m.group(3), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "PROMPT-SENTINEL review the plan")
        self.assertTrue(os.path.normcase(m.group(3)).startswith(os.path.normcase(r.case)), m.group(3))
        d = self.run_script(self.new_case(), m.group(2), ["--prompt", m.group(3), "--out", m.group(4),
                                                          "--model", "kimi"])
        self.assertEqual(d.rc, 0, self.short(d))
        self.assertEqual(d.calls, [])

    def test_kimi_k3_is_refused_too(self):
        r = self.cold(["--model", "kimi-k3", "review"])
        self.assertEqual(r.rc, 6, self.short(r))
        self.assertIn("--model kimi-k3", r.out)

    def test_max_tokens_becomes_the_budget(self):
        r = self.cold(["--model", "kimi", "--max-tokens", "9000", "review"])
        self.assertIn("--budget 9000", r.out)
        self.assertEqual(r.calls, [])

    def test_all_calls_deepseek_and_gemini_then_hands_over_kimi(self):
        r = self.cold(["--model", "all", "cold read"], [J(DEEP, chat("DEEP-OK")), J(GEM, gem(["GEM-OK"]))])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertEqual(sorted(c["url"].split("/")[2] for c in r.calls), sorted([DEEP, GEM]))
        self.assertEqual(len(r.rows), 2)
        self.assertIn("DEEP-OK", r.out)
        self.assertIn("GEM-OK", r.out)
        self.assertIn("[kimi] No call made", r.out)
        self.assertIn("second_opinion_stream.py", r.out)

    def test_all_returns_the_highest_code(self):
        r = self.cold(["--model", "all", "cold read"],
                      [{"match": DEEP, "kind": "http_error", "code": 500, "body": "down"}, J(GEM, gem(["GEM-OK"]))])
        self.assertEqual(r.rc, 4, self.short(r))
        self.assertIn("GEM-OK", r.out)

    def test_all_with_max_tokens_reaches_both(self):
        r = self.cold(["--model", "all", "--max-tokens", "4096", "review"],
                      [J(DEEP, chat("OK")), J(GEM, gem(["OK"]))])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertEqual(len(r.calls), 2)


class SettingsTests(Base):
    def test_a_missing_key_skips_the_call_and_names_the_variable(self):
        r = self.cold(["--model", "deepseek", "review"], [J(DEEP, chat("OK"))], keys=())
        self.assertEqual(r.rc, 3, self.short(r))
        self.assertIn("DEEPSEEK_API_KEY", r.out)
        self.assertEqual(r.calls, [])

    def test_a_dotenv_file_is_not_read(self):
        case = self.new_case()
        with open(os.path.join(case, ".env"), "w", encoding="utf-8") as fh:
            fh.write("DEEPSEEK_API_KEY=FAKE-KEY-IN-A-FILE\n")
        r = self.run_script(case, COLD, ["--model", "deepseek", "review"], [J(DEEP, chat("OK"))], keys=())
        self.assertEqual(r.rc, 3, self.short(r))
        self.assertEqual(r.calls, [])

    def test_default_log_is_in_the_home_folder(self):
        case = self.new_case()
        r = self.run_script(case, COLD, ["--model", "deepseek", "review"], [J(DEEP, chat("OK"))], log_env=False)
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertEqual(len(read_jsonl(os.path.join(case, ".second-opinion", "usage.jsonl"))), 1)

    def test_the_env_setting_moves_the_log(self):
        case = self.new_case()
        target = os.path.join(case, "elsewhere", "my-usage.jsonl")
        r = self.run_script(case, COLD, ["--model", "deepseek", "review"], [J(DEEP, chat("OK"))], log_env=False,
                            extra_env={core.USAGE_LOG_ENV: target})
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertEqual(len(read_jsonl(target)), 1)
        self.assertFalse(os.path.exists(os.path.join(case, ".second-opinion")))

    def test_the_flag_beats_the_env_setting(self):
        case = self.new_case()
        target = os.path.join(case, "flag.jsonl")
        r = self.run_script(case, COLD, ["--model", "deepseek", "--usage-log", target, "review"],
                            [J(DEEP, chat("OK"))])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertEqual(len(read_jsonl(target)), 1)
        self.assertEqual(r.rows, [])

    def test_a_usage_log_that_cannot_be_written_fails_the_run(self):
        case = self.new_case()
        target = os.path.join(case, "a-folder")
        os.mkdir(target)
        r = self.run_script(case, COLD, ["--model", "deepseek", "--usage-log", target, "review"],
                            [J(DEEP, chat("OK"))])
        self.assertEqual(r.rc, 4, self.short(r))
        self.assertIn("USAGE ROW NOT WRITTEN", r.out)


class SummaryTests(Base):
    def write_rows(self, case, rows):
        with open(os.path.join(case, "usage.jsonl"), "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")

    def row(self, ts, cost=0.25):
        return {"ts": ts, "provider": "deepseek", "model": "deepseek-v4-pro", "tokens_in": 10, "tokens_out": 5,
                "cost_usd": cost}

    def test_summary_adds_up_the_window_and_makes_no_call(self):
        case = self.new_case()
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=31)).isoformat(timespec="seconds")
        recent = now.isoformat(timespec="seconds")
        self.write_rows(case, [self.row(recent), self.row(recent), self.row(old)])
        r = self.run_script(case, COLD, ["--summary"])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertIn("Last 30 days", r.out)
        self.assertIn("calls=   2", r.out)
        self.assertIn("cost=$0.5000", r.out)
        self.assertEqual(r.calls, [])

    def test_summary_counts_unpriced_calls_apart(self):
        case = self.new_case()
        recent = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.write_rows(case, [self.row(recent, None), self.row(recent)])
        r = self.run_script(case, COLD, ["--summary"])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertIn("unpriced_calls=1", r.out)
        self.assertIn("cost=$0.2500", r.out)

    def test_summary_with_no_log_says_so(self):
        r = self.cold(["--summary"])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertIn("no log yet", r.out)


class StreamTests(Base):
    def stream(self, replies, execute=True, model=None, **kw):
        case = self.new_case()
        prompt = os.path.join(case, "prompt.md")
        with open(prompt, "w", encoding="utf-8") as fh:
            fh.write("review this plan")
        out = os.path.join(case, "answer.md")
        argv = ["--prompt", prompt, "--out", out] + (["--model", model] if model else [])
        argv += ["--execute"] if execute else []
        r = self.run_script(case, STREAM, argv, replies, write_probe=out, **kw)
        r.outfile, r.work = out, os.path.join(case, "answer.work")
        return r

    def read(self, path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_help_names_the_budget_and_effort(self):
        r = self.run_script(self.new_case(), STREAM, ["--help"])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertIn("--budget", r.out)
        self.assertIn("--effort", r.out)

    def test_dry_run_prints_the_ceiling_and_watch_line_and_sends_nothing(self):
        r = self.stream([], execute=False)
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertEqual(r.calls, [])
        self.assertIn("watch line", r.out)
        self.assertIn("-Tail 3 -Wait" if os.name == "nt" else "tail -f", r.out)
        self.assertIn("DRY RUN", r.out)
        self.assertIn("cost ceiling: USD 1.31", r.out)  # 131,072 tokens at 10.00 per 1M, plus a few input tokens
        self.assertIn("prices as of %s (confirmed)" % PRICES_READ_ON, r.out)

    def test_dry_run_with_no_key_reports_it(self):
        r = self.stream([], execute=False, keys=())
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertIn("key present: False", r.out)

    def test_execute_with_no_key_makes_no_call(self):
        r = self.stream([sse("x", "stop")], keys=())
        self.assertEqual(r.rc, 3, self.short(r))
        self.assertEqual(r.calls, [])

    def test_a_missing_prompt_file_is_a_bad_argument(self):
        case = self.new_case()
        r = self.run_script(case, STREAM, ["--prompt", os.path.join(case, "nope.md"), "--out",
                                           os.path.join(case, "a.md")])
        self.assertEqual(r.rc, 2, self.short(r))
        self.assertNotIn("Traceback", r.err)

    def test_an_existing_out_file_is_refused_before_any_call(self):
        case = self.new_case()
        prompt, out = os.path.join(case, "p.md"), os.path.join(case, "a.md")
        for path in (prompt, out):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("x")
        r = self.run_script(case, STREAM, ["--prompt", prompt, "--out", out, "--execute"], [sse("y", "stop")])
        self.assertEqual(r.rc, 2, self.short(r))
        self.assertEqual(r.calls, [])
        self.assertEqual(self.read(out), "x")

    def test_stop_writes_the_answer(self):
        r = self.stream([sse("STREAM-SENTINEL answer", "stop")])
        self.assertEqual(r.rc, 0, self.short(r))
        body = self.read(r.outfile)
        self.assertIn("STREAM-SENTINEL answer", body)
        self.assertIn("Finish reason: stop", body)
        self.assertEqual(len(r.rows), 1)
        self.assertEqual((r.rows[0]["provider"], r.rows[0]["model"]), ("kimi", "kimi-k3.1-pro"))
        self.assertEqual(r.order, 1, "usage rows when --out was written: %r" % r.order)
        b = r.calls[0]["body"]
        self.assertEqual(b["model"], "kimi-k3.1-pro")
        self.assertEqual(b["max_completion_tokens"], 131072)
        self.assertEqual(b["reasoning_effort"], "max")
        self.assertIs(b["stream"], True)
        self.assertEqual(b["stream_options"], {"include_usage": True})
        self.assertNotIn("thinking", b)
        self.assertEqual(r.calls[0]["url"], "https://api.moonshot.ai/v1/chat/completions")

    def test_kimi_k3_can_be_chosen(self):
        r = self.stream([sse("OK", "stop")], model="kimi-k3")
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertEqual(r.calls[0]["body"]["model"], "kimi-k3")

    def test_cache_reads_and_writes_are_priced_apart(self):
        usage = {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100,
                 "prompt_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 300}}
        r = self.stream([sse("OK", "stop", usage=usage)])
        self.assertEqual(r.rc, 0, self.short(r))
        row = r.rows[0]
        self.assertEqual((row["tokens_cache_hit"], row["tokens_cache_write"]), (600, 300))
        self.assertAlmostEqual(row["cost_usd"], (100 * 2.00 + 600 * 0.20 + 300 * 2.00 + 100 * 10.00) / 1e6, places=6)

    def test_a_usage_log_that_cannot_be_written_does_not_cost_the_answer(self):
        folder = self.new_case()
        r = self.stream([sse("KEPT-SENTINEL answer", "stop")], extra_env={core.USAGE_LOG_ENV: folder})
        self.assertEqual(r.rc, 1, self.short(r))
        self.assertIn("USAGE ROW NOT WRITTEN", r.out)
        self.assertIn("KEPT-SENTINEL answer", self.read(r.outfile))

    def test_finish_length_is_refused_and_keeps_the_partial(self):
        r = self.stream([sse("STREAM-PARTIAL half an answer", "length")])
        self.assertEqual(r.rc, 1, self.short(r))
        self.assertIn("REFUSED: finish reason length", r.out)
        self.assertFalse(os.path.exists(r.outfile))
        self.assertEqual(len(r.rows), 1)
        self.assertIn("STREAM-PARTIAL", self.read(os.path.join(r.work, "answer.partial.md")))

    def test_empty_answer_is_refused_and_keeps_the_reasoning(self):
        r = self.stream([sse("", "length", reasoning="x" * 300)])
        self.assertEqual(r.rc, 1, self.short(r))
        self.assertIn("EMPTY ANSWER", r.out)
        self.assertFalse(os.path.exists(r.outfile))
        self.assertEqual(len(r.rows), 1)
        self.assertEqual(self.read(os.path.join(r.work, "reasoning.partial.md")), "x" * 300)

    def test_empty_answer_with_finish_stop_is_refused(self):
        r = self.stream([sse("", "stop", reasoning="y" * 50)])
        self.assertEqual(r.rc, 1, self.short(r))
        self.assertIn("EMPTY ANSWER", r.out)
        self.assertFalse(os.path.exists(r.outfile))
        self.assertEqual(len(r.rows), 1)

    def test_no_usage_chunk_says_the_cost_is_not_known(self):
        r = self.stream([sse("OK", "stop", usage=None)])
        self.assertEqual(r.rc, 0, self.short(r))
        self.assertEqual(r.rows, [])
        self.assertIn("the cost is not known", r.out)

    def test_http_429_exits_1_with_no_out_file_and_no_row(self):
        r = self.stream([{"match": MOON, "kind": "http_error", "code": 429, "body": "slow down"}])
        self.assertEqual(r.rc, 1, self.short(r))
        self.assertFalse(os.path.exists(r.outfile))
        self.assertEqual(r.rows, [])
        self.assertIn("HTTP 429", r.out)


class RateTests(unittest.TestCase):
    """Each total below is worked by hand from the vendor's page, with 1M tokens in every billed bucket, so a change to
    any single rate moves the total."""

    def openai_usage(self, cached=1_000_000, written=0):
        return {"usage": {"prompt_tokens": 1_000_000 + cached + written, "completion_tokens": 1_000_000,
                          "prompt_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written}}}

    def test_deepseek_v4_pro_peak(self):
        self.assertAlmostEqual(core.summarise("deepseek", self.openai_usage(), True).cost, 1.32 + 0.044 + 3.96)

    def test_deepseek_v4_pro_off_peak(self):
        self.assertAlmostEqual(core.summarise("deepseek", self.openai_usage(), False).cost, 0.66 + 0.022 + 1.98)

    def test_deepseek_flash_peak(self):
        self.assertAlmostEqual(core.summarise("deepseek-flash", self.openai_usage(), True).cost, 0.30 + 0.006 + 1.20)

    def test_deepseek_flash_off_peak(self):
        self.assertAlmostEqual(core.summarise("deepseek-flash", self.openai_usage(), False).cost, 0.15 + 0.003 + 0.60)

    def test_kimi_k3_1_pro(self):
        cost = core.summarise("kimi", self.openai_usage(written=1_000_000), False).cost
        self.assertAlmostEqual(cost, 2.00 + 0.20 + 2.00 + 10.00)

    def test_kimi_k3(self):
        cost = core.summarise("kimi-k3", self.openai_usage(written=1_000_000), False).cost
        self.assertAlmostEqual(cost, 3.00 + 0.30 + 3.00 + 15.00)

    def gemini_usage(self):
        return {"usageMetadata": {"promptTokenCount": 2_000_000, "cachedContentTokenCount": 1_000_000,
                                  "candidatesTokenCount": 600_000, "thoughtsTokenCount": 400_000}}

    def test_gemini_free(self):
        with mock.patch.dict(os.environ, {core.GEMINI_TIER_ENV: "free"}):
            self.assertEqual(core.summarise("gemini", self.gemini_usage(), False).cost, 0.0)

    def test_gemini_paid_bills_thinking_tokens_as_output(self):
        with mock.patch.dict(os.environ, {core.GEMINI_TIER_ENV: "paid"}):
            reply = core.summarise("gemini", self.gemini_usage(), False)
        self.assertEqual(reply.tokens_out, 1_000_000)
        self.assertAlmostEqual(reply.cost, 0.30 + 0.03 + 2.50)

    def test_deepseek_cache_field_is_read(self):
        resp = {"usage": {"prompt_tokens": 100, "completion_tokens": 0, "prompt_cache_hit_tokens": 40}}
        self.assertEqual(core.summarise("deepseek", resp, False).tokens_cache_hit, 40)

    def test_missing_usage_costs_nothing_and_does_not_raise(self):
        self.assertEqual(core.summarise("deepseek", {}, False).cost, 0.0)

    def test_null_answer_becomes_an_empty_string(self):
        resp = {"choices": [{"message": {"content": None}}], "usage": {}}
        self.assertEqual(core.summarise("kimi", resp, False).text, "")

    def test_every_row_names_its_date_state_and_source(self):
        for name, row in [*core.PRICING.items(), ("gemini paid", core.GEMINI_PAID)]:
            with self.subTest(row=name):
                self.assertRegex(row["as_of"], r"^20\d\d-\d\d-\d\d$")
                self.assertIn(row["state"], (core.CONFIRMED, core.UNCONFIRMED))
                self.assertTrue(row["source"].startswith("https://"))

    def test_every_model_has_a_price_row(self):
        self.assertEqual(set(core.PROVIDERS), set(core.PRICING))


class UnconfirmedPriceTests(unittest.TestCase):
    """No row is unconfirmed today, so these plant one. An unconfirmed price must give no figure, never a guess or $0."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test-second-opinion-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log = Path(self.tmp) / "usage.jsonl"

    def call(self):
        out = io.StringIO()
        fake = mock.MagicMock()
        fake.return_value.__enter__.return_value.read.return_value = json.dumps(chat("OK")).encode()
        with mock.patch.dict(core.PRICING["deepseek"], {"state": core.UNCONFIRMED}), \
                mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": FAKE_KEY}), \
                mock.patch("urllib.request.urlopen", fake), contextlib.redirect_stdout(out):
            rc = core.run("deepseek", "review", self.log, None, 5)
            core.summary(self.log)
        return rc, out.getvalue()

    def test_no_figure_is_printed(self):
        rc, out = self.call()
        self.assertEqual(rc, 0)
        self.assertIn("cost unknown (price unconfirmed)", out)
        self.assertIn("(unconfirmed)", out)
        self.assertNotIn("cost ~$", out)

    def test_the_log_holds_null_and_the_summary_counts_it(self):
        _, out = self.call()
        row = read_jsonl(self.log)[0]
        self.assertIsNone(row["cost_usd"])
        self.assertEqual(row["price_state"], "unconfirmed")
        self.assertIn("unpriced_calls=1", out)


class PeakTests(unittest.TestCase):
    def at(self, day, hour, minute=0):
        return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)  # 2026-11-02 is a Monday

    def test_the_two_windows_on_a_weekday(self):
        cases = [((0, 59), False), ((1, 0), True), ((3, 59), True), ((4, 0), False),
                 ((5, 59), False), ((6, 0), True), ((9, 59), True), ((10, 0), False), ((23, 0), False)]
        for (hour, minute), want in cases:
            with self.subTest(hour=hour, minute=minute):
                self.assertIs(core.is_peak_now(self.at(2, hour, minute)), want)

    def test_friday_counts_and_the_weekend_does_not(self):
        self.assertTrue(core.is_peak_now(self.at(6, 2)))
        self.assertFalse(core.is_peak_now(self.at(7, 2)))
        self.assertFalse(core.is_peak_now(self.at(8, 2)))

    def test_a_peak_call_prints_and_logs_peak(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "usage.jsonl"
            out = io.StringIO()
            fake = mock.MagicMock()
            usage = {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}
            fake.return_value.__enter__.return_value.read.return_value = json.dumps(chat("OK", usage=usage)).encode()
            with mock.patch.object(core, "is_peak_now", return_value=True), \
                    mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": FAKE_KEY}), \
                    mock.patch("urllib.request.urlopen", fake), contextlib.redirect_stdout(out):
                self.assertEqual(core.run("deepseek", "review", log, None, 5), 0)
            self.assertIn("[PEAK,", out.getvalue())
            self.assertIn("tier=peak", out.getvalue())
            row = read_jsonl(log)[0]
            self.assertIs(row["is_peak_utc"], True)
            self.assertAlmostEqual(row["cost_usd"], 1.32 + 3.96)


class ReadmeTests(unittest.TestCase):
    """The README's price table is hand-written, so these hold it to the code."""

    def setUp(self):
        self.text = (REPO / "README.md").read_text(encoding="utf-8")

    def table_row(self, model_id, label=""):
        hits = [line for line in self.text.splitlines()
                if line.startswith("|") and "`%s`" % model_id in line and label in line]
        self.assertEqual(len(hits), 1, "%s %s: %r" % (model_id, label, hits))
        return hits[0]

    def rate_cell(self, rate):
        return "%.3f" % rate if round(rate, 2) != rate else "%.2f" % rate

    def test_every_rate_in_the_code_is_in_the_readme_table(self):
        cards = [(name, "", core.PRICING[name]) for name in ("deepseek", "deepseek-flash", "kimi", "kimi-k3")]
        cards += [("gemini", "free", core.PRICING["gemini"]), ("gemini", "paid", core.GEMINI_PAID)]
        for name, label, card in cards:
            model_id = core.PROVIDERS[name]["model"]
            with self.subTest(model=model_id, tier=label):
                row = self.table_row(model_id, label)
                self.assertIn(card["as_of"], row)
                for field in ("in_offpeak", "in_cache_hit_offpeak", "out_offpeak"):
                    self.assertIn(self.rate_cell(card[field]), row)
                if card["has_peak"]:
                    for field in ("in_peak", "in_cache_hit_peak", "out_peak"):
                        self.assertIn(self.rate_cell(card[field]), row)

    def test_every_source_link_is_in_the_readme(self):
        for url in (core.DEEPSEEK_PRICES, core.KIMI_PRICES, core.GEMINI_PRICES):
            self.assertIn(url, self.text)

    def test_every_setting_is_documented(self):
        for name in KEY_ENVS + (core.USAGE_LOG_ENV, core.GEMINI_TIER_ENV):
            self.assertIn(name, self.text)


if __name__ == "__main__":
    unittest.main()
