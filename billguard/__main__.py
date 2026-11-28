"""Command-line entry point for BillGuard."""

import argparse
import os
from pathlib import Path
import shutil
import signal
import sys
from threading import Event

from .controller import run
from .llm import ModelError, ReplayModel
from .state import StateError, Store
from .trace import RUN_ID


ROOT = Path(__file__).resolve().parent.parent


def trace_path(value):
    if RUN_ID.fullmatch(value):
        return ROOT / 'traces' / f'run-{value}.jsonl'
    return Path(value)


def replay_source(model, override):
    if override is not None:
        return override
    value = model.input.get('path')
    if isinstance(value, str):
        path = ROOT / value
        if (not Path(value).is_absolute() and path.resolve().is_relative_to(ROOT.resolve()) and path.is_file()):
            return path
    raise ModelError('Provide the original input file as the second replay argument.')


ENV_NAMES = {'LLM_AUTH', 'LLM_BASE_URL', 'LLM_MODEL', 'LLM_TIMEOUT_SECONDS', 'LLM_RETRIES',
             'LLM_INPUT_USD_PER_MILLION', 'LLM_OUTPUT_USD_PER_MILLION'}


def load_env_file(path=None):
    """Read NAME=value lines from .env for the known LLM_* names; the shell environment wins."""
    path = path or ROOT / '.env'
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return
    for line in lines:
        name, sep, value = line.strip().partition('=')
        name = name.removeprefix('export ').strip()
        value = value.strip().strip('"').strip("'")
        if sep and name in ENV_NAMES and value and name not in os.environ:
            os.environ[name] = value


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m billguard')
    commands = parser.add_subparsers(dest='command', required=True)
    live = commands.add_parser('run', help='process one input using the live model')
    live.add_argument('input', type=Path)
    live.add_argument('--watch', action='store_true')
    replay = commands.add_parser('replay', help='process one input with recorded model responses')
    replay.add_argument('trace')
    replay.add_argument('input', type=Path, nargs='?')
    replay.add_argument('--watch', action='store_true')
    stop = commands.add_parser('stop', help='request cancellation of one run, or of everything with --all')
    stop.add_argument('run_id', nargs='?')
    stop.add_argument('--all', action='store_true', help='stop every running run and inbox watcher now')
    inbox = commands.add_parser('watch', help='process every new bill dropped into a folder, unattended')
    inbox.add_argument('folder', type=Path, nargs='?', default=Path('inbox'))
    inbox.add_argument('--once', action='store_true', help='process what is there now, then exit')
    inbox.add_argument('--interval', type=float, default=5.0)
    inbox.add_argument('--quiet', action='store_true', help='one line per bill instead of every event')
    show = commands.add_parser('trace', help='print a JSONL trace by run id or path')
    show.add_argument('trace')
    commands.add_parser('mcp', help='serve BillGuard over MCP stdio')
    args = parser.parse_args(argv)
    load_env_file()
    try:
        if args.command == 'mcp':
            from .mcp_server import serve
            return serve(ROOT)
        if args.command == 'trace':
            with trace_path(args.trace).open(encoding='utf-8') as handle:
                shutil.copyfileobj(handle, sys.stdout)
            return 0
        if args.command == 'stop' and args.all:
            Store(ROOT).request_stop_all()
            print('Stop requested for every run and inbox watcher.')
            return 0
        if args.command == 'stop':
            if not args.run_id or RUN_ID.fullmatch(args.run_id) is None or not trace_path(args.run_id).is_file():
                raise StateError('No trace found for this run id.')
            Store(ROOT).request_stop(args.run_id)
            print(f'Stop requested for {args.run_id}.')
            return 0
        if args.command == 'watch':
            from .inbox import watch_inbox
            interrupted = Event()
            previous = signal.signal(signal.SIGINT, lambda signum, frame: interrupted.set())
            try:
                return watch_inbox(ROOT, args.folder, once=args.once, interval=args.interval,
                                   watch=not args.quiet, interrupted=interrupted)
            finally:
                signal.signal(signal.SIGINT, previous)
        model = ReplayModel(trace_path(args.trace)) if args.command == 'replay' else None
        path = replay_source(model, args.input) if model is not None else args.input
        interrupted = Event()

        def on_interrupt(signum, frame):
            interrupted.set()

        previous = signal.signal(signal.SIGINT, on_interrupt)
        try:
            code, run_id = run(ROOT, path, model, watch=args.watch, interrupted=interrupted, announce=True)
        finally:
            signal.signal(signal.SIGINT, previous)
        if not args.watch:
            status = {0: 'Done', 1: 'Error', 2: 'Held for the owner', 3: 'Stopped'}[code]
            print(f'{status}. Trace at traces/run-{run_id}.jsonl')
        return code
    except (ModelError, StateError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except OSError:
        print('Could not open the requested file or sandbox.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
