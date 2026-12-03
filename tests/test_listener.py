import copy
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import reply
from engine import Store


def conversation(identifier):
    return {
        'conversation_id': identifier, 'candidate_name': identifier,
        'job_id': '测试岗位', 'job_title': '测试岗位',
        'messages': [{'id': identifier + '-question', 'role': 'candidate',
                      'text': '还招人吗', 'kind': 'text'}],
        'draft': '', 'identity_verified': True, 'complete': True,
    }


class ListenerResetTests(unittest.TestCase):
    def run_isolated(self, state, native, cloud):
        config = {'allowed_jobs': ['测试岗位'], 'max_rounds': 0,
                  'mode': 'cloud', 'poll_seconds': 3, 'account': '测试账号'}
        with patch.object(reply, 'STATE', state), \
                patch.object(reply, 'config', return_value=config), \
                patch.object(reply, 'sync_job_selection', return_value=False), \
                patch.object(reply, 'doctor', return_value={
                    'ready_to_listen': True, 'ready_to_send': True}), \
                patch.object(reply, 'ProcessLock', return_value=nullcontext()), \
                patch.object(reply, 'Native', return_value=native), \
                patch.object(reply, 'clear_own_draft', return_value=False), \
                patch.object(reply, 'cloud_preflight', return_value=cloud), \
                patch.object(reply, 'refresh_live_settings', return_value=False), \
                patch('reply.random.uniform', return_value=0), \
                patch('reply_overlay.launch'), \
                patch('reply_records.Recorder'), \
                patch('reply_records.backfill_from_store'):
            reply.listen(send=True)

    def test_watch_only_skips_a_verified_unchanged_current_thread(self):
        native = Mock()
        frame = conversation('A')
        watched = {'state': 'watch', 'conversation_id': 'A', 'fingerprint': 'initial'}
        native.call.side_effect = lambda action: dict(watched) if action == 'watch_current' else {
            'state': 'snapshot', 'snapshot': frame}
        reader = reply.CurrentConversationReader(native)
        self.assertEqual(reader.read()['state'], 'snapshot')
        self.assertEqual(reader.read()['state'], 'unchanged')
        self.assertEqual(sum(c.args[0] == 'read_current' for c in native.call.call_args_list), 1)
        watched['fingerprint'] = 'new candidate message'
        self.assertEqual(reader.read()['state'], 'snapshot')
        reader.resync_at = 0
        self.assertEqual(reader.read()['state'], 'snapshot')
        watched['state'] = 'unavailable'
        self.assertEqual(reader.read()['state'], 'snapshot')

    def test_snapshot_for_reuses_bound_snapshot_until_tail_changes(self):
        native = Mock()
        frame = conversation('A')
        native.call.return_value = {'state': 'watch', 'conversation_id': 'A',
                                    'fingerprint': 'same'}
        reader = reply.CurrentConversationReader(native)
        reader.fingerprint = 'same'
        self.assertIs(reader.snapshot_for('A', frame), frame)
        native.read.assert_not_called()
        native.call.return_value = {'state': 'watch', 'conversation_id': 'A',
                                    'fingerprint': 'changed'}
        native.read.return_value = conversation('A')
        self.assertIsNot(reader.snapshot_for('A', frame), frame)
        native.read.assert_called_once()

    def test_exchange_request_is_not_probed_when_nothing_is_pending(self):
        store = Mock()
        store.setting.return_value = ''
        native = Mock()
        self.assertTrue(reply.accept_pending_exchange(native, store))
        native.call.assert_not_called()
        snapshot = {'exchange_request': True}
        native.call.return_value = {'state': 'none'}
        self.assertTrue(reply.accept_pending_exchange(native, store, snapshot))
        native.call.assert_called_once_with('accept_exchange_request')
        self.assertFalse(snapshot['exchange_request'])

    def test_detection_continues_during_generation_and_serves_other_threads(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            store = Store(state / 'reply.sqlite3')
            snapshots = {cid: conversation(cid) for cid in ('A', 'B', 'C')}
            store.queue_unread(snapshots['A'], ['测试岗位'])
            first_started = Event()
            burst_observed = Event()
            selected = 'A'
            unread = []
            generated = []
            sends = []
            scans = 0

            class Native:
                def call(self, action, **kwargs):
                    nonlocal scans
                    if action == 'scan':
                        scans += 1
                        if scans > 40:
                            store.control('stop')
                        if first_started.is_set() and not unread and not burst_observed.is_set():
                            unread.extend(['B', 'C'])
                            snapshots['A']['messages'].extend([
                                {'id': 'A-2', 'role': 'candidate', 'text': '几点上班'},
                                {'id': 'A-3', 'role': 'candidate', 'text': '提供住宿吗'},
                            ])
                        if (store.pending() and any(
                                len(row['snapshot']['messages']) == 3 for row in store.pending())
                                and store.next_unread_opening('测试账号')):
                            burst_observed.set()
                        return {'complete': True, 'unread_ids': list(unread)}
                    if action == 'read_current':
                        return {'state': 'snapshot', 'snapshot': copy.deepcopy(snapshots[selected])}
                    return {'state': 'none'}

                def scan(self, deep=False):
                    return self.call('scan')

                def read(self, cid, **kwargs):
                    nonlocal selected
                    selected = cid
                    if cid in unread:
                        unread.remove(cid)
                    return copy.deepcopy(snapshots[cid])

                def send(self, snapshot, text):
                    receipt = self.send_many(snapshot, [[text]])
                    return dict(receipt, message_id=receipt['message_ids'][0], text=text)

                def send_many(self, snapshot, groups):
                    cid = snapshot['conversation_id']
                    texts = [text for group in groups for text in group]
                    sends.append((cid, texts))
                    message_ids = []
                    for index, text in enumerate(texts):
                        message_id = f'{cid}-receipt-{index}'
                        message_ids.append(message_id)
                        snapshots[cid]['messages'].append(
                            {'id': message_id, 'role': 'recruiter', 'text': text})
                    if len(sends) == 3:
                        store.control('stop')
                    return {'state': 'sent', 'conversation_id': cid, 'job_id': snapshot['job_id'],
                            'message_ids': message_ids, 'texts': texts}

            class Cloud:
                def generate(self, request):
                    snapshot = request['snapshot']
                    cid = snapshot['conversation_id']
                    generated.append((cid, len(snapshot['messages'])))
                    if cid == 'A' and len(snapshot['messages']) == 1:
                        first_started.set()
                        if not burst_observed.wait(2):
                            raise AssertionError('the listener stopped detecting during generation')
                        return {'action': 'reply', 'text': '过期回复'}
                    if cid == 'A':
                        segments = ['正在招聘', '八点上班', '提供住宿']
                        return {'action': 'reply', 'text': ' '.join(segments), 'segments': segments,
                                'items': [{'segments': [segment]} for segment in segments]}
                    return {'action': 'reply', 'text': '正在招聘'}

            self.run_isolated(state, Native(), Cloud())
            self.assertEqual(generated, [('A', 1), ('B', 1), ('C', 1), ('A', 3)])
            self.assertEqual(sends, [('B', ['正在招聘']), ('C', ['正在招聘']),
                                     ('A', ['正在招聘', '八点上班', '提供住宿'])])
            reopened = Store(state / 'reply.sqlite3')
            reopened.recover()
            for snapshot in snapshots.values():
                self.assertEqual(reopened.queue_unread(snapshot, ['测试岗位'])['state'], 'observed')
            self.assertEqual(reopened.pending(), [])
            self.assertEqual(reopened.status()['counts']['sent'], 3)

    def test_accepting_exchange_does_not_force_repeat_of_previous_reply(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            store = Store(state / 'reply.sqlite3')
            selected = conversation('selected')
            selected['exchange_request'] = True
            selected['messages'].append({
                'id': 'previous-reply', 'role': 'recruiter',
                'text': '白班是7:30到19:30', 'kind': 'text'})
            actions = []

            class Native:
                def call(self, action):
                    actions.append(action)
                    return ({'state': 'accepted'} if action == 'accept_exchange_request'
                            else {'state': 'snapshot', 'snapshot': selected})

                def scan(self, deep=False):
                    store.control('stop')
                    return {'complete': True, 'unread_ids': [], 'visible_conversation_count': 0}

            cloud = Mock()
            self.run_isolated(state, Native(), cloud)
            cloud.generate.assert_not_called()
            self.assertEqual(store.pending(), [])
            reads = [index for index, action in enumerate(actions) if action == 'read_current']
            self.assertLess(actions.index('accept_exchange_request'), reads[1])

    def test_cloud_timeout_defers_only_its_own_conversation(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            store = Store(state / 'reply.sqlite3')
            snapshots = {cid: conversation(cid) for cid in ('slow', 'next')}
            for snapshot in snapshots.values():
                store.queue_unread(snapshot, ['测试岗位'])
            calls = []
            polls = 0

            class Native:
                def call(self, action, **kwargs):
                    nonlocal polls
                    if action == 'scan':
                        polls += 1
                        if polls > 30:
                            store.control('stop')
                        return {'complete': True, 'unread_ids': []}
                    return {'state': 'none'}

                def read(self, cid, **kwargs):
                    return snapshots[cid]

                def send(self, snapshot, text):
                    cid = snapshot['conversation_id']
                    calls.append('send:' + cid)
                    store.control('stop')
                    return {'state': 'sent', 'conversation_id': cid, 'job_id': snapshot['job_id'],
                            'text': text, 'message_id': 'fake-receipt'}

            class Cloud:
                def generate(self, request):
                    cid = request['snapshot']['conversation_id']
                    calls.append('generate:' + cid)
                    if cid == 'slow':
                        raise ValueError('cloud_unavailable')
                    return {'action': 'reply', 'text': '正在招聘'}

            self.run_isolated(state, Native(), Cloud())
            self.assertEqual(calls, ['generate:slow', 'generate:next', 'send:next'])
            self.assertEqual([row['snapshot']['conversation_id'] for row in store.pending()], ['slow'])

    def test_closed_conversation_is_cancelled_without_cloud_generation(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            store = Store(state / 'reply.sqlite3')
            store.queue_unread(conversation('closed'), ['测试岗位'])

            class Native:
                def call(self, action):
                    return {'state': 'closed', 'conversation_id': 'closed'}

                def scan(self, deep=False):
                    store.control('stop')
                    return {'complete': True, 'unread_ids': [], 'visible_conversation_count': 0}

            cloud = Mock()
            self.run_isolated(state, Native(), cloud)
            cloud.generate.assert_not_called()
            self.assertEqual(store.pending(), [])
            self.assertEqual(store.status()['counts'].get('cancelled'), 1)

    def test_current_reply_is_followed_by_fresh_left_list_scan(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            store = Store(state / 'reply.sqlite3')
            store.queue_unread(conversation('old'), ['测试岗位'])
            store.request_current_reply()
            events = []
            selected = conversation('selected')

            class Native:
                def call(self, action, **kwargs):
                    events.append(action)
                    if action == 'scan':
                        return {'complete': True, 'unread_ids': []}
                    if action == 'inbox_counts':
                        return {'visible_conversation_count': 5,
                                'visible_unread_conversation_count': 3}
                    return {'state': 'snapshot', 'snapshot': copy.deepcopy(selected)}

                def read(self, identifier, **kwargs):
                    events.append('read:' + identifier)
                    if identifier == 'left-first':
                        store.control('stop')
                        return conversation(identifier)
                    return copy.deepcopy(selected)

                def send(self, snapshot, text):
                    events.append('send:' + snapshot['conversation_id'])
                    selected['messages'].append({
                        'id': 'receipt', 'role': 'recruiter',
                        'text': text, 'kind': 'text'})
                    return {
                        'state': 'sent', 'conversation_id': snapshot['conversation_id'],
                        'job_id': snapshot['job_id'], 'text': text,
                        'message_id': 'receipt'}

                def scan(self, deep=False):
                    events.append('scan')
                    return {'complete': True, 'unread_ids': ['left-first', 'left-second'],
                            'visible_conversation_count': 2}

            class Cloud:
                def generate(self, request):
                    events.append('generate:' + request['snapshot']['conversation_id'])
                    return {'action': 'reply', 'text': '还在招聘'}

            config = {'allowed_jobs': ['测试岗位'], 'max_rounds': 0,
                      'mode': 'cloud', 'poll_seconds': 3, 'account': '测试账号'}
            with patch.object(reply, 'STATE', state), \
                    patch.object(reply, 'config', return_value=config), \
                    patch.object(reply, 'sync_job_selection', return_value=False), \
                    patch.object(reply, 'doctor', return_value={
                        'ready_to_listen': True, 'ready_to_send': True}), \
                    patch.object(reply, 'ProcessLock', return_value=nullcontext()), \
                    patch.object(reply, 'Native', return_value=Native()), \
                    patch.object(reply, 'clear_own_draft', return_value=False), \
                    patch.object(reply, 'cloud_preflight', return_value=Cloud()), \
                    patch.object(reply, 'refresh_live_settings', return_value=False), \
                    patch('reply.random.uniform', return_value=0), \
                    patch('reply_overlay.launch'), \
                    patch('reply_records.Recorder'), \
                    patch('reply_records.backfill_from_store'):
                reply.listen(send=True)
            self.assertIn('send:selected', events)
            self.assertIn('read:left-first', events)
            self.assertNotIn('read:old', events)
            self.assertNotIn('generate:old', events)
            self.assertLess(events.index('send:selected'), events.index('read:left-first'))
            self.assertLess(events.index('send:selected'), events.index('scan'))
            self.assertEqual(events.count('scan'), 1)

    def test_opened_unread_survives_red_dot_clear_and_native_read_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            store = Store(state / 'reply.sqlite3')
            attempted = []
            scans = []
            sent = []
            account = '测试账号'

            class Native:
                def call(self, action, **kwargs):
                    if action == 'scan':
                        return {'complete': True, 'unread_ids': []}
                    return {'state': 'none'}

                def scan(self, deep=False):
                    scans.append(deep)
                    if len(scans) == 1:
                        return {
                            'complete': True, 'unread_ids': ['first', 'second'],
                            'unread_contacts': {'first': {'candidate_name': 'first', 'job_title': '测试岗位'}},
                        }
                    store.control('stop')
                    return {'complete': True, 'unread_ids': []}

                def read(self, cid, **kwargs):
                    snapshot = conversation(cid)
                    if len(attempted) < 2:
                        opening = store.next_unread_opening(account, in_progress=True)
                        if opening is None or opening['conversation'] != cid:
                            raise AssertionError('unread opening must be committed before native read')
                        attempted.append((cid, kwargs.get('restore_all')))
                        if len(attempted) == 1:
                            raise RuntimeError('COMError')
                    elif cid == 'second':
                        snapshot['messages'].append(
                            {'id': 'already-answered', 'role': 'recruiter', 'text': '已答复'})
                    return snapshot

                def send(self, snapshot, text):
                    cid = snapshot['conversation_id']
                    sent.append(cid)
                    return {'state': 'sent', 'conversation_id': cid, 'job_id': snapshot['job_id'],
                            'message_id': 'new-receipt', 'text': text}

            cloud = Mock()
            cloud.generate.return_value = {'action': 'reply', 'text': '还在招聘'}
            self.run_isolated(state, Native(), cloud)
            self.assertEqual(attempted, [('first', False), ('first', True)])
            self.assertEqual(sent, ['first'])
            self.assertIsNone(store.next_unread_opening(account))
            with store.db() as db:
                openings = db.execute(
                    'SELECT o.conversation,o.state,o.reason,q.state FROM unread_openings o '
                    'LEFT JOIN requests q ON q.id=o.request ORDER BY o.id').fetchall()
            self.assertEqual([tuple(row) for row in openings], [
                ('first', 'pending', '', 'sent'),
                ('second', 'observed', 'latest_message_not_candidate', None),
            ])


if __name__ == '__main__':
    unittest.main()
