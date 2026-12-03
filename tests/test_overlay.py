import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from reply_overlay import BUTTON_ACTIVE_BG, BUTTON_BG, ReplyOverlay


class OverlaySettingsTests(unittest.TestCase):
    def test_close_report_prompt_is_topmost_and_requests_foreground(self):
        overlay = ReplyOverlay.__new__(ReplyOverlay)
        with patch('reply_overlay.ctypes.WinDLL') as win_dll, \
                patch('reply_overlay.os.startfile') as startfile:
            message_box = win_dll.return_value.MessageBoxW
            message_box.return_value = 7  # No
            overlay.confirm_report_after_stop()
        flags = message_box.call_args.args[3]
        self.assertEqual(flags & 0x00050000, 0x00050000)
        startfile.assert_not_called()

    def test_second_button_opens_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch('reply_overlay.NativeRoot') as root_type, \
                    patch('reply_overlay.process_birth', return_value='test'), \
                    patch.object(ReplyOverlay, 'keep_topmost'), \
                    patch.object(ReplyOverlay, 'refresh'), \
                    patch.object(ReplyOverlay, 'open_settings') as open_settings:
                root = root_type.return_value
                root.winfo_screenwidth.return_value = 1920
                overlay = ReplyOverlay(temporary)
                canvas = root.make_canvas.return_value
                labels = [call.kwargs.get('text')
                          for call in canvas.create_text.call_args_list]
                self.assertEqual(labels[-6:],
                                 ['回复当前窗口', '设置', '暂停', '终止', '查看报告', '副屏'])
                callbacks = [call.args[2] for call in canvas.tag_bind.call_args_list
                             if call.args[:2] == ('button-1', '<Button-1>')]
                self.assertEqual(len(callbacks), 1)
                callbacks[0](None)
                open_settings.assert_called_once()
                self.assertEqual(len(overlay.enabled), 6)

    def test_status_refresh_preserves_hover_and_uses_one_timer(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch('reply_overlay.NativeRoot') as root_type, \
                    patch('reply_overlay.process_birth', return_value='test'), \
                    patch('reply_overlay.screen_switch.button_state',
                          return_value={'label': '副屏', 'color': 'yellow'}), \
                    patch.object(ReplyOverlay, 'keep_topmost'), \
                    patch.object(ReplyOverlay, 'read', return_value={
                        'control': 'running', 'counts': {}, 'pid': '123',
                        'last_error': '', 'heartbeat': str(time.time())}):
                root = root_type.return_value
                root.winfo_screenwidth.return_value = 1920
                canvas = root.make_canvas.return_value
                canvas.create_polygon.side_effect = iter(range(20))
                canvas.create_text.side_effect = iter(range(30, 50))
                overlay = ReplyOverlay(temporary)
                timer = overlay.refresh_timer
                overlay.hover(1, True)
                overlay.refresh()
                root.after_cancel.assert_called_with(timer)
                canvas.itemconfigure.assert_any_call(
                    overlay.rects[1], fill=BUTTON_ACTIVE_BG)
                self.assertEqual(overlay.hovered_index, 1)
                overlay.hover(1, False)
                canvas.itemconfigure.assert_any_call(
                    overlay.rects[1], fill=BUTTON_BG)
                self.assertIsNone(overlay.hovered_index)

    def test_settings_button_launches_mapping_in_settings_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            overlay = ReplyOverlay.__new__(ReplyOverlay)
            overlay.state = Path(temporary)
            overlay.refresh = Mock()
            overlay.log_event = Mock()
            inventory = {'jobs': [{'title': '普工'}],
                         'date': time.strftime('%Y-%m-%d')}
            with patch('reply_overlay._load', return_value=inventory), \
                    patch('reply_overlay.settings_windows', return_value=[]), \
                    patch('reply_overlay.subprocess.Popen') as launch:
                overlay.open_settings()
                command = launch.call_args.args[0]
                self.assertIn('--settings', command)
                self.assertIn(str(overlay.state / 'daily-inventory.json'), command)
                self.assertEqual(command[-2:], ['--state-dir', temporary])


if __name__ == '__main__':
    unittest.main()
