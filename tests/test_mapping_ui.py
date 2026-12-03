import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from mapping_window import AUTO_START_SECONDS, MappingWindow, visible_row_count
from company_match import choose_cloud_position, match_cloud_company
from preferences import Preferences


class MappingLayoutTests(unittest.TestCase):
    def test_auto_start_waits_five_minutes(self):
        self.assertEqual(AUTO_START_SECONDS, 300)

    def test_visible_rows_are_bounded_from_one_to_five_and_a_half(self):
        self.assertEqual(visible_row_count(0), 1.0)
        self.assertEqual(visible_row_count(1), 1.0)
        self.assertEqual(visible_row_count(4), 4.0)
        self.assertEqual(visible_row_count(5), 5.0)
        self.assertEqual(visible_row_count(6), 5.5)
        self.assertEqual(visible_row_count(20), 5.5)

    def test_empty_preferences_file_is_migrated(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / '岗位对应关系.json').write_text('{}', encoding='utf-8')
            preferences = Preferences(root)
            self.assertEqual(preferences.data, {'version': 1, 'accounts': {}})
            self.assertEqual(json.loads((root / '岗位对应关系.json').read_text(encoding='utf-8')),
                             {'version': 1, 'accounts': {}})

    def test_boss_company_matches_cloud_project_and_position(self):
        projects = ['05 吉利桐乡', '10 温州美硕', '16寰采星']
        aliases = {'无锡星驱动力科技': '05 吉利桐乡'}
        self.assertEqual(
            match_cloud_company('无锡星驱动力科技', projects, aliases),
            '05 吉利桐乡')
        self.assertEqual(
            match_cloud_company('美硕科技', projects),
            '10 温州美硕')
        self.assertEqual(
            choose_cloud_position('白班/临时工 22 元计时', ['两班倒', '长白班']),
            '')

    def test_single_position_is_selected_and_empty_catalog_stays_blank(self):
        self.assertEqual(choose_cloud_position('普工', ['装配设备操作工']),
                         '装配设备操作工')
        self.assertEqual(choose_cloud_position('普工', []), '')

    def test_unknown_boss_company_is_not_guessed(self):
        self.assertIsNone(
            match_cloud_company('浙江锐泰', ['05 吉利桐乡', '16寰采星']))

    def test_company_change_clears_previous_position_for_multiple_choices(self):
        window = MappingWindow.__new__(MappingWindow)
        window.cloud_catalog = {'企业': ['长白班', '两班倒']}
        window.persist_row = Mock()
        row = {'boss': {'title': '白班普工'}, 'cloud': Mock(),
               'position': Mock(), 'position_box': MagicMock()}
        row['cloud'].get.return_value = '企业'
        window.change_company(row)
        row['position'].set.assert_called_once_with('')
        row['position_box'].configure.assert_called_once_with(state='readonly')

    def test_saved_manual_position_is_restored_but_auto_guess_is_cleared(self):
        for auto_filled, expected in [(False, '长白班'), (True, '')]:
            with self.subTest(auto_filled=auto_filled):
                window = MappingWindow.__new__(MappingWindow)
                window.inventory = {'account': '测试账号'}
                window.preferences = Mock()
                window.preferences.company_aliases.return_value = {}
                window.cloud_catalog = {'企业': ['长白班', '两班倒']}
                window.projects = ['企业']
                window.boss_jobs = {}
                window.update_ready = Mock()
                window.saved_choice = Mock(return_value={
                    'cloud_company': '企业', 'cloud_position': '长白班',
                    'enabled': True, 'auto_filled': auto_filled})
                row = {'boss': {'title': '白班普工'}, 'cloud': Mock(),
                       'position': Mock(), 'position_box': MagicMock(),
                       'company_box': MagicMock(), 'company_label': Mock(),
                       'enabled': Mock()}
                row['cloud'].get.return_value = '企业'
                window.rows = [row]
                window.cloud_loaded()
                row['position'].set.assert_called_once_with(expected)
                window.preferences.update.assert_not_called()


if __name__ == '__main__':
    unittest.main()
