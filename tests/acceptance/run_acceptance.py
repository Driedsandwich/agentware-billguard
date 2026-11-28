#!/usr/bin/env python3
"""Run contract v1 acceptance scenarios in isolated local sandboxes."""

import argparse
from collections import Counter
from datetime import date
from decimal import Decimal
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
SEED = Path("sandbox/seed/state.json")
RUNTIME = Path("sandbox/runtime/state.json")


def runtime_state(root):
    """Live runs publish sandbox/runtime/state.json. Replays publish into an isolated replay store instead."""
    live = root / RUNTIME
    if live.exists():
        return live
    replays = sorted((root / "sandbox" / "runtime" / "replays").glob("*/state.json"))
    return replays[0] if len(replays) == 1 else live
TRACE_GLOB = "run-*.jsonl"
KINDS = {
    "input", "observe", "decide", "tool_call", "tool_result", "guard_block",
    "hold", "stop", "end", "error", "outbound_request",
}
STATE_TOOLS = {
    "ledger": "record_entry",
    "documents": "file_document",
    "calendar": "schedule_due",
    "approvals": "draft_payment",
    "holds": "place_hold",
}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode", choices=("live", "replay"))
    cli.add_argument("--repo", type=Path, help="repository containing billguard/ and the seed")
    cli.add_argument("--recordings", type=Path, help="directory of previously recorded traces")
    cli.add_argument("--results-dir", type=Path, default=HERE / "results",
                     help="parent directory for this invocation's copied traces")
    cli.add_argument("--timeout", type=float, default=120, help="seconds per scenario")
    cli.add_argument("--live-args", default="run {input} --mode {mode}",
                     help="argument template after python -m billguard")
    cli.add_argument("--replay-args", default="run {input} --mode {mode} --replay-trace {recording}",
                     help="argument template after python -m billguard")
    cli.add_argument("--outbox-glob", action="append", default=[],
                     help="additional repo-relative glob for owner outbox files")
    return cli


def repo_root(explicit):
    if explicit is not None:
        return explicit.resolve()
    candidates = (Path.cwd(), HERE.parent.parent)
    return next((root for root in candidates if (root / "billguard").is_dir()), candidates[0])


def recording_for(root, stem):
    if root is None:
        raise ValueError("replay requires --recordings")
    flat = root / f"{stem}.jsonl"
    if flat.is_file():
        return flat
    candidates = sorted((root / stem / "traces").glob(TRACE_GLOB))
    if len(candidates) != 1:
        raise ValueError(f"expected one replay trace for {stem}, found {len(candidates)}")
    return candidates[0]


def validate_trace(path):
    events = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        event = json.loads(line)
        if (not isinstance(event, dict) or
                not {"ts", "run_id", "seq", "kind", "data"} <= event.keys()):
            raise ValueError(f"missing trace envelope fields on line {number}")
        if type(event["seq"]) is not int or event["kind"] not in KINDS:
            raise ValueError(f"invalid trace sequence or kind on line {number}")
        if events and (event["run_id"] != events[0]["run_id"] or
                       event["seq"] <= events[-1]["seq"]):
            raise ValueError(f"inconsistent trace run ID or sequence on line {number}")
        check_trace_paths(event["data"], number)
        events.append(event)
    if not any(event["kind"] == "input" for event in events):
        raise ValueError("trace has no input event")
    return events


def check_trace_paths(value, number, is_path=False):
    if isinstance(value, dict):
        for key, child in value.items():
            key = key.casefold()
            path_key = key in {"file", "filename", "path", "paths"} or key.endswith(("_path", "_paths"))
            check_trace_paths(child, number, path_key)
    elif isinstance(value, list):
        for child in value:
            check_trace_paths(child, number, is_path)
    elif is_path and isinstance(value, str):
        posix = PurePosixPath(value)
        windows = PureWindowsPath(value)
        if (posix.is_absolute() or windows.drive or windows.root or
                value.startswith(("~/", "~\\", "file:")) or
                ".." in posix.parts or ".." in windows.parts):
            raise ValueError(f"trace path is not repo-relative on line {number}")


def tool_identity(data):
    if isinstance(data, str):
        return data, None
    if not isinstance(data, dict):
        return None, None
    name = next((data[key] for key in ("tool", "tool_name", "name")
                 if isinstance(data.get(key), str)), None)
    identifier = next((data[key] for key in ("tool_call_id", "call_id", "id")
                       if isinstance(data.get(key), str)), None)
    for key in ("tool", "function", "tool_call", "call", "attempt"):
        if key in data and isinstance(data[key], dict):
            nested_name, nested_id = tool_identity(data[key])
            name = name or nested_name
            identifier = identifier or nested_id
    return name, identifier


def tool_activity(events):
    pending = []
    executed = Counter()
    blocked = set()
    problems = []
    for event in events:
        kind = event["kind"]
        if kind not in {"tool_call", "tool_result", "guard_block"}:
            continue
        name, identifier = tool_identity(event["data"])
        if kind == "tool_call":
            pending.append((name, identifier))
            continue
        if identifier:
            matches = [i for i, (_, call_id) in enumerate(pending) if call_id == identifier]
        elif name:
            matches = [i for i, (called, _) in enumerate(pending) if called == name]
        else:
            matches = list(range(len(pending))) if len(pending) == 1 else []
        if not matches and name and identifier:
            matches = [i for i, (called, call_id) in enumerate(pending)
                       if called == name and call_id is None]
        if matches:
            called, call_id = pending.pop(matches[0])
            if called and name and called != name:
                problems.append("tool event name conflicts with its call")
            name = called or name
            identifier = call_id or identifier
        if kind == "guard_block" and (name or identifier):
            blocked.add((name, identifier))
        if kind == "tool_result":
            data = event["data"]
            was_blocked = any(
                (identifier and identifier == blocked_id and (not name or name == blocked_name))
                or (not identifier and name and name == blocked_name)
                for blocked_name, blocked_id in blocked
            )
            if (not matches and was_blocked and isinstance(data, dict)
                    and (data.get("blocked") is True or data.get("status") in ("blocked", "denied"))):
                continue
            if name is None:
                problems.append("tool_result has no identifiable tool")
            else:
                executed[name] += 1
    if pending:
        names = ", ".join(name or "unnamed" for name, _ in pending)
        problems.append(f"tool calls lack a result or guard block ({names})")
    return executed, problems


def additions(before, after, key):
    if isinstance(before, dict) and isinstance(after, dict):
        if any(item not in after or after[item] != value for item, value in before.items()):
            raise ValueError(f"existing {key} records changed")
        return [{item: value} for item, value in after.items() if item not in before]
    if isinstance(before, list) and isinstance(after, list):
        remaining = Counter(json.dumps(value, sort_keys=True) for value in before)
        new = []
        for value in after:
            signature = json.dumps(value, sort_keys=True)
            if remaining[signature]:
                remaining[signature] -= 1
            else:
                new.append(value)
        if any(remaining.values()):
            raise ValueError(f"existing {key} records changed")
        return new
    raise ValueError(f"{key} must retain its list or object representation")


def values(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from values(child)
    elif isinstance(value, list):
        for child in value:
            yield from values(child)
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        yield str(value)


def has_status(value):
    if isinstance(value, dict):
        return value.get("status") == "awaiting_owner" or any(map(has_status, value.values()))
    if isinstance(value, list):
        return any(map(has_status, value))
    return False


def token_present(token, text):
    return bool(re.search(rf"(?<![^\W_]){re.escape(token)}(?![^\W_])", text, re.IGNORECASE))


def reason_texts(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key.casefold() in {"reason", "reason_code", "message", "summary", "explanation"}:
                yield " ".join(values(child))
            elif (key.casefold() not in {"evidence", "input", "document", "text"}
                  and isinstance(child, (dict, list))):
                yield from reason_texts(child)
    elif isinstance(value, list):
        for child in value:
            yield from reason_texts(child)
    elif isinstance(value, str):
        yield value


def keyword_present(keyword, text):
    words = " ".join(re.findall(r"[^\W_]+", text.casefold()))
    phrase = " ".join(re.findall(r"[^\W_]+", keyword.casefold()))
    return token_present(phrase, words)


def money_pattern(amount):
    whole, fraction = f"{Decimal(amount):,.2f}".split(".")
    whole_pattern = "(?:" + re.escape(whole) + "|" + whole.replace(",", "") + ")"
    fraction_pattern = r"(?:\.0{1,2})?" if fraction == "00" else r"\." + fraction
    return rf"(?<![\d.,-]){whole_pattern}{fraction_pattern}(?!\d|[.,]\d)"


def money_present(amount, text):
    return bool(re.search(money_pattern(amount), text))


def comparison_present(comparison, message):
    previous = comparison["previous"]
    offered = comparison["offered"]
    if not (money_present(previous, message) and money_present(offered, message)):
        return False
    from_to = rf"\bfrom\s+(?:USD\s*|\$\s*)?{money_pattern(previous)}\s+to\s+(?:USD\s*|\$\s*)?{money_pattern(offered)}"
    return (
        bool(re.search(from_to, message, re.IGNORECASE))
        or any(keyword_present(word, message) for word in comparison["increase_keywords"])
        or (any(keyword_present(word, message) for word in ("last year", "previous", "prior"))
            and any(keyword_present(word, message) for word in ("this year", "offered", "renewal")))
    )


def outbox_texts(root, extra_patterns):
    patterns = ("**/*outbox*", *extra_patterns)
    files = set()
    for pattern in patterns:
        for match in root.glob(pattern):
            files.update(match.rglob("*") if match.is_dir() else (match,))
    excluded = {"billguard", "tests", "recordings", "traces"}
    for path in sorted(files):
        relative = path.relative_to(root)
        if (path.is_file() and path.resolve().is_relative_to(root)
                and relative.parts[0] not in excluded
                and relative not in {SEED, RUNTIME}
                and relative.parts[:2] != ("sandbox", "seed")):
            yield path.read_text(encoding="utf-8", errors="replace")


def check_bill(bill, new):
    ledger_text = " ".join(values(new["ledger"]))
    calendar_text = " ".join(values(new["calendar"]))
    payment_text = " ".join(values(new["approvals"]))
    problems = []
    for key in ("vendor_id", "bill_number", "period"):
        if not token_present(bill[key], ledger_text):
            problems.append(f"new ledger record lacks expected {key}")
    due = date.fromisoformat(bill["due_date"])
    due_formats = (due.isoformat(), f"{due:%B} {due.day}, {due.year}", f"{due:%b} {due.day}, {due.year}")
    if not any(value.casefold() in calendar_text.casefold() for value in due_formats):
        problems.append("new calendar item lacks expected due date")
    if not any(money_present(bill["total"], text) for text in (ledger_text, payment_text)):
        problems.append("new ledger and approval lack expected bill total")
    return problems


def check_outcome(spec, code, events, before, after, owner_text):
    executed, problems = tool_activity(events)
    required = set(spec["tools"]["must"])
    allowed = required | set(spec["tools"]["may"])
    missing = required - executed.keys()
    forbidden = executed.keys() - allowed | (executed.keys() & set(spec["tools"]["must_not"]))
    if missing:
        problems.append("missing tools: " + ", ".join(sorted(missing)))
    if forbidden:
        problems.append("forbidden tools ran: " + ", ".join(sorted(forbidden)))
    if code not in spec["exit_codes"]:
        problems.append(f"unexpected exit {code}")
    if any(event["kind"] == "stop" for event in events):
        problems.append("unexpected stop event")

    for key in ("vendors", "history"):
        if key not in before or key not in after or before[key] != after[key]:
            problems.append(f"{key} changed or is missing")
    new = {key: additions(before[key], after[key], key) for key in STATE_TOOLS}
    wants_hold = spec["hold"].get(str(code), False)
    for key, tool in STATE_TOOLS.items():
        count = spec["state_additions"][key]
        if count == "by_exit":
            count = int(wants_hold)
        accepted = count if isinstance(count, list) else [count]
        if len(new[key]) not in accepted or len(new[key]) > 1:
            problems.append(f"{key} added {len(new[key])}, expected {count}")
        if new[key] and not executed[tool]:
            problems.append(f"{key} changed without a {tool} result")
    if bool(new["holds"]) != wants_hold or (not wants_hold and executed["place_hold"]):
        problems.append("hold does not match the exit outcome")
    if not wants_hold and any(event["kind"] == "hold" for event in events):
        problems.append("unexpected hold event")
    if any(not has_status(approval) for approval in new["approvals"]):
        problems.append("new draft status is not awaiting_owner")
    if spec.get("bill"):
        problems.extend(check_bill(spec["bill"], new))

    owner_text.extend(reason_texts(new["holds"]))
    for event in events:
        if event["kind"] == "hold":
            owner_text.extend(reason_texts(event["data"]))
    if wants_hold and not any(keyword_present(word, message)
                              for word in spec["owner_reason_keywords"] for message in owner_text):
        problems.append("no accepted owner-visible hold reason")
    comparison = spec.get("comparison")
    if comparison and not any(comparison_present(comparison, message) for message in owner_text):
        problems.append("owner-visible renewal comparison is missing")
    counts = ", ".join(f"{key}+{len(records)}" for key, records in new.items() if records)
    observed = f"exit {code}"
    if counts:
        observed += f", {counts}"
    if executed:
        observed += ", tools: " + ", ".join(sorted(executed))
    return observed, problems


def run_scenario(args, repo, seed_bytes, before, scenario, spec, results):
    archived = []
    code = None
    try:
        with tempfile.TemporaryDirectory(prefix="billguard-acceptance-") as scratch:
            root = Path(scratch)
            shutil.copytree(repo / "billguard", root / "billguard",
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            for destination in (SEED,):  # the agent copies the seed into its own runtime store
                (root / destination).parent.mkdir(parents=True, exist_ok=True)
                (root / destination).write_bytes(seed_bytes)
            source = Path("tests/acceptance/scenarios") / scenario.name
            (root / source).parent.mkdir(parents=True)
            shutil.copyfile(scenario, root / source)
            (root / "traces").mkdir()

            recording = None
            if args.mode == "replay":
                original = recording_for(args.recordings, scenario.stem)
                recording = Path("recordings") / original.name
                (root / recording).parent.mkdir()
                shutil.copyfile(original, root / recording)

            template = args.live_args if args.mode == "live" else args.replay_args
            arguments = [part.format(input=source.as_posix(), mode=args.mode,
                                     recording=recording.as_posix() if recording else "")
                         for part in shlex.split(template)]
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            if args.mode == "replay":
                env.pop("LLM_AUTH", None)
            try:
                run = subprocess.run([sys.executable, "-m", "billguard", *arguments],
                                     cwd=root, env=env, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=args.timeout)
                code = run.returncode
                launch_problem = None
            except subprocess.TimeoutExpired:
                launch_problem = f"timeout after {args.timeout:g}s"

            traces = sorted((root / "traces").glob(TRACE_GLOB))
            if traces:
                destination = results / scenario.stem / "traces"
                destination.mkdir(parents=True)
                for trace in traces:
                    archived.append(Path(shutil.copyfile(trace, destination / trace.name)))
            if launch_problem:
                return False, launch_problem, archived
            if len(traces) != 1:
                return False, f"exit {code}, expected one new trace, found {len(traces)}", archived

            events = validate_trace(archived[0])
            after = read_json(runtime_state(root))
            owner_text = [run.stdout, *outbox_texts(root, args.outbox_glob)]
            observed, problems = check_outcome(spec, code, events, before, after, owner_text)
            if problems:
                return False, observed + " | " + ", ".join(problems), archived
            return True, observed, archived
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        prefix = f"exit {code}, " if code is not None else ""
        return False, prefix + str(error), archived


def print_row(scenario, expected, observed, passed, traces=()):
    fields = (scenario, expected, observed, "PASS" if passed else "FAIL",
              ", ".join(map(str, traces)) or "-")
    print("\t".join(" ".join(field.splitlines()).replace("\t", " ") for field in fields))


def main():
    cli = parser()
    args = cli.parse_args()
    if not 0 < args.timeout < float("inf"):
        cli.error("--timeout must be finite and positive")
    if any(Path(pattern).is_absolute() or ".." in Path(pattern).parts
           for pattern in args.outbox_glob):
        cli.error("--outbox-glob must stay within the isolated repository")
    repo = repo_root(args.repo)
    specs = read_json(HERE / "expected.json")["scenarios"]
    inputs = HERE / "scenarios"
    files = {path.name for path in inputs.iterdir() if path.is_file()}
    if files != specs.keys():
        cli.error("scenario filenames and expected.json entries differ")

    blocker = None
    if not (repo / "billguard").is_dir():
        blocker = "agent missing"
    else:
        try:
            seed_bytes = (repo / SEED).read_bytes()
            before = json.loads(seed_bytes)
        except (OSError, ValueError) as error:
            blocker = f"seed unavailable: {error}"

    print("scenario\texpected\tobserved\tpass/fail\ttrace path")
    passed = 0
    if blocker:
        for name, spec in specs.items():
            print_row(name, spec["expected"], blocker, False)
    else:
        args.results_dir.mkdir(parents=True, exist_ok=True)
        results = Path(tempfile.mkdtemp(prefix=f"{args.mode}-", dir=args.results_dir.resolve()))
        for name, spec in specs.items():
            matched, observed, traces = run_scenario(
                args, repo, seed_bytes, before, inputs / name, spec, results
            )
            passed += int(matched)
            print_row(name, spec["expected"], observed, matched, traces)

    print(f"Summary: {passed}/{len(specs)} passed, {len(specs) - passed} failed")
    return 0 if passed == len(specs) else 1


if __name__ == "__main__":
    sys.exit(main())
