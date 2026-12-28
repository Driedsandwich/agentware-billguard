"""Unattended inbox: process every new bill dropped into a folder, one run each.

A file is processed once per content fingerprint. The watcher stops when the owner presses
Ctrl-C or runs `python -m billguard stop --all`; the run in progress is cancelled and commits nothing.
"""

from hashlib import sha256
import json
import time

from .controller import run
from .ingest import FILE_TYPES, MAX_BYTES, display_path
from .state import Store

STATUS = {0: 'done', 1: 'error', 2: 'held for the owner', 3: 'stopped'}


def seen_path(root):
    return root / 'sandbox' / 'runtime' / 'inbox_seen.json'


def load_seen(root):
    try:
        data = json.loads(seen_path(root).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_seen(root, seen):
    path = seen_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(seen, indent=1, sort_keys=True), encoding='utf-8')
    temporary.replace(path)


def pending(root, folder, seen):
    """Yield each unseen file's path and content fingerprint."""
    for path, digest, _, _ in _pending_inputs(root, folder, seen):
        yield path, digest


def _pending_inputs(root, folder, seen):
    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.name.startswith('.') or path.suffix.lower() not in FILE_TYPES:
            continue
        try:
            resolved = path.resolve(strict=True)
            source = display_path(path, root, resolved=resolved)
            with resolved.open('rb') as handle:
                raw = handle.read(MAX_BYTES + 1)
                fingerprint = sha256(raw)
                if len(raw) > MAX_BYTES:
                    for chunk in iter(lambda: handle.read(MAX_BYTES), b''):
                        fingerprint.update(chunk)
        except (FileNotFoundError, NotADirectoryError):
            continue
        digest = fingerprint.hexdigest()
        if digest not in seen:
            yield path, digest, raw, source


def watch_inbox(root, folder, *, once=False, interval=5.0, watch=True, interrupted=None,
                model_factory=None, out=print, sleep=time.sleep):
    """Return 0 when the inbox is drained (with once) or 3 when stopped."""
    root = root.resolve()
    folder = (root / folder).resolve() if not folder.is_absolute() else folder.resolve()
    folder.relative_to(root)  # inputs stay inside the repository so traces keep relative paths
    folder.mkdir(parents=True, exist_ok=True)
    store = Store(root)
    started = time.time()
    seen = load_seen(root)
    counts = {}
    shown = folder.relative_to(root).as_posix()
    out(f'Watching {shown}/ for bills. Stop with Ctrl-C or: python -m billguard stop --all')

    def stopped():
        return (interrupted is not None and interrupted.is_set()) or store.stop_all_since(started)

    while True:
        for path, digest, raw, source in _pending_inputs(root, folder, seen):
            if stopped():
                break
            model = model_factory() if model_factory else None
            code, run_id = run(root, path, model, watch=watch, interrupted=interrupted,
                               input_bytes=raw, input_source=source)
            label = STATUS.get(code, f'exit {code}')
            counts[label] = counts.get(label, 0) + 1
            out(f'{path.name}: {label} (run {run_id})')
            if code == 3:
                break
            seen[digest] = {'file': path.relative_to(root).as_posix(), 'run_id': run_id, 'exit_code': code}
            save_seen(root, seen)
        if stopped():
            out('Stopped. ' + ', '.join(f'{n} {k}' for k, n in sorted(counts.items())))
            return 3
        if once:
            out('Inbox drained. ' + (', '.join(f'{n} {k}' for k, n in sorted(counts.items())) or 'nothing new'))
            return 0
        waited = 0.0
        while waited < interval and not stopped():
            sleep(0.2)
            waited += 0.2
