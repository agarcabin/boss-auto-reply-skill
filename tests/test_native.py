import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from native_uia import (Bridge, classify_message, is_platform_notice_text,
                        is_closed_conversation_text, contact_card_kind,
                        is_recall_notice_text,
                        normalized_editor_text, parse_contact_texts, parse_job_card_texts,
                        recover_inventory_title)
from reply_overlay import BUTTON_WIDTH, button_geometry


class NativeParserTests(unittest.TestCase):
    def test_native_send_many_accepts_more_than_three_batches(self):
        bridge = Bridge.__new__(Bridge)
        expected = {'conversation_id': 'conversation', 'job_id': 'job'}
        groups = [[f'消息{i}'] for i in range(5)]
        bridge.send_segments = Mock(side_effect=[
            {'message_ids': [str(i)], 'texts': group} for i, group in enumerate(groups)
        ])
        bridge.snapshot = Mock(return_value=expected)
        bridge.verify_batch_continuation = Mock()
        receipt = bridge.send_many(expected, groups)
        self.assertEqual(receipt['texts'], [group[0] for group in groups])
        self.assertEqual(bridge.verify_batch_continuation.call_count, 4)

    def test_recall_notice_text(self):
        for text in ('你撤回了一条消息', '王琪撤回了一条消息',
                     '对方撤回了一条消息', '撤回了一条消息'):
            self.assertTrue(is_recall_notice_text(text), text)
        self.assertFalse(is_recall_notice_text('撤回消息怎么设置'))
        self.assertFalse(is_recall_notice_text('你好'))

    def test_sticker_message_ignores_emoji_but_not_files(self):
        b = Bridge.__new__(Bridge)
        b.cfg = {'profile': {'message_text_class': 'text'}}
        message = object()
        b.all = lambda node: [SimpleNamespace(CurrentClassName='emotion-item')]
        b.text_values = lambda *args, **kwargs: []
        self.assertTrue(b.is_sticker_message(message))
        b.all = lambda node: [SimpleNamespace(CurrentClassName='file-card')]
        self.assertFalse(b.is_sticker_message(message))
        b.all = lambda node: []
        self.assertTrue(b.is_sticker_message(message))
        b.text_values = lambda *args, **kwargs: ['😀']
        self.assertTrue(b.is_sticker_message(message))
        b.text_values = lambda *args, **kwargs: ['简历.pdf']
        self.assertFalse(b.is_sticker_message(message))

    def test_contact_card_kind(self):
        self.assertEqual(contact_card_kind(
            '15867886420\n史佳玲的手机号： 15867886420\n复制手机号', 'recruiter'), 'phone')
        self.assertEqual(contact_card_kind(
            'samplewx123\n候选人的微信号：samplewx123\n复制微信号', 'recruiter'), 'wechat')
        self.assertEqual(contact_card_kind('我的微信号：samplewx123', 'candidate'), 'wechat')
        self.assertEqual(contact_card_kind('我的手机号：13812345678', 'candidate'), 'phone')
        self.assertEqual(contact_card_kind('方便的话留个联系方式', 'recruiter'), '')

    def test_receipt_preview_requires_exact_tail_same_thread_and_empty_editor(self):
        b = Bridge.__new__(Bridge)
        b.cfg = {'profile': {'item_class': 'row', 'name_class': 'header',
                             'editor_class': 'editor', 'message_class': 'message'}}
        root = object()
        pane = SimpleNamespace(CurrentClassName='conversation-message')
        row = SimpleNamespace(CurrentIsOffscreen=False)
        marker = SimpleNamespace(CurrentClassName='geek-item selected')
        header = SimpleNamespace(CurrentIsOffscreen=False)
        editor = SimpleNamespace(CurrentIsOffscreen=False)
        messages = [SimpleNamespace(id='old', role='candidate', text='上班时间', CurrentIsOffscreen=False),
                    SimpleNamespace(id='new', role='recruiter', text='早上八点', CurrentIsOffscreen=False)]
        b.bound = lambda: root
        b.exact_class_elements = lambda root, token: SimpleNamespace(
            Length=len(parts[token]), GetElement=parts[token].__getitem__)
        parts = {'row': [row], 'header': [header], 'editor': [editor], 'message': messages}
        b.walker = SimpleNamespace(GetFirstChildElement=lambda _: marker,
                                   GetParentElement=lambda _: pane, GetLastChildElement=lambda _: messages[-1])
        b.rid = id
        b.contact_id = Mock(return_value='thread')
        b.contact_fields = lambda _: {'candidate_name': '测试', 'job_title': '岗位'}
        b.text_values = lambda _: ['测试']
        b.editor_text = Mock(return_value='')
        b.message_role = lambda node: node.role
        b.message_body = lambda node: node.text
        b.identity = lambda node, text: node.id
        before = {'candidate_name': '测试', 'job_title': '岗位', 'conversation_id': 'thread',
                  'messages': [{'id': 'old', 'role': 'candidate', 'text': '上班时间'}]}
        self.assertEqual(b.receipt_preview(before, '早上八点')['id'], 'new')
        messages[-1].text = '测试:\n上班时间\n早上八点'
        quoted = b.receipt_preview(before, '早上八点')
        self.assertEqual(quoted['id'], 'new')
        self.assertEqual(quoted['text'], '测试:\n上班时间\n早上八点')
        messages[-1].text = '早上八点'
        self.assertIsNone(b.receipt_preview(before, '九点'))
        b.editor_text.return_value = '人工草稿'
        self.assertIsNone(b.receipt_preview(before, '早上八点'))
        b.editor_text.return_value = ''
        b.contact_id.return_value = 'other-thread'
        self.assertIsNone(b.receipt_preview(before, '早上八点'))
        b.contact_id.return_value = 'thread'
        messages.insert(1, SimpleNamespace(id='interleaved', role='candidate', text='宿舍呢', CurrentIsOffscreen=False))
        self.assertIsNone(b.receipt_preview(before, '早上八点'))

    def test_receipt_preview_miss_falls_back_to_full_snapshot(self):
        b = Bridge.__new__(Bridge)
        b.receipt_preview = Mock(return_value=None)
        prior = {'conversation_id': 'thread', 'messages': [{'id': 'old', 'role': 'candidate', 'text': '你好'}]}
        receipt = {'id': 'new', 'role': 'recruiter', 'text': '您好'}
        complete = dict(prior, messages=[*prior['messages'], receipt], draft='')
        b.snapshot = Mock(return_value=complete)
        self.assertEqual(b.await_send_receipt(prior, '您好'), (receipt, complete))
        b.snapshot.assert_called_once()
        b.snapshot.reset_mock()
        b.receipt_preview.return_value = receipt
        self.assertEqual(b.await_send_receipt(prior, '您好'), (receipt, complete))
        b.snapshot.assert_not_called()

    def test_quoted_reply_body_matches_the_sent_segment(self):
        from reply_records import reply_text_matches
        self.assertTrue(reply_text_matches('史佳玲:\n你好还在吗\n在的', '在的'))
        self.assertFalse(reply_text_matches('你好还在吗\n在的', '在的'))
        self.assertFalse(reply_text_matches('史佳玲:\n你好还在吗', '你好还在吗'))

    def test_draft_context_change_distinguishes_first_submit_from_partial_send(self):
        bridge = Bridge.__new__(Bridge)
        bridge.clear_draft = Mock()
        before = {'conversation_id': 'current', 'job_id': 'job', 'candidate_name': '测试'}
        fresh = dict(before, draft='自动草稿')
        with self.assertRaisesRegex(ValueError, '^pre_send_context_changed$'):
            bridge.abort_before_submit(fresh, before, '自动草稿', prior_submit=False)
        bridge.clear_draft.assert_called_once_with('自动草稿')
        with self.assertRaisesRegex(ValueError, '^context_changed_during_typing$'):
            bridge.abort_before_submit(dict(fresh, draft='人工草稿'), before, '自动草稿', prior_submit=True)
        bridge.clear_draft.assert_called_once()

    def test_multi_part_send_requires_unchanged_context_between_segments(self):
        before = {'conversation_id': 'test', 'job_id': 'job', 'messages': [
            {'id': 'question', 'role': 'candidate', 'text': '你好'}]}
        receipt = {'id': 'receipt', 'role': 'recruiter', 'text': '您好'}
        after = dict(before, messages=[*before['messages'], receipt])
        Bridge.verify_batch_continuation(before, after, ['receipt'])
        after['messages'].append({'id': 'new', 'role': 'candidate', 'text': '在哪上班'})
        with self.assertRaisesRegex(ValueError, 'context_changed_between_reply_segments'):
            Bridge.verify_batch_continuation(before, after, ['receipt'])

    def test_closed_conversation_notice_is_recognized(self):
        self.assertTrue(is_closed_conversation_text('沟通职位已关闭，打开职位可吸引更多牛人'))
        self.assertFalse(is_closed_conversation_text('请问这个职位什么时候关闭'))

    def test_new_conversation_job_can_be_verified_by_its_job_card(self):
        bridge = Bridge.__new__(Bridge)
        bridge.cfg = {'profile': {'job_class': 'position-name', 'message_root_class': 'conversation-main'}}
        bridge.single_text = Mock(side_effect=ValueError('native_control_not_unique:position-name'))
        bridge.one = Mock(return_value='conversation')
        cards = [SimpleNamespace(CurrentName='12月2日 沟通的职位-普工操作/五险一金/包吃住')]
        bridge.nodes = lambda root, token, visible=False: cards if token == 'message-card-top-title' else []
        self.assertEqual(bridge.conversation_job_title('root'), '普工操作/五险一金/包吃住')
        cards.append(SimpleNamespace(CurrentName='12月1日 沟通的职位-其他岗位'))
        with self.assertRaisesRegex(ValueError, 'job_title_not_unique'):
            bridge.conversation_job_title('root')

    def test_bottom_exchange_bar_is_accepted_through_native_invoke(self):
        for notice in ('对方希望和您交换微信，您是否同意',
                       '对方想和您交换电话，您是否同意',
                       '对方想发送附件简历给您，您是否同意'):
            with self.subTest(notice=notice):
                self.assert_exchange_accepted(notice)

    def assert_exchange_accepted(self, notice):
        expected_kind = ('换微信' if '微信' in notice else
                         '换电话' if '电话' in notice else '求简历')
        request = SimpleNamespace(
            CurrentName=notice,
            CurrentControlType=50020, CurrentIsOffscreen=False,
            CurrentBoundingRectangle=SimpleNamespace(left=0, top=400, right=250, bottom=450))
        button = SimpleNamespace(
            CurrentName='同意', CurrentControlType=50005, CurrentIsOffscreen=False,
            CurrentBoundingRectangle=SimpleNamespace(left=260, top=400, right=320, bottom=450))
        history = SimpleNamespace(CurrentName=notice, CurrentControlType=50020,
                                  CurrentIsOffscreen=False)
        nodes = [request, button, history]
        bar = SimpleNamespace(CurrentClassName='notice-list notice-blue-list')
        bridge = Bridge.__new__(Bridge)
        bridge.cfg = {'profile': {}}
        bridge.bound = lambda: 'root'
        bridge.all = lambda root: nodes
        bridge.walker = SimpleNamespace(GetParentElement=lambda node: bar
                                        if node is request or node is button else None)
        bridge.rid = lambda bar: 'bar'
        invoke = Mock()
        invoke.Invoke.side_effect = lambda: nodes.__setitem__(slice(None), [history])
        bridge.pattern = Mock(return_value=invoke)
        bridge.confirm_exchange_dialog = Mock(return_value=None)
        result = bridge.accept_exchange_request()
        self.assertEqual(result['state'], 'accepted')
        invoke.Invoke.assert_called_once()
        bridge.confirm_exchange_dialog.assert_called_once_with(expected_kind)

    def test_phone_confirm_accepts_mobile_wording(self):
        dialog = SimpleNamespace(
            CurrentIsOffscreen=False,
            CurrentBoundingRectangle=SimpleNamespace(left=100, top=100, right=300, bottom=140))
        confirm = SimpleNamespace(
            CurrentIsOffscreen=False,
            CurrentBoundingRectangle=SimpleNamespace(left=310, top=150, right=370, bottom=190))
        bridge = Bridge.__new__(Bridge)
        bridge.cfg = {'binding': {'hwnd': 1}}
        bridge.bound = lambda: 'root'
        bridge.find_all_named = Mock(
            side_effect=lambda root, text: [dialog] if text == '确定与对方交换手机吗？'
            else [confirm] if text == '确定' else [])
        bridge.click_node_center = Mock(return_value='screen_click')
        self.assertEqual(bridge.confirm_exchange_dialog('换电话'), 'screen_click')

    def test_closed_conversation_never_accepts_exchange(self):
        bridge = Bridge.__new__(Bridge)
        bridge.bound = lambda: 'root'
        bridge.conversation_closed = lambda root: True
        self.assertEqual(bridge.accept_exchange_request()['state'], 'closed')

    def test_contact_row_with_unread_count(self):
        fields = parse_contact_texts(['1', '11月20日', '小张', '普工/操作工', '两班倒吗'])
        self.assertEqual(fields['unread'], '1')
        self.assertEqual(fields['candidate_name'], '小张')
        self.assertEqual(fields['job_title'], '普工/操作工')
        self.assertEqual(fields['preview'], '两班倒吗')

    def test_contact_row_without_unread_count(self):
        fields = parse_contact_texts(['昨天', '舒苹', '装配工', '是中介吗'])
        self.assertEqual(fields['unread'], '')
        self.assertEqual(fields['candidate_name'], '舒苹')

    def test_contact_row_accepts_current_day_time(self):
        fields = parse_contact_texts(['12:19', '孙先生', '国际销售经理', '[已读]', '您好'])
        self.assertEqual(fields['candidate_name'], '孙先生')
        self.assertEqual(fields['job_title'], '国际销售经理')

    def test_contact_row_accepts_just_now(self):
        fields = parse_contact_texts(['刚刚', '陈先生', '普工', '你好'])
        self.assertEqual(fields['candidate_name'], '陈先生')

    def test_contact_row_rejects_unknown_shape(self):
        with self.assertRaises(ValueError):
            parse_contact_texts(['小张', '普工/操作工', '两班倒吗'])

    def calibration_bridge(self):
        bridge = Bridge.__new__(Bridge)
        bridge.cfg = {'profile': {'editor_class': 'editor', 'list_class': 'inbox',
                                  'item_class': 'row', 'unread_class': 'badge'}}
        bridge.bound = Mock(return_value='root')
        bridge.one = Mock(return_value='inbox')
        bridge.nodes = Mock(side_effect=lambda root, token, visible=False: {
            ('root', 'editor'): [],
            ('inbox', 'row'): ['numeric_badge', 'visual_badge', 'read'],
            ('visual_badge', 'badge'): ['badge'],
        }.get((root, token), []))
        bridge.contact_fields = Mock(side_effect=lambda row: {
            'unread': '2' if row == 'numeric_badge' else '', 'preview': '消息'})
        bridge.contact_id = Mock(side_effect=lambda fields, row: row)
        bridge.invoke = Mock()
        return bridge

    def test_draft_calibration_selects_a_read_conversation(self):
        bridge = self.calibration_bridge()
        self.assertEqual(bridge.open_read_calibration_chat(), 'read')
        bridge.invoke.assert_called_once_with('read')

    def test_draft_calibration_leaves_an_all_unread_list_untouched(self):
        bridge = self.calibration_bridge()
        bridge.contact_fields.return_value = {'unread': '1', 'preview': '消息'}
        bridge.contact_fields.side_effect = None
        bridge.type_editor_text = Mock()
        with self.assertRaisesRegex(ValueError, 'draft_test_no_read_conversation'):
            bridge.draft_test('测试输入')
        bridge.invoke.assert_not_called()
        bridge.type_editor_text.assert_not_called()

    def test_draft_calibration_refuses_an_existing_human_draft(self):
        bridge = self.calibration_bridge()
        bridge.nodes = Mock(return_value=['editor'])
        bridge.editor_text = Mock(return_value='人工草稿')
        with self.assertRaisesRegex(ValueError, 'human_draft_present'):
            bridge.open_read_calibration_chat()
        bridge.invoke.assert_not_called()

    def test_inbox_counts_do_not_navigate_on_a_nonzero_menu_badge(self):
        bridge = self.calibration_bridge()
        bridge.listing_records = Mock(return_value=[{'unread': True}, {'unread': False}])
        bridge.menu_unread_count = Mock(return_value=12)
        self.assertEqual(bridge.inbox_counts(), {
            'visible_conversation_count': 2, 'visible_unread_conversation_count': 1,
            'menu_unread_count': 12})
        bridge.listing_records.assert_called_once_with(visible_only=True)
        bridge.invoke.assert_not_called()

    def test_empty_editor_object_replacement_is_ignored(self):
        self.assertEqual(normalized_editor_text('\ufeff\ufffc\u200b\r\n'), '')
        self.assertEqual(normalized_editor_text('测试回复\ufffc'), '测试回复')

    def test_long_inventory_title_is_recovered_from_ellipsized_name(self):
        name = ('普工组装工+长白班/倒班+保底6500+年底结清'
                '普工组装工+长白班/倒班+保底…集温州 (6.5-8K)')
        self.assertEqual(
            recover_inventory_title(name, ['集', '温州', ' (6.5-8K)']),
            '普工组装工+长白班/倒班+保底6500+年底结清')

    def test_short_inventory_title_keeps_exact_name(self):
        self.assertEqual(
            recover_inventory_title('年前结清+装配普工+吃住无忧集温州 (6-7K)',
                                    ['集', '温州', ' (6-7K)']),
            '年前结清+装配普工+吃住无忧')

    def test_job_management_card_exposes_company(self):
        card = parse_job_card_texts([
            '白班/临时工 22 元计时+年前结清', '集', '美硕科技', '温州',
            '经验不限', '学历不限', '7000-7500元/月', '开放中'])
        self.assertEqual(card['company'], '美硕科技')
        self.assertEqual(card['city'], '温州')
        self.assertEqual(card['status'], 'active')

    def test_message_direction_uses_direct_native_children(self):
        self.assertEqual(classify_message(
            ['text', 'figure'], ['item-friend'], ['item-myself'], ['system-message']), 'candidate')
        self.assertEqual(classify_message(
            ['text'], ['item-friend'], ['item-myself'], ['system-message']), 'recruiter')
        self.assertEqual(classify_message(
            ['message-card-wrap blue'], ['item-friend'], ['item-myself'], ['system-message']), 'system')
        self.assertEqual(classify_message(
            ['item-system'], ['item-friend'], ['item-myself'], ['system-message']), 'system')
        self.assertEqual(classify_message(
            ['item-friend'], ['item-friend'], ['item-myself'], ['system-message']), 'candidate')
        self.assertEqual(classify_message(
            ['message-time'], ['item-friend'], ['item-myself'], ['system-message']), 'unknown')

    def test_boss_consumption_notice_is_system_text(self):
        self.assertTrue(is_platform_notice_text(
            '该职位是集招职位，回复需消耗沟通权益。本条消息不消耗权益'))
        self.assertFalse(is_platform_notice_text('你好，这个岗位还招人吗？'))

    def test_clear_selection_failure_is_reported_not_raised(self):
        class Node:
            CurrentClassName = 'chat-label-item selected'
            CurrentIsOffscreen = False

        bridge = Bridge.__new__(Bridge)
        bridge.bound = lambda: object()
        bridge.all = lambda root: [Node()]
        bridge.text_values = lambda node: ['全部']
        def fail(node):
            raise RuntimeError('NULL COM pointer access')
        bridge.invoke = fail
        result = bridge.clear_selection()
        self.assertEqual(result['state'], 'selection_clear_unconfirmed')
        self.assertIn('NULL COM pointer access', result['error'])

    def test_editor_verification_ignores_trimmed_trailing_space(self):
        bridge = Bridge.__new__(Bridge)
        bridge.editor_text = lambda editor: '第一句结束。'
        bridge.wait_editor_text('editor', '第一句结束。 ')

    def test_overlay_has_room_for_six_action_buttons(self):
        geometry = button_geometry()
        self.assertEqual(len(geometry['widths']), 6)
        self.assertLessEqual(
            geometry['x'] + sum(geometry['widths']) + geometry['gap'] * 5,
            BUTTON_WIDTH)

    def test_boss_login_notice_is_confirmed_via_native_button(self):
        class Node:
            def __init__(self, name='', control_type=0, class_name='', offscreen=False):
                self.CurrentName = name
                self.CurrentControlType = control_type
                self.CurrentClassName = class_name
                self.CurrentIsOffscreen = offscreen

        notice = Node('您的账号已经登录过了，请勿重复登录。', 50020)
        confirm = Node('确定', 50000, 'MdTextButton')
        dialog = Node('www.zhipin.com 显示', 50032, 'RootView')

        class FakeUia:
            def __init__(self):
                self.calls = 0

            def ElementFromHandle(self, hwnd):
                self.calls += 1
                return 'window-before' if self.calls == 1 else 'window-after'

        bridge = Bridge.__new__(Bridge)
        bridge.uia = FakeUia()
        bridge.all = lambda root: (
            [dialog] if root == 'window-before'
            else [notice, confirm] if root is dialog else [])
        invoked = []
        bridge.invoke = lambda node: invoked.append(node) or 'msaa_default_action'

        self.assertEqual(bridge.dismiss_boss_login_notice(1), 'dismissed')
        self.assertEqual(invoked, [confirm])


if __name__ == '__main__':
    unittest.main()
