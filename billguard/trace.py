"""Write a machine-readable record and a compact live monitor."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from threading import Lock
from uuid import uuid4

from .monitor import line as monitor_line


RUN_ID = re.compile(r'\d{8}T\d{6}Z-[0-9a-f]{8}')
TERMINAL_EVENTS = {'stop', 'end', 'error'}
EVENTS = {'input', 'observe', 'decide', 'tool_call', 'tool_result', 'guard_block', 'hold', 'outbound_request'} | TERMINAL_EVENTS
PATHS = re.compile(
    r'\b(?:file|https?|ftp)://[^\s<>"\']+|'
    r'(?<![\w])(?:[A-Za-z]:[\\/]|\\\\)[^\s<>"\']+|'
    r'(?<![\w.\-/])(?:~[^/\s]*/|/+)[^\s<>"\']*', re.IGNORECASE,
)


def utc_now():
    return datetime.now(timezone.utc)


class Trace:
    def __init__(self, root, watch=False):
        directory = root / 'traces'
        directory.mkdir(parents=True, exist_ok=True)
        self.run_id = f'{utc_now():%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}'
        self.path = directory / f'run-{self.run_id}.jsonl'
        self.handle = self.path.open('x', encoding='utf-8')
        self.watch = watch
        self.started = utc_now()
        self.lock = Lock()
        self.finished = False
        self.seq = 0
        self.local_paths = {str(root.resolve()), str(Path.home())} - {'/', '.'}
        self.bearer = os.environ.get('LLM_AUTH', '').strip()

    def safe_text(self, value):
        if self.bearer:
            value = value.replace(self.bearer, '[redacted]')
        for path in sorted(self.local_paths, key=len, reverse=True):
            value = value.replace(path, '[local path]')
        return PATHS.sub('[redacted path]', value)

    def clean(self, value, *, clean_keys=False):
        if isinstance(value, str):
            return self.safe_text(value)
        if isinstance(value, dict):
            return {(self.safe_text(key) if clean_keys else key): self.clean(item, clean_keys=clean_keys)
                    for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.clean(item, clean_keys=clean_keys) for item in value]
        return value

    def log(self, kind, data):
        if kind not in EVENTS:
            raise ValueError('Unknown trace event.')
        with self.lock:
            if self.finished or self.handle.closed:
                return False
            self.seq += 1
            safe = self.clean(data)
            event = {'ts': utc_now().isoformat(), 'run_id': self.run_id, 'seq': self.seq, 'kind': kind, 'data': safe}
            self.handle.write(json.dumps(event, ensure_ascii=True, allow_nan=False, separators=(',', ':')) + '\n')
            self.handle.flush()
            self.finished = kind in TERMINAL_EVENTS
            if self.watch:
                text = monitor_line(self.run_id, (utc_now() - self.started).total_seconds(), kind, safe)
                if text:
                    print(text, flush=True)
            return True

    def close(self):
        with self.lock:
            self.handle.close()
