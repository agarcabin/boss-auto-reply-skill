import json
import subprocess
import tempfile
import unittest
from pathlib import Path


EDGE = Path(r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe')


class ReportBrowserTests(unittest.TestCase):
    @unittest.skipUnless(EDGE.is_file(), 'Edge is needed for report UI validation')
    def test_date_buttons_change_rows_and_metrics_in_a_real_browser(self):
        template = (Path(__file__).resolve().parents[1] / 'scripts/reply_report.html').read_text(encoding='utf-8')
        data = {'generated_at': '2026-11-29T12:00:00+08:00', 'records': [
            {'conversation_id': 'a', 'candidate_name': '测试甲',
             'first_message_time': '2026-11-01T12:00:00+08:00',
             'last_reply_time': '2026-11-29T12:00:00+08:00', 'message_count': 3,
             'messages': [
                 {'id': 'q1', 'role': 'candidate', 'text': '上班时间'},
                 {'id': 'q2', 'role': 'candidate', 'text': '厂址'},
                 {'id': 'a1', 'role': 'recruiter', 'text': '我先确认一下'},
             ],
             'handoffs': [
                 {'message_id': 'q1', 'question': '上班时间', 'reason': '知识库无法确认'},
                 {'message_id': 'q2', 'question': '厂址', 'reason': '知识库无法确认'},
             ]},
            {'conversation_id': 'b', 'candidate_name': '测试乙',
             'last_reply_time': '2026-11-28T12:00:00+08:00', 'message_count': 2},
            {'conversation_id': 'c', 'candidate_name': '测试丙',
             'last_reply_time': '2026-11-20T12:00:00+08:00', 'message_count': 3},
        ]}
        template = template.replace(
            '<script id="embeddedData" type="application/json"></script>',
            '<script id="embeddedData" type="application/json">'
            + json.dumps(data, ensure_ascii=False) + '</script>')
        checks = """
<script>
const results = [];
function checkRange(mode, expected) {
  document.querySelector(`[data-range="${mode}"]`).click();
  const rows = document.querySelectorAll('#rows tr').length;
  const metric = document.querySelector('#metrics .value').textContent;
  results.push([mode, rows === expected && metric === String(expected)]);
}
checkRange('all', 3);
document.querySelector('#rows tr button').click();
const notes = [...document.querySelectorAll('#transcript .handoff-note')];
results.push(['inline handoffs', notes.length === 2
  && notes.every((note) => note.previousElementSibling.classList.contains('bubble-wrap')
    && note.textContent.includes(note.previousElementSibling.querySelector('.bubble > :last-child').textContent))]);
state.rangeMode = 'custom';
el('dateFrom').value = '2026-11-28';
el('dateTo').value = '2026-11-29';
el('dateTo').dispatchEvent(new Event('change'));
results.push(['custom', document.querySelectorAll('#rows tr').length === 2]);
el('dateFrom').value = '2026-11-30';
el('dateTo').dispatchEvent(new Event('change'));
results.push(['invalid', el('dateError').textContent.length > 0 && document.querySelectorAll('#rows tr').length === 0]);
document.body.dataset.qaResult = results.every((item) => item[1]) ? 'passed' : JSON.stringify(results);
</script>
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            page = root / 'report.html'
            page.write_text(template.replace('</body>', checks + '</body>'), encoding='utf-8')
            result = subprocess.run([
                str(EDGE), '--headless', '--disable-gpu', '--no-first-run',
                '--user-data-dir=' + str(root / 'browser-profile'),
                '--dump-dom', '--virtual-time-budget=2000', page.as_uri(),
            ], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=25)
            self.assertIn('data-qa-result="passed"', result.stdout,
                          next((line for line in result.stdout.splitlines() if 'data-qa-result=' in line), ''))


if __name__ == '__main__':
    unittest.main()
