import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from segmentation import split_reply_text


class SegmentationTests(unittest.TestCase):
    def test_period_question_and_second_comma_are_split_without_punctuation(self):
        text = '甲，乙，丙，丁。问题一？问题二？'
        self.assertEqual(
            split_reply_text(text),
            ['甲，乙', '丙，丁', '问题一', '问题二'])

    def test_semicolons_become_comma_boundaries(self):
        parts = split_reply_text('甲；乙，丙，丁')
        self.assertEqual(parts, ['甲，乙', '丙，丁'])
        self.assertFalse(any('；' in part for part in parts))

    def test_keeps_every_message_in_order(self):
        parts = split_reply_text('一，二，三，四，五，六，七，八，九')
        self.assertEqual(parts, ['一，二', '三，四', '五，六', '七，八', '九'])


if __name__ == '__main__':
    unittest.main()
