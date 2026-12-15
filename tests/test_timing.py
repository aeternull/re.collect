"""Test-only deadlines must scale without changing the shipped importer."""

import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests import timing


class TimingTests(unittest.TestCase):
    def test_scale_from_environment_and_default(self):
        for value, expected in ((None, 1), ("2.5", 2.5), ("10", 10)):
            with self.subTest(value=value):
                env = os.environ.copy()
                env.pop(timing.VARIABLE, None)
                if value is not None:
                    env[timing.VARIABLE] = value
                script = """from tests.timing import scaled
from tests.test_importer import fresh
import json
with fresh() as cfg:
    print(json.dumps([scaled(5), scaled(15), cfg.timeout, cfg.retry_delays]))
"""
                output = subprocess.check_output([sys.executable, "-B", "-c", script],
                                                 env=env, timeout=timing.scaled(10))
                self.assertEqual(json.loads(output), [5 * expected, 15 * expected, 300,
                                                      [300, 900, 1800, 3600, 7200]])

    def test_invalid_values(self):
        for value in ("", "no", "inf", "nan", "-1", "0", "0.5"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, timing.VARIABLE):
                timing.parse_scale(value)

    def test_poll_scales_deadline_only(self):
        with patch.object(timing, "SCALE", 3), \
                patch.object(timing.time, "monotonic", side_effect=[0, 1, 2, 3]), \
                patch.object(timing.time, "sleep") as sleep:
            self.assertEqual(len(list(timing.poll(1, .02))), 3)
            self.assertEqual(sleep.call_count, 2)
            sleep.assert_called_with(.02)
