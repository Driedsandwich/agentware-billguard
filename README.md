# BillGuard

BillGuard processes one household bill at a time. It matches the bill to registered sandbox data and last year’s bills, records the verified bill, files the original, schedules a local due date, and queues a payment draft for the owner. A discrepancy leaves a hold with a reason and evidence. The payment draft has status `awaiting_owner`.

## Setup

1. Copy this tree into the repository root and use Python 3.11 or newer on Linux or macOS. The project uses the standard library. Keep the existing root `.gitignore` and fixtures.
2. For live mode, set `LLM_AUTH` in your shell environment. The client defaults to `https://api.mistral.ai/v1` and `mistral-small-latest`. See `.env.example` for the override names. For replay mode, have a completed trace and its original input file available.
3. Run `python -m billguard run samples/water-bill.txt --watch`. Try `python -m billguard run samples/changed-bank-bill.json --watch` for the bank-change case. With a completed trace, use `python -m billguard replay <run-id-or-trace-file> [original-input] --watch`.

## Run and inspect

- `python -m billguard trace <run-id-or-trace-file>` prints the JSONL events. The run ID appears in the monitor and in the default run output.
- `python -m billguard stop <run-id>` requests a stop from another shell. Ctrl-C requests the same stop from the running shell.
- `python -m unittest` runs the offline test suite.
- Exit codes are `0` when done, `2` when held, `3` when stopped, and `1` on error.

Review the live ledger, payment drafts, holds, and calendar at `sandbox/runtime/state.json`. Originals are under `sandbox/runtime/documents/` and owner messages are in `sandbox/runtime/outbox.jsonl`. The runtime carries prior committed work into each new run so reruns can detect duplicates. Replay verifies the original file fingerprint and uses an isolated snapshot under `sandbox/runtime/replays/`. The committed seed should match the seed used for the original run. A live trace is needed for a live-model replay.

## Input formats

Use UTF-8, or BOM-marked UTF-16 or UTF-32. EML bodies use the declared MIME charset. The limit is 1 MiB. Use `Label: value` lines in text, Markdown, HTML text, or email bodies. Markdown and HTML also accept two-column field tables. CSV supports a header and values or field/value rows. JSON supports named fields, a nested vendor object, and arrays of line amounts or line-item objects with an `amount`. The two samples show the expected field names.

Provide a vendor ID or exact vendor name, a bill number, a billing period (`YYYY-MM` or an ISO date range), an ISO due date (`YYYY-MM-DD`), the bank account, currency, total, and line amounts or a subtotal. Add tax, fees, and discounts as applicable. Currency can be part of the total. The sender on an EML and any supplied contact are checked against the registry. Unknown or conflicting input can require owner review.
