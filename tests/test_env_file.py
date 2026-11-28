import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from billguard.__main__ import load_env_file


class EnvFileTest(unittest.TestCase):
    def test_reads_known_names_and_shell_wins(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.env'
            path.write_text('LLM_MODEL=from-file\nLLM_BASE_URL="https://example.test/v1"\n'
                            'UNRELATED=ignored\nLLM_AUTH=\n# LLM_RETRIES=9\n', encoding='utf-8')
            with mock.patch.dict(os.environ, {'LLM_MODEL': 'from-shell'}, clear=True):
                load_env_file(path)
                self.assertEqual(os.environ['LLM_MODEL'], 'from-shell')
                self.assertEqual(os.environ['LLM_BASE_URL'], 'https://example.test/v1')
                self.assertNotIn('UNRELATED', os.environ)
                self.assertNotIn('LLM_AUTH', os.environ)
                self.assertNotIn('LLM_RETRIES', os.environ)

    def test_missing_file_is_ignored(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            load_env_file(Path('/nonexistent/.env'))
            self.assertEqual(dict(os.environ), {})


if __name__ == '__main__':
    unittest.main()
