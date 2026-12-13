"""早期退出股桥接行情单元测试。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import importlib.util
import unittest

class ExitBridgeTests(unittest.TestCase):
    def test_unchanged_rounded_factor_and_changed_factor_rejected(self):
        self.assertIsNotNone(importlib.util.find_spec('local_exit_quotes'), 'exit bridge not implemented')
        from local_exit_quotes import bridge_factor
        self.assertEqual(bridge_factor(8.1043,8.104,8.104),8.1043)
        with self.assertRaisesRegex(ValueError,'factor'):
            bridge_factor(8.1043,8.104,8.2)
        with self.assertRaisesRegex(ValueError,'factor'):
            bridge_factor(8.1043,7.104,7.104)

if __name__=='__main__': unittest.main()
