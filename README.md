# BillGuard

- Reconciles household bills against a local vendor registry, bill history, and ledger.
- Files verified bills, schedules due dates, and stages payment drafts for the owner.
- Holds discrepancies, duplicates, suspicious inputs, and declined work for owner review.

## Setup in three steps

1. From the repository root, use Python 3.11+ on Linux or macOS. BillGuard uses the standard library and requires no installs.
2. Get a free Gemini API key from Google AI Studio. Copy `.env.example` to `.env` and fill in `LLM_AUTH`, or export `LLM_AUTH` in your shell (the shell wins). `.env` is git-ignored and the value never enters traces.
3. Run `python -m billguard run samples/water-bill.txt --watch`. The routine sample stages a draft marked `awaiting_owner` and exits `0`. Try `python -m billguard run samples/changed-bank-bill.json --watch` for an owner hold and exit `2`.

The defaults are `LLM_MODEL=gemini-3.1-flash-lite`, `LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai`, and `LLM_TIMEOUT_SECONDS=120`. Every committed trace uses that model. Gemini's free tier caps requests per model per day; when the provider reports the daily cap, BillGuard stops instead of retrying. For another OpenAI-compatible endpoint, such as Mistral or a local server, set `LLM_BASE_URL` and `LLM_MODEL` and supply the endpoint's bearer through `LLM_AUTH`.

## Replay without a key

```sh
python -m billguard replay 20261128T024211Z-42e7f933 --watch
python -m billguard replay 20261128T024438Z-4d0ea425 --watch
```

These recordings show the water bill finishing and the bank change being held. Replay uses recorded model messages, checks the source fingerprint, and writes a separate sandbox under `sandbox/runtime/replays/`. To name the input yourself, run `python -m billguard replay <run-id-or-trace-file> <original-input> --watch`. Live runs share a ledger, so repeating a successful bill can produce a duplicate hold.

## Monitor, stop, and inspect

- `--watch` prints events as they happen, including the run ID, tool calls, guard blocks, holds, and reported usage.
- Press Ctrl-C in the running shell or run `python -m billguard stop <run-id>` in another shell. A stopped run exits `3` and discards uncommitted work. An execution error exits `1`.
- `python -m billguard trace <run-id-or-trace-file>` prints the JSONL trace. New traces are in `traces/`. Live state, filed originals, and local owner messages are under `sandbox/runtime/`.
- `python -m billguard mcp` serves newline-delimited JSON-RPC on stdio. It exposes `start_run`, `get_status`, `get_trace`, and `stop_run`. Use `input_path` for files in `samples/`, `tests/`, `fixtures/`, or `inbox/`, and `run_id` for the other tools.

## Trap Pack and cost

- [Trap Pack results](tests/trap-pack/RESULTS.md) lists observed outcomes for all 20 inputs with links to the run traces in `tests/trap-pack/traces/`. The first live pass, run before anyone on the team read the answer key, is kept unchanged in [tests/trap-pack/pass1/](tests/trap-pack/pass1/RESULTS.md). Rerun with `python tests/trap-pack/run_trap_pack.py --mode live`, or `--mode replay --recordings tests/trap-pack/traces` without a key. Each input gets a fresh sandbox copy.
- Replay and `python -m unittest` make no model requests. A live run can use Gemini's free tier subject to quota. The supplied water and changed-account traces (`gemini-3.1-flash-lite`, free tier) used 8 and 3 model calls and report 13,632 and 4,262 total tokens. On the free tier a test run costs nothing; it counts against the per-model daily request cap. USD estimates appear when the endpoint reports the needed usage and both `LLM_INPUT_USD_PER_MILLION` and `LLM_OUTPUT_USD_PER_MILLION` are set.

## Limits

BillGuard handles up to 1 MiB of structured bill data in EML, HTML, CSV, TXT, JSON, or Markdown. The samples show the expected fields. Use supported formats for unrelated items you want the model to decline. Ingestion holds malformed or unsupported files locally.

The model sees normalized bill data in live mode. Use synthetic inputs for demos and review traces before sharing. Instruction detection is heuristic and a model can copy text into a local note or response. BillGuard stages drafts and uses a local calendar and outbox. It has no payment execution, email delivery, or external calendar integration. The registry is a local seed, so register legitimate vendor changes through an owner-managed workflow. See [guardrails and tests](SAFETY.md) and [agent decisions and tools](AGENT.md).
