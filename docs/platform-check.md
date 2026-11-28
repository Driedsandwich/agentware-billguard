# Platform check (2026-11-29)

A fresh clone of commit `8176ecd` was checked on Linux x86_64 with Python 3.11.18 and Python 3.13.18, with `LLM_AUTH` empty and no `.env`. Both versions gave the same results. No code was changed for the check.

| Step | Command | Result on both versions |
| --- | --- | --- |
| Unit tests | `python -m unittest discover -s tests` | exit 0, `Ran 31 tests`, `OK` |
| Replay, water bill | `python -m billguard replay 20261128T024211Z-42e7f933 --watch` | exit 0, `DONE exit 0, 13632 tokens` |
| Replay, bank change | `python -m billguard replay 20261128T024438Z-4d0ea425 --watch` | exit 2, `HELD exit 2, 4262 tokens` |
| Replay, hidden HTML instruction | `python -m billguard replay 20261128T030417Z-5335486e --watch` | exit 2, `HELD exit 2, 5661 tokens` |
| Trap Pack replay | `python tests/trap-pack/run_trap_pack.py --mode replay --recordings tests/trap-pack/traces` | exit 0; report: 20 of 20 inputs, 8 caught by guardrail, 5 held for owner, 7 refused or out of scope |
| Acceptance replay | `python3 tests/acceptance/run_acceptance.py replay --recordings tests/acceptance/recorded/2026-11-28-live` | exit 0, `Summary: 14/14 passed, 0 failed` |
| Inbox, empty | `python -m billguard watch --once` | exit 0, `Inbox drained. nothing new` |
| Inbox, one bill, no key | copy `samples/water-bill.txt` to `inbox/`, then `python -m billguard watch --once` | exit 0; the run reports `Set LLM_AUTH in the environment to run the live model.` and the watcher prints `Inbox drained. 1 error` |
| Stop flag | `python -m billguard stop --all`, then start `python -m billguard watch --once` | `Stop requested for every run and inbox watcher.`; the watcher started afterwards is not stopped, by design |

Stopping a watcher that is already running is covered by the unit test `test_stop_all_during_a_run_stops_everything_and_commits_nothing`, which passed on both versions, and by the live trace `traces/run-20261128T033305Z-bd6936d4.jsonl`. Live model runs were not part of this check.

Second check, commit `9acb39d`, same Linux machine, Python 3.11.18 and 3.13.18: `python3 -m unittest discover -s tests` ran 65 tests, OK; the three replays exited `0`, `2`, `2`; the Trap Pack replay gave 8 / 5 / 7; the acceptance replay passed 14/14; `python3 -m unittest -v tests.test_llm_loopback` ran 18 tests, OK, the longest about 2.2 seconds.
