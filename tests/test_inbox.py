import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from billguard.inbox import watch_inbox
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

    def test_stop_all_during_a_run_stops_everything_and_commits_nothing(self):
        root = self.root

        class StopsMidRun(ScriptedModel):
            def complete(self, messages, definitions):
                if self.count:
                    Store(root).request_stop_all()
                    time.sleep(0.2)
                return super().complete(messages, definitions)

        factory = lambda: StopsMidRun(READS, WRITES, 'Done.')
        code = watch_inbox(self.root, Path('inbox'), once=False, interval=0.1, watch=False,
                           model_factory=factory, out=self.lines.append)
        self.assertEqual(code, 3)
        self.assertTrue(any('stopped' in line for line in self.lines))
        state_file = self.root / 'sandbox' / 'runtime' / 'state.json'
        self.assertTrue(not state_file.exists() or self.state()['approvals'] == [])


if __name__ == '__main__':
    unittest.main()
