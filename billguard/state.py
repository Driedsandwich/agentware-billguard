"""Publish a local state snapshot atomically, under the stop flag lock."""

from contextlib import contextmanager
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile

from .policy import bill_key
from .trace import RUN_ID


STATE_KEYS = {'vendors', 'ledger', 'history', 'approvals', 'holds', 'calendar', 'documents'}
STOP_SOURCES = {'sigint', 'cli_stop', 'cli_stop_all', 'mcp_stop_run'}


class StateError(RuntimeError):
    pass


class Stopped(Exception):
    def __init__(self, source='unknown', requested_at=None):
        super().__init__(source)
        self.source = source
        self.requested_at = requested_at


def sync(handle):
    handle.flush()
    os.fsync(handle.fileno())


def sync_folder(folder):
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class Store:
    def __init__(self, root: Path, replay_id=None):
        self.seed = root / 'sandbox' / 'seed' / 'state.json'
        self.runtime = root / 'sandbox' / 'runtime'
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.snapshots = self.runtime if replay_id is None else self.runtime / 'replays' / replay_id
        self.current = self.snapshots / 'current'

    @contextmanager
    def lock(self):
        with (self.runtime / '.commit.lock').open('a') as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def flag(self, run_id):
        if RUN_ID.fullmatch(run_id) is None:
            raise StateError('Invalid run id.')
        return self.runtime / 'stop' / run_id

    @property
    def stop_all_flag(self):
        return self.runtime / 'stop' / 'ALL'

    def request_stop_all(self):
        """One action for everything: every run and watcher started before this moment stops."""
        with self.lock():
            self.stop_all_flag.parent.mkdir(exist_ok=True)
            self.stop_all_flag.touch()

    def stop_all_since(self, started):
        return self.stop_all_requested_at(started) is not None

    def stop_all_requested_at(self, started):
        try:
            requested_at = self.stop_all_flag.stat().st_mtime
        except FileNotFoundError:
            return None
        return requested_at if requested_at >= started else None

    def run_stop_request(self, run_id):
        flag = self.flag(run_id)
        if not flag.is_file():
            return None
        try:
            with flag.open('rb') as handle:
                source = handle.read(32).decode('ascii').removesuffix('\n')
                if source in STOP_SOURCES:
                    return source, os.fstat(handle.fileno()).st_mtime
        except (OSError, UnicodeError):
            pass
        return 'unknown', None

    def request_stop(self, run_id, source='unknown'):
        flag = self.flag(run_id)
        with self.lock():
            flag.parent.mkdir(exist_ok=True)
            if flag.is_file():
                return
            # Readers check without the commit lock, so publish the complete flag together.
            with tempfile.TemporaryDirectory(dir=flag.parent) as scratch:
                temporary = Path(scratch) / 'flag'
                temporary.write_text((source if source in STOP_SOURCES else 'unknown') + '\n', encoding='ascii')
                temporary.replace(flag)

    def load(self, replay_ledger=None):
        try:
            with self.seed.open(encoding='utf-8') as handle:
                state = json.load(handle)
            if not isinstance(state, dict) or state.keys() != STATE_KEYS or any(not isinstance(value, list) for value in state.values()):
                raise StateError('Sandbox seed has unexpected state collections.')
            with self.lock():
                revision = self.revision()
                if revision is not None:
                    with (self.snapshots / revision / 'state.json').open(encoding='utf-8') as handle:
                        prior = json.load(handle)
                    for key in STATE_KEYS - {'vendors', 'history'}:
                        state[key] = prior[key]
            if replay_ledger is not None:
                # The trace keeps only bill identities. Reuse the full seed row when the identity matches.
                full = {bill_key(row): row for row in state['ledger']}
                state['ledger'] = [full.get(bill_key(row), row) for row in replay_ledger]
            return state, revision
        except (OSError, ValueError, KeyError) as error:
            raise StateError('Sandbox state could not be opened or decoded.') from error

    def revision(self):
        return os.readlink(self.current) if self.current.is_symlink() else None

    def save(self, state, revision, context, stop_check):
        state = deepcopy(state)
        values = context.pending
        collections = ('holds',) if context.held else ('ledger', 'documents', 'calendar', 'approvals')
        for collection in collections:
            if collection not in values:
                continue
            item = values[collection]
            if collection != 'holds' or all(row.get('subject_id') != item['subject_id'] for row in state[collection]):
                state[collection].append(item)
        stop_check()
        self.snapshots.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix='snapshot-', dir=self.snapshots))
        pointer = stage.with_name('.next-' + stage.name)
        published = False
        try:
            archive = stage / 'documents'
            archive.mkdir()
            if revision is not None:
                prior = self.snapshots / revision
                for name in (prior / 'documents').iterdir():
                    stop_check()
                    os.link(name, archive / name.name)
            if not context.held and 'documents' in values:
                filed = stage / values['documents']['file']
                with filed.open('wb') as handle:
                    handle.write(context.document.raw)
                    sync(handle)
            with (stage / 'state.json').open('w', encoding='utf-8') as handle:
                json.dump(state, handle, ensure_ascii=True, indent=2)
                handle.write('\n')
                sync(handle)
            outbox = stage / 'outbox.jsonl'
            if revision is not None:
                shutil.copyfile(self.snapshots / revision / outbox.name, outbox)
            with outbox.open('a+', encoding='utf-8') as handle:
                if 'outbox' in values:
                    notification = {**values['outbox'], 'status': 'held' if context.held else 'done'}
                    handle.seek(0)
                    if not any((row['subject_id'], row['status']) == (notification['subject_id'], notification['status'])
                               for row in map(json.loads, handle)):
                        handle.write(json.dumps(notification, ensure_ascii=True) + '\n')
                sync(handle)
            for folder in (archive, stage):
                sync_folder(folder)
            with self.lock():
                stop_check()
                if self.revision() != revision:
                    raise StateError('Another run committed first. Retry against the latest sandbox state.')
                for name in ('state.json', 'outbox.jsonl', 'documents'):
                    alias = self.snapshots / name
                    if not alias.is_symlink():
                        alias.symlink_to(Path('current') / name)
                pointer.symlink_to(stage.name, target_is_directory=True)
                stop_check()
                os.replace(pointer, self.current)
                published = True
                try:
                    sync_folder(self.snapshots)
                except OSError as error:
                    try:
                        if revision is None:
                            self.current.unlink()
                        else:
                            pointer.symlink_to(revision, target_is_directory=True)
                            os.replace(pointer, self.current)
                        sync_folder(self.snapshots)
                    except OSError as rollback_error:
                        # Keep both snapshots if the durable target of current is uncertain.
                        raise StateError('Could not sync the sandbox snapshot or its rollback.') from rollback_error
                    published = False
                    raise StateError('Could not sync the sandbox snapshot. Previous state restored.') from error
        finally:
            pointer.unlink(missing_ok=True)
            if not published:
                shutil.rmtree(stage, ignore_errors=True)
