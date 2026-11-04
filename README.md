# second-opinion-cli

Gets an independent review of any draft, plan or code from DeepSeek, Kimi or Gemini, and tracks the cost of every call. The tool prints the reply with its tokens, cost and price state.

It is two Python scripts and needs no third-party packages. This project was built with Claude Code.

## Why it exists

A model that helped you write a draft reads it as its author. It fills gaps from what it already knows. A model from another vendor has only the page, so it stops at the gaps.

You can paste a draft into a chat window, but then you see no token count and no cost. Prices differ by model, by cache use and, for DeepSeek, by the time of day. This tool prints them beside the reply, with the date each price was read.

Reasoning models add a second problem. They can spend the whole budget on thinking, return nothing, and still bill you. These choices follow from that:

- An empty answer, or one that stopped early, is a failure with its own exit code, so a script cannot mistake it for a review.
- The usage row is written before the reply prints, because the call is billed either way.
- A price nobody could confirm shows as "cost unknown". It never shows as $0.
- Kimi calls go through a streamed script with a dry run. Every Kimi model this tool offers always reasons ([Kimi chat API](https://platform.kimi.ai/docs/api/chat), as of 2026-11-04).

## Install

You need Python 3.10 or later. Copy `second_opinion.py` and `second_opinion_stream.py` into one folder. There is nothing else to install.

Keys come from environment variables only. The tool reads no `.env` file and no key file. Set a key for each vendor you want to use. If a key is missing, that call is skipped.

| Variable | Needed | What it does |
| :- | :- | :- |
| `DEEPSEEK_API_KEY` | For DeepSeek | Key from the [DeepSeek platform](https://platform.deepseek.com/api_keys). |
| `MOONSHOT_API_KEY` | For Kimi | Key from the [Kimi console](https://platform.kimi.ai/console/api-keys). |
| `GEMINI_API_KEY` | For Gemini | Key from [Google AI Studio](https://aistudio.google.com/api-keys). |
| `SECOND_OPINION_GEMINI_TIER` | No | `free` or `paid`. The default is `free`. Set `paid` if your Gemini key has billing on. Otherwise the cost line shows $0 while you are paying. |
| `SECOND_OPINION_USAGE_LOG` | No | Path of the usage log. The default is `.second-opinion/usage.jsonl` in your home folder. The `--usage-log` flag wins over it. |

## How to use it

### Send a prompt

```bash
python second_opinion.py --model deepseek "Critique this plan: ..."
cat draft.md | python second_opinion.py --model gemini -
python second_opinion.py --model deepseek --max-tokens 8000 "Review: ..."
python second_opinion.py --model all "Cold read this: ..."
```

In the Windows Command Prompt, use `type draft.md` in place of `cat draft.md`. The default wait for a reply is 120 seconds. Use `--timeout` to raise it for a long review.

A sample of the output follows. The reply and the token counts here are made up.

```text
=== DeepSeek V4 Pro  (api id: deepseek-v4-pro, --model deepseek)  [OFF-PEAK, 2026-11-04 12:00 UTC] ===
Step 3 assumes the export is finished before step 2 starts.

--- in=1000 (cache_hit=0) out=500 | tier=off-peak | cost ~$0.00165 | finish=stop ---
--- prices as of 2026-11-04 (confirmed), source https://api-docs.deepseek.com/quick_start/pricing; vendors change prices, so check that page ---
```

`--model all` calls `deepseek` and `gemini`. For Kimi it saves your prompt and prints the command below, because a Kimi call needs its own step.

### Send a prompt to Kimi

`second_opinion.py` makes no Kimi call. It saves the prompt to your temp folder and prints the command. You can also run that command yourself:

```bash
python second_opinion_stream.py --prompt draft.md --out review.md
python second_opinion_stream.py --prompt draft.md --out review.md --execute
```

The first line is a dry run. It sends nothing. It prints a cost ceiling, the paths and a line you can use to watch the progress log. The second line makes the paid call.

The answer goes to `--out` only when it is complete. If the answer is empty or cut off, the partial answer and the reasoning stay in a work folder beside `--out`.

The default model is `kimi` and the default effort is `max`. Use `--model kimi-k3`, `--effort low` or `--budget 20000` to change them.

### Models and prices

Prices, plans and vendor features change. Check the vendor's own page before you rely on anything in this table. Each row shows the date it was read.

Prices are USD per 1M tokens. For DeepSeek the first figure is peak and the second is off-peak.

| Model ID | `--model` | Price state | Input | Cached input | Cache write | Output | As of |
| :- | :- | :- | :- | :- | :- | :- | :- |
| `deepseek-v4-pro` | `deepseek` | peak / off-peak | 1.32 / 0.66 | 0.044 / 0.022 | none | 3.96 / 1.98 | 2026-11-04, [source](https://api-docs.deepseek.com/quick_start/pricing) |
| `deepseek-flash` | `deepseek-flash` | peak / off-peak | 0.30 / 0.15 | 0.006 / 0.003 | none | 1.20 / 0.60 | 2026-11-04, [source](https://api-docs.deepseek.com/quick_start/pricing) |
| `kimi-k3.1-pro` | `kimi` | flat | 2.00 | 0.20 | 2.00 | 10.00 | 2026-11-04, [source](https://platform.kimi.ai/docs/pricing/chat) |
| `kimi-k3` | `kimi-k3` | flat | 3.00 | 0.30 | 3.00 | 15.00 | 2026-11-04, [source](https://platform.kimi.ai/docs/pricing/chat) |
| `gemini-3.5-flash-lite` | `gemini` | free tier | 0.00 | none | none | 0.00 | 2026-11-04, [source](https://aistudio.google.com/docs/pricing) |
| `gemini-3.5-flash-lite` | `gemini` | paid tier | 0.30 | 0.03 | none | 2.50 | 2026-11-04, [source](https://aistudio.google.com/docs/pricing) |

DeepSeek peak hours are 01:00 to 04:00 and 06:00 to 10:00 UTC, Monday to Friday, excluding Chinese public holidays ([DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing), as of 2026-11-04).

The Kimi cache write column is the 5-minute rate, which is the default ([Kimi pricing](https://platform.kimi.ai/docs/pricing/chat), as of 2026-11-04). This tool sends no cache setting.

Gemini's output price includes thinking tokens ([Gemini pricing](https://aistudio.google.com/docs/pricing), as of 2026-11-04), so the tool adds them to the output count.

To update a price, edit its row in `PRICING` in `second_opinion.py`, with its `as_of` date. To mark a price you cannot confirm, set its `state` to `UNCONFIRMED`. The tool then prints "cost unknown" and logs null.

### See what you spent

```bash
python second_opinion.py --summary
```

This prints the last 30 days per model from the usage log and makes no API call. The log holds token counts and costs. It never holds your prompt or the reply. `.gitignore` keeps `*.jsonl` files out of git.

### Exit codes

| Code | Meaning |
| :- | :- |
| 0 | Every call answered with finish "stop". |
| 2 | Bad arguments. |
| 3 | A key was missing, so that call was skipped. |
| 4 | A call failed, or the usage row could not be written. |
| 5 | A paid answer was empty or did not finish with "stop". The usage row is logged. |
| 6 | Refused before any call. This is the Kimi route in `second_opinion.py`. |

With `--model all` the highest code wins, and the Kimi step does not change it. `second_opinion_stream.py` uses 0, 2 and 3 the same way, and 1 for a failed call, an empty answer or an answer that did not finish.

### Run the tests

```bash
python -m unittest discover -s tests
```

The tests run offline with a fake transport and a plainly fake key. They block network sockets, so no test can reach a vendor or cost money.

## Limits

- This version has not been run against the live vendor APIs. Only the fake transport has exercised it. Field names and endpoints follow the vendors' pages as of 2026-11-04, so your first real call is the real test.
- The tests were run on Python 3.13 on Windows only. The 3.10 minimum comes from the syntax the code uses.
- Your text leaves your machine and goes to the vendor you pick. Read that vendor's data terms before you send anything private. On the Gemini free tier your content is used to improve Google's products, and on the paid tier it is not ([Gemini pricing](https://aistudio.google.com/docs/pricing), as of 2026-11-04).
- Costs are estimates from the table in the code, not a vendor bill. Kimi's prices exclude tax ([Kimi pricing](https://platform.kimi.ai/docs/pricing/chat), as of 2026-11-04).
- The tool does not know Chinese public holidays. On one of those weekdays it shows DeepSeek peak and overstates the cost.
- The tool cannot see whether your Gemini key is free or paid. It trusts `SECOND_OPINION_GEMINI_TIER`.
- The Kimi K2 models are left out. They are "No longer available to newly registered users", with deprecation expected in late December 2026 ([Kimi model list](https://platform.kimi.ai/docs/models), as of 2026-11-04).
- Kimi K3.1 Pro is unlocked after a top-up of at least $1 ([Kimi K3.1 Pro guide](https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart), as of 2026-11-04).
- Gemini calls use `generateContent`. Google says it "remains fully supported" and recommends the Interactions API for new work ([migration guide](https://aistudio.google.com/docs/migrate-to-interactions), as of 2026-11-04).
- The dry run's cost ceiling guesses the input at 4 bytes per token. The output side is the full budget.
- Each call is one text prompt in one turn. There is no system prompt, no file upload and no multi-turn chat.
- A prompt saved for Kimi stays in your temp folder until you delete it.

## Licence

MIT. See [LICENSE](LICENSE). Copyright (c) 2026 Adnan Ashraf.

Last updated: 2026-11-11
