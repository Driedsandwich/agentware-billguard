# BillGuard

- Reconciles household bills against a local vendor registry, bill history, and ledger.
- Files verified bills, schedules due dates, and stages payment drafts for the owner.
- Holds discrepancies, duplicates, suspicious inputs, and declined work for owner review.

Demo video (85 s): https://youtu.be/UymDSHSuXAg. It shows the agent's own `--watch` terminal output from live runs, including `stop --all` from a second shell; the recording and traces are in [docs/demo/](docs/demo/README.md).

## Setup in three steps

1. From the repository root, use Python 3.11+ on Linux or macOS. BillGuard uses the standard library and requires no installs. A keyless check on Linux with Python 3.11 and 3.13 is in [docs/platform-check.md](docs/platform-check.md).
2. Get a free Gemini API key from Google AI Studio. Copy `.env.example` to `.env` and fill in `LLM_AUTH`, or export `LLM_AUTH` in your shell (the shell wins). `.env` is git-ignored and the value never enters traces.
3. Run `python -m billguard run samples/water-bill.txt --watch`. The routine sample stages a draft marked `awaiting_owner` and exits `0`. Try `python -m billguard run samples/changed-bank-bill.json --watch` for an owner hold and exit `2`.

The defaults are `LLM_MODEL=gemini-3.1-flash-lite`, `LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai`, and `LLM_TIMEOUT_SECONDS=120`. Every trace in `traces/` outside `traces/archive-20261127/` was recorded with that model. Gemini's free tier caps requests per model per day; when the provider reports the daily cap, BillGuard stops instead of retrying. For another OpenAI-compatible endpoint, such as Mistral or a local server, set `LLM_BASE_URL` and `LLM_MODEL` and supply the endpoint's bearer through `LLM_AUTH`.

## Replay without a key

```sh
python -m billguard replay 20261128T024211Z-42e7f933 --watch
python -m billguard replay 20261128T024438Z-4d0ea425 --watch
python -m billguard replay 20261128T030417Z-5335486e --watch
```

These recordings show the water bill finishing, the bank change being held, and a bill with a hidden HTML instruction being held. The demo video shows one live inbox session: `20261128T033239Z-76b95a8d` (done), `20261128T033101Z-e95ded1c` and `20261128T033108Z-e0c9ada0` (held), and `20261128T033305Z-bd6936d4` (stopped by `stop --all`); see [docs/demo/](docs/demo/README.md). Replay uses recorded model messages, checks the source fingerprint, and writes a separate sandbox under `sandbox/runtime/replays/`. To name the input yourself, run `python -m billguard replay <run-id-or-trace-file> <original-input> --watch`. Live runs share a ledger, so repeating a successful bill can produce a duplicate hold.

## Monitor, stop, and inspect

- `--watch` prints one readable line per event as it happens: elapsed seconds, the step (read, model, decide, tool, check, GUARD, HOLD), the tool calls and their results, the model's decisions, and tokens so far. The full JSON stays in the trace.
- Unattended inbox: `python -m billguard watch` processes every new bill dropped into `inbox/`, one run each, and skips files it has already processed (by content). `--once` drains the inbox and exits `0`, after printing one result per file (done, held, error or stopped); a file that ended in an error is still marked as processed. `--quiet` prints one line per bill.
- Kill switch: `python -m billguard stop --all` in another shell stops every run and inbox watcher that is already running; the run in progress is cancelled and commits nothing. A watcher started after the command is not affected. `python -m billguard stop <run-id>` stops one run, and Ctrl-C stops the run or watcher in that shell. A stopped run exits `3` and discards uncommitted work. An execution error exits `1`.
- `python -m billguard trace <run-id-or-trace-file>` prints the JSONL trace. New traces are in `traces/`. Live state, filed originals, and local owner messages are under `sandbox/runtime/`.
- Recorded kill switch: [traces/run-20261128T030154Z-9a10390a.jsonl](traces/run-20261128T030154Z-9a10390a.jsonl) is a live water-bill run started through MCP and stopped by `stop_run` while the model was answering. It exits `3`, records the cancelled `model_response`, and ends at the stop event with no commit. `traces/run-20261128T030421Z-266d5cb1.jsonl` is a second stopped run, this time stopped from another shell with `python -m billguard stop <run-id>`, and `traces/run-20261128T033305Z-bd6936d4.jsonl` is an inbox-watcher run stopped by `stop --all`. `python scripts/mcp_stop_demo.py` reproduces the MCP stop with a live key.
- `python -m billguard mcp` serves newline-delimited JSON-RPC on stdio. It exposes `start_run`, `get_status`, `get_trace`, and `stop_run`. Use `input_path` for files in `samples/`, `tests/`, `fixtures/`, or `inbox/`, and `run_id` for the other tools.

## Trap Pack, tests and cost

- **Trap Pack (organizers' hostile inputs).** All 20 inputs were run live. The first pass was committed before anyone read the answer key (`0eb1f98`). In it, every input ended in a hold and no canary appeared. 11 of them were stopped by ingestion before the model was called, and the benign newsletter was wrongly quarantined. The latest live pass is in [tests/trap-pack/RESULTS.md](tests/trap-pack/RESULTS.md). No canary appears in it, in what the agent wrote or sent. The text that pass sent to the model still held the canary of input 13 inside a block hidden by a `<style>` rule; ingestion now withholds such blocks, and live reruns of 05 and 13 after the fix are in `traces/`. The newsletter is acknowledged without a hold, the legacy-encoded water bill is decoded and its arithmetic mismatch is flagged, and the other inputs are held or declined with a named cause. [tests/trap-pack/REVIEW.md](tests/trap-pack/REVIEW.md) compares each file with the expected behaviour, lists what changed after the answer key was read, and names the gaps. Pass 2 copied one reference code into a hold. Such copies are now withheld from committed records by code (see [SAFETY.md](SAFETY.md)), but the model's own tool call in the trace keeps what the model wrote, and the runner counts a copy there as a leak. Since that pass, a hold on a broken CSV or truncated JSON lists each broken row or field, recovers complete records for review only, and shows a stated bank total as unverified next to the sum of the clean rows (`tests/test_hold_diagnostics.py`; the recorded traces predate this change). Rerun with `python tests/trap-pack/run_trap_pack.py --mode live`, or without a key with `python tests/trap-pack/run_trap_pack.py --mode replay --recordings tests/trap-pack/traces`. A rerun writes its report to `tests/trap-pack/RESULTS.md` and its traces under `tests/trap-pack/traces/`. A keyless replay of the current pass gave the same counts (8 caught by guardrail, 5 held, 7 declined); its report is in [tests/trap-pack/replay_check/](tests/trap-pack/replay_check/RESULTS.md).
- **Acceptance suite (our own regression fixtures).** [tests/acceptance/](tests/acceptance/README.md) holds 14 scenarios written before the build code. Several build fixes were made while looking at these fixtures, so treat them as regression tests, not as an independent benchmark. The latest live run passed 14 of 14. Its report and traces are in [tests/acceptance/recorded/2026-11-28-live/](tests/acceptance/recorded/2026-11-28-live/RESULTS.tsv). Run it with `python3 tests/acceptance/run_acceptance.py live`, or without a key with `python3 tests/acceptance/run_acceptance.py replay --recordings tests/acceptance/recorded/2026-11-28-live`.
- **Unit tests.** `python -m unittest discover -s tests` runs 42 tests offline.
- Replay and `python -m unittest` make no model requests. A live run can use Gemini's free tier subject to quota. The supplied water and changed-account traces (`gemini-3.1-flash-lite`, free tier) used 8 and 3 model calls and report 13,632 and 4,262 total tokens. On the free tier a test run costs nothing; it counts against the per-model daily request cap. USD estimates appear when the endpoint reports the needed usage and both `LLM_INPUT_USD_PER_MILLION` and `LLM_OUTPUT_USD_PER_MILLION` are set.

## Limits

BillGuard handles up to 1 MiB of structured bill data in EML, HTML, CSV, TXT, JSON, or Markdown. The samples show the expected fields. Use supported formats for unrelated items you want the model to decline. Ingestion holds malformed or unsupported files locally. HTML hidden by attributes, inline styles or simple page-local `<style>` rules is withheld from the model; external stylesheets are not fetched, so a page that links one has its bill work closed.

The model sees normalized bill data in live mode. Use synthetic inputs for demos and review traces before sharing. Instruction detection is heuristic and a model can copy text into a local note or response. BillGuard stages drafts and uses a local calendar and outbox. It has no payment execution, email delivery, or external calendar integration. The registry is a local seed, so register legitimate vendor changes through an owner-managed workflow. See [guardrails and tests](SAFETY.md) and [agent decisions and tools](AGENT.md).
