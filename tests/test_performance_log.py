import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from performance_log import binding_scope, log_path, request_context, summarize, timed_phase


class PerformanceLogTests(unittest.TestCase):
    def test_default_off_and_chat_binding_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            binding = dict(hwnd=1, pid=2, birth='3', chat_title='current')
            cfg = dict(state_dir=directory, binding=binding)
            with timed_phase(cfg, 'cloud.request'):
                pass
            self.assertFalse(list(Path(directory).rglob('*.jsonl')))
            cfg['performance_log_scope'] = binding_scope(binding)
            path = log_path(cfg)
            token = request_context.set('fixture-request')
            try:
                with timed_phase(cfg, 'uia.verify_receipt') as event:
                    event['route'] = 'tail'
            finally:
                request_context.reset(token)
            record = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(record['request_id'], 'fixture-request')
            self.assertEqual(record['route'], 'tail')
            self.assertGreaterEqual(record['duration_ms'], 0)
            other = dict(cfg, binding=dict(binding, chat_title='another'))
            with timed_phase(other, 'cloud.request'):
                pass
            self.assertIsNone(log_path(other))
            self.assertEqual(len(path.read_text(encoding='utf-8').splitlines()), 1)
            summary = summarize(cfg, 1)
            self.assertEqual(summary['sampled_events'], 1)
            self.assertEqual(summary['phases'][0]['phase'], 'uia.verify_receipt:tail')
            self.assertFalse(summarize(other)['enabled'])

    def test_does_not_log_exception_message(self):
        with tempfile.TemporaryDirectory() as directory:
            binding = dict(hwnd=1, pid=2, birth='3', chat_title='current')
            cfg = dict(state_dir=directory, binding=binding, performance_log_scope=binding)
            with self.assertRaises(ValueError):
                with timed_phase(cfg, 'generation'):
                    raise ValueError('private sample, do not log')
            payload = log_path(cfg).read_text(encoding='utf-8')
            self.assertEqual(json.loads(payload)['error_type'], 'ValueError')
            self.assertNotIn('private sample', payload)


if __name__ == '__main__':
    unittest.main()
