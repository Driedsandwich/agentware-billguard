# Demo video sources

- `terminal-recording-20261128.json` is every line printed by `python -m billguard watch` in one live session, with its arrival time in seconds, plus the second shell that ran `python -m billguard stop --all`. Scenes 1 and 4 of the demo video show these lines. The runs are `traces/run-20261128T033239Z-76b95a8d.jsonl` (done) and `traces/run-20261128T033305Z-bd6936d4.jsonl` (stopped).
- Scenes 2 and 3 show the same `--watch` lines for `traces/run-20261128T033101Z-e95ded1c.jsonl` and `traces/run-20261128T033108Z-e0c9ada0.jsonl`, produced from those traces by `billguard.monitor.line`, the formatter the CLI uses.
- In the video, waits longer than 1.2 seconds are shortened and lines are paced for reading. The seconds printed in each line are the real elapsed time of the run.
- The video was recorded at commit `8176ecd`. Its closing card shows the counts of that commit (31 unit tests, Trap Pack passes 1 to 3 and the acceptance run of 2026-11-28); later commits added tests and fixes that the video does not show.
