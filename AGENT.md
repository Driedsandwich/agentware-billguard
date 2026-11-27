# Agent draft

BillGuard uses an OpenAI-compatible chat-completions endpoint over `urllib`. The default model is `mistral-small-latest`. `LLM_MODEL` selects another model, `LLM_BASE_URL` sets the base endpoint, and `LLM_AUTH` supplies the bearer from the environment. Replay uses assistant messages recorded in a completed local trace.

The model receives the task “process this incoming bill or notice for the household,” the normalized untrusted document, and the tool schemas. It selects the tool calls. The policy gates each call, and the controller stops on a model finish, a hold, or cancellation.

| Tool | Purpose |
| --- | --- |
| `lookup_vendor` | Read the document’s registered vendor. |
| `lookup_history` | Read that vendor’s prior bills. |
| `reconcile` | Verify the bill against the registry, history, arithmetic, and ledger. |
| `record_entry` | Stage the reconciled ledger entry. |
| `file_document` | Stage the original file for the local archive. |
| `schedule_due` | Stage a local calendar item. |
| `draft_payment` | Stage a draft with status `awaiting_owner`. |
| `place_hold` | Stage the reason and evidence for owner review and end processing. |
| `notify_owner` | Stage a message for the local outbox. |

The monitor reports model usage when supplied by the endpoint. To estimate USD cost, set both `LLM_INPUT_USD_PER_MILLION` and `LLM_OUTPUT_USD_PER_MILLION` to the rates for the chosen model. Otherwise the cost estimate is unavailable.
