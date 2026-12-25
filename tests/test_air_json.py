"""air.json lists each file of the runner image: its path in the image, its source here and its mode."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
# The Klokast base refuses any other target; see doc/airunner.md#runner-source of klokast-box.
ALLOWED = ('etc/motd', 'etc/bash/', 'etc/tmux.conf', 'etc/codex/', 'usr/local/bin/klokast-air-', 'usr/local/lib/klokast-air/')


class AirJsonTest(unittest.TestCase):
    def test_each_file_has_a_source_an_allowed_target_and_a_mode(self):
        value = json.loads((ROOT / 'air.json').read_text())
        self.assertEqual(sorted(value), ['files', 'schema_version'])
        for target, item in value['files'].items():
            with self.subTest(target=target):
                self.assertEqual(sorted(item), ['mode', 'source'])
                self.assertTrue(target.startswith(ALLOWED))
                self.assertIn(item['mode'], ('0644', '0755'))
                self.assertTrue((ROOT / item['source']).is_file())


if __name__ == '__main__':
    unittest.main()
