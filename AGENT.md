# BillGuard agent

The live model defaults to `gemini-3.1-flash-lite` on Gemini's OpenAI-compatible endpoint. The standard-library `urllib` client uses `LLM_MODEL`, `LLM_BASE_URL`, `LLM_AUTH`, and `LLM_TIMEOUT_SECONDS` (120 seconds by default). The same settings work with other OpenAI-compatible endpoints. Replay uses assistant turns from a completed trace and runs the same local tool checks. The code was written during the event with AI coding tools (Claude Code and Codex), as the brief allows.

The controller gives the model the tool schemas and a JSON envelope with normalized, untrusted document data. The model chooses tools. BillGuard validates every call and derives routine write data from reconciliation. Unreadable input is held before the model is called. Input with ingestion findings reaches the model with the findings listed and bill work closed, so the model's job there is to name the cause in a hold. A failed reconciliation or incomplete workflow can trigger a guard hold. A model can decline an unrelated task by calling `place_hold` with reason `out of scope`. A final response of `out of scope` also creates that hold. Holds discard staged routine work. A completed routine run commits the ledger entry, document, local due date, and draft together.

| Model tool | Purpose |
| --- | --- |
| `lookup_vendor` | Read the matched vendor in the registry. |
| `lookup_history` | Read prior bills for the matched vendor. |
| `reconcile` | Check the source against the registry, history, ledger, and bill arithmetic. |
| `record_entry` | Stage a verified ledger entry. |
| `file_document` | Stage the original bytes for the local archive. |
| `schedule_due` | Stage a local due date. |
| `draft_payment` | Stage a draft with status `awaiting_owner`. |
| `notify_owner` | Stage one message in the local outbox. |
| `place_hold` | Stage a reason and evidence for owner review, then end processing. |
| `acknowledge_notice` | Close an informational notice that states no amount and asks for nothing. Refused for anything with payment details or hidden content. |

`python -m billguard watch` runs the same controller on every new file in `inbox/` without a human in the loop; `stop --all` ends all of it. The stdio MCP interface is for the caller. Its tools start, inspect, or stop runs. The model's own tools are the sandbox operations in the table. Each run has a 16-turn model limit and records decisions, guard blocks, the terminal status, and available token usage.
