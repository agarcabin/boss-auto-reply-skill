import shutil
import subprocess
import unittest
from pathlib import Path


class ReportDateTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node is needed to validate report JavaScript')
    def test_shanghai_presets_and_inclusive_custom_range(self):
        source = (Path(__file__).resolve().parents[1] / 'scripts/reply_report.html').read_text(encoding='utf-8')
        functions = source[source.index('function shanghaiDay'):source.index('function contactOf')]
        script = functions + """
const assert = require('node:assert/strict');
assert.deepEqual(rangeBounds('today', '2026-11-28T16:30:00Z'), ['2026-11-29', '2026-11-29']);
assert.deepEqual(rangeBounds('yesterday', '2026-11-29T12:00:00Z'), ['2026-11-28', '2026-11-28']);
assert.deepEqual(rangeBounds('week', '2026-11-29T12:00:00Z'), ['2026-11-23', '2026-11-29']);
assert.deepEqual(rangeBounds('week', '2026-11-30T12:00:00Z'), ['2026-11-30', '2026-11-30']);
assert.deepEqual(rangeBounds('yesterday', '2024-03-01T00:00:00Z'), ['2024-02-29', '2024-02-29']);
assert.deepEqual(rangeBounds('all'), ['', '']);
assert.equal(inDateRange('2026-11-29T15:59:59Z', '2026-11-29', '2026-11-29'), true);
assert.equal(inDateRange('2026-11-29T16:00:00Z', '2026-11-29', '2026-11-29'), false);
assert.equal(inDateRange('invalid', '2026-11-29', '2026-11-29'), false);
"""
        result = subprocess.run([shutil.which('node'), '-e', script], capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
