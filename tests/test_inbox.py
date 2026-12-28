from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from billguard.__main__ import main
from billguard.inbox import pending, watch_inbox
from billguard.state import Store
from test_billguard import READS, WRITES, ScriptedModel

REPO = Path(__file__).resolve().parent.parent


class InboxTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        shutil.copytree(REPO / 'sandbox' / 'seed', self.root / 'sandbox' / 'seed')
        (self.root / 'inbox').mkdir()
        shutil.copy(REPO / 'samples' / 'water-bill.txt', self.root / 'inbox' / 'water-bill.txt')
        (self.root / 'inbox' / '.gitkeep').write_text('')
        self.lines = []

    def state(self):
        return json.loads((self.root / 'sandbox' / 'runtime' / 'state.json').read_text())

    def test_pending_yields_file_and_fingerprint_pairs(self):
        folder = self.root / 'inbox'
        path = folder / 'water-bill.txt'
        fingerprint = sha256(path.read_bytes()).hexdigest()
        self.assertEqual(list(pending(self.root, folder, {})), [(path, fingerprint)])
        self.assertEqual(list(pending(self.root, folder, {fingerprint: {}})), [])

    def test_once_processes_each_file_once(self):
        factory = lambda: ScriptedModel(READS, WRITES, 'Done.')
        code = watch_inbox(self.root, Path('inbox'), once=True, watch=False, model_factory=factory, out=self.lines.append)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.state()['approvals']), 1)
        self.assertTrue(any(line.startswith('water-bill.txt: done') for line in self.lines))
        code = watch_inbox(self.root, Path('inbox'), once=True, watch=False, model_factory=factory, out=self.lines.append)
        self.assertEqual(code, 0)
        self.assertIn('nothing new', self.lines[-1])
        self.assertEqual(len(self.state()['approvals']), 1)

    def test_old_stop_all_does_not_block_a_new_watcher(self):
        store = Store(self.root)
        store.request_stop_all()
        time.sleep(0.05)
        factory = lambda: ScriptedModel(READS, WRITES, 'Done.')
        code = watch_inbox(self.root, Path('inbox'), once=True, watch=False, model_factory=factory, out=self.lines.append)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.state()['approvals']), 1)

    def test_replaced_inbox_file_processes_each_version_once(self):
        path = self.root / 'inbox' / 'water-bill.txt'
        first = path.read_bytes()
        second = first.replace(b'BW-2026-11', b'BW-2026-12')
        replacement = path.with_name('.replacement')
        replacement.write_bytes(second)

        def routine_model():
            return ScriptedModel(READS, WRITES, 'Done.')

        def replace_before_run():
            replacement.replace(path)
            return routine_model()

        options = {'once': True, 'watch': False, 'out': self.lines.append}
        self.assertEqual(watch_inbox(self.root, Path('inbox'), model_factory=replace_before_run, **options), 0)
        self.assertEqual(watch_inbox(self.root, Path('inbox'), model_factory=routine_model, **options), 0)
        path.write_bytes(first)
        self.assertEqual(watch_inbox(self.root, Path('inbox'), model_factory=routine_model, **options), 0)
        self.assertIn('nothing new', self.lines[-1])

        state = self.state()
        self.assertEqual([draft['bill_number'] for draft in state['approvals']], ['BW-2026-11', 'BW-2026-12'])
        self.assertEqual(state['holds'], [])
        runtime = self.root / 'sandbox' / 'runtime'
        self.assertEqual([(runtime / row['file']).read_bytes() for row in state['documents']], [first, second])

    def test_inbox_keeps_the_source_path_when_replaced_by_a_symlink(self):
        path = self.root / 'inbox' / 'water-bill.txt'
        first = path.read_bytes()
        target = self.root / 'samples' / 'replacement.txt'
        target.parent.mkdir()
        target.write_bytes(first.replace(b'BW-2026-11', b'BW-2026-12'))
        replacement = path.with_name('.replacement')
        replacement.symlink_to(target)

        def replace_before_run():
            replacement.replace(path)
            return ScriptedModel(READS, WRITES, 'Done.')

        self.assertEqual(watch_inbox(self.root, Path('inbox'), once=True, watch=False,
                                     model_factory=replace_before_run, out=self.lines.append), 0)
        trace = next((self.root / 'traces').glob('run-*.jsonl'))
        self.assertEqual(json.loads(trace.read_text(encoding='utf-8').splitlines()[0])['data']['path'],
                         'inbox/water-bill.txt')
        document, = self.state()['documents']
        self.assertEqual(document['source'], 'inbox/water-bill.txt')
        self.assertEqual((self.root / 'sandbox' / 'runtime' / document['file']).read_bytes(), first)

    def test_stop_all_during_a_run_stops_everything_and_commits_nothing(self):
        root = self.root

        class StopsMidRun(ScriptedModel):
            def complete(self, messages, definitions):
                if self.count:
                    with patch('billguard.__main__.ROOT', root), redirect_stdout(io.StringIO()):
                        if main(['stop', '--all']) != 0:
                            raise AssertionError('The stop command failed.')
                    time.sleep(0.2)
                return super().complete(messages, definitions)

        factory = lambda: StopsMidRun(READS, WRITES, 'Done.')
        code = watch_inbox(self.root, Path('inbox'), once=False, interval=0.1, watch=False,
                           model_factory=factory, out=self.lines.append)
        self.assertEqual(code, 3)
        self.assertTrue(any('stopped' in line for line in self.lines))
        trace = next((root / 'traces').glob('run-*.jsonl'))
        stop = json.loads(trace.read_text().splitlines()[-1])
        self.assertEqual(stop['kind'], 'stop')
        self.assertEqual(stop['data']['source'], 'cli_stop_all')
        self.assertGreaterEqual(stop['data']['stop_latency_seconds'], 0)
        state_file = self.root / 'sandbox' / 'runtime' / 'state.json'
        self.assertTrue(not state_file.exists() or self.state()['approvals'] == [])


if __name__ == '__main__':
    unittest.main()
