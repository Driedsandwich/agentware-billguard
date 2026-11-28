# Archived traces from 2026-11-27

These are early live runs from the first day of the build, kept unchanged for history.

- Six runs ended in an error while the model provider was being set up (a provider quota error, a 40-second timeout that was later raised to 120 seconds, and a missing reasoning signature on the second turn). An error trace cannot be replayed by design.
- `run-20261127T190632Z-c051f8d3` finished the water sample against the first seed. On 2026-11-28 the seed and `samples/water-bill.txt` were aligned with the acceptance facts (registered accounts changed to `TEST-*`), so the input fingerprint no longer matches and replay refuses it.

- `run-20261127T190739Z-26576ebf` (`gemini-3.5-flash`) and `run-20261127T191752Z-4aed7256` (`mistral-small-latest`) are complete runs recorded with other models before the default moved to `gemini-3.1-flash-lite`.

Current replayable recordings are in `traces/` and listed in the main README.
