import sys
import unittest
from urllib.error import HTTPError
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from cloud import (Cloud, DEFAULT_FALLBACK_REPLIES, decompose_question,
                   finalize_reply, first_greeting, lead_reply_with_direct_answer,
                   similar_reply, _fallback_variants)


class CloudTests(unittest.TestCase):
    def setUp(self):
        self.client = Cloud({'cloud_username': '小八', 'allowed_jobs': ['项目A']})
        selector = patch('cloud.FALLBACK_SELECTOR', lambda options: options[0])
        selector.start()
        self.addCleanup(selector.stop)
        self.request = {'snapshot': {'job_id': '项目A', 'job_title': '岗位1', 'messages': [
            {'id': '1', 'role': 'recruiter', 'text': '你好'},
            {'id': '2', 'role': 'candidate', 'text': '工资呢'}]}}

    def result(self):
        return {'context_scope': 'request', 'conversation_saved': False, 'needs_verification': False,
                'styles': [{'style': '自然亲切', 'replies': ['这个岗位的工资需要面议。'], 'evidence_ids': [1]}],
                'sources': [{'id': 'e', 'project': '项目A', 'visibility': 'public', 'text': '工资面议'}]}

    def test_completed_fallback_leaves_only_new_questions_for_cloud(self):
        from cloud import active_questions

        request = {'snapshot': {'messages': [
            {'role': 'candidate', 'id': 'old', 'text': '可以预支工资嘛'},
            {'role': 'candidate', 'id': 'same', 'text': '可以预支工资吗？上班可以带手机吗？'},
            {'role': 'candidate', 'id': 'new', 'text': '手机只能休息时用吗？'},
        ]}, 'completed_questions': [
            {'message_id': 'old', 'question': '可以预支工资嘛', 'fallback': True},
            {'message_id': 'same', 'question': '上班可以带手机吗'},
        ]}
        self.assertEqual([m['text'] for m in active_questions(request)], ['手机只能休息时用吗？'])
        request['snapshot']['messages'].pop()
        self.assertEqual(self.client.generate(request)['reason'], 'questions_already_handled')

    def test_wechat_invitation_runs_every_other_round_with_blue_collar_copy(self):
        from cloud import add_reply_guidance
        messages = [{'role': 'recruiter', 'text': '你好'},
                    {'role': 'candidate', 'text': '工资咋样'}]
        request = {'snapshot': {'messages': messages, 'job_title': '普工操作'},
                   'wechat_already_requested': False,
                   'recent_reply_rounds': [{'wechat_guided': False}]}
        answer = {'action': 'reply', 'text': '计时 一小时22元 供您参考',
                  'segments': ['计时', '一小时22元', '供您参考'],
                  'items': [{'segments': ['计时', '一小时22元']}, {'segments': ['供您参考']}]}
        output = add_reply_guidance(request, answer)
        self.assertEqual(output['segments'][0], '计时')
        self.assertIn('工厂环境', output['segments'][-1])
        self.assertIn('微信', output['segments'][-1])
        self.assertEqual(output['items'][-1]['segments'][-1], output['segments'][-1])
        self.assertTrue(output['wechat_guided'])
        repeated = dict(request, recent_reply_rounds=[{'wechat_guided': True}])
        self.assertEqual(add_reply_guidance(repeated, answer), answer)
        self.assertEqual(add_reply_guidance(dict(request, wechat_already_requested=True), answer), answer)
        messages[-1]['text'] = '不用加微信，平台聊'
        self.assertEqual(add_reply_guidance(request, answer), answer)

    def test_wechat_guidance_uses_white_collar_copy(self):
        from cloud import add_reply_guidance
        request = {
            'snapshot': {'messages': [{'role': 'candidate', 'text': '具体做什么'}],
                         'job_title': '销售顾问'},
            'wechat_already_requested': False,
            'recent_reply_rounds': [{'wechat_guided': False}],
        }
        answer = {'action': 'reply', 'segments': ['负责客户开发'],
                  'text': '负责客户开发'}
        output = add_reply_guidance(request, answer)
        self.assertIn('工作详细内容', output['segments'][-1])
        self.assertIn('工作详细要求', output['segments'][-1])

    def test_conversation_only_reply_does_not_add_wechat_guidance(self):
        from cloud import add_reply_guidance
        request = {
            'snapshot': {'messages': [{'role': 'candidate', 'text': '你是真人吗'}],
                         'job_title': '普工操作'},
            'wechat_already_requested': False,
            'recent_reply_rounds': [{'wechat_guided': False}],
        }
        answer = {
            'action': 'reply', 'segments': ['我是招聘助手，可以帮您了解岗位'],
            'text': '我是招聘助手，可以帮您了解岗位',
            'items': [{'segments': ['我是招聘助手，可以帮您了解岗位'],
                       'status': 'conversation'}],
        }
        self.assertEqual(add_reply_guidance(request, answer), answer)

    def test_polar_question_gets_short_answer_before_explanation(self):
        result = {
            'action': 'reply',
            'segments': ['是线下面试，统一安排在工作日', '这块我向经理确认一下'],
            'text': '是线下面试，统一安排在工作日 这块我向经理确认一下',
            'items': [
                {'segments': ['是线下面试，统一安排在工作日'],
                 'answered_questions': [{'question': '直接线下面试吗？'}]},
                {'segments': ['这块我向经理确认一下'],
                 'handoff': {'source': 'knowledge_gap'},
                 'answered_questions': [{'question': '可以先线上电话沟通吗？'}]},
            ],
        }
        output = lead_reply_with_direct_answer(result)
        self.assertEqual(output['segments'][0], '是的，线下面试，统一安排在工作日')
        self.assertEqual(output['segments'][1], '这块我向经理确认一下')

    def test_schedule_permission_question_gets_keyi_first(self):
        result = {
            'action': 'reply',
            'segments': ['面试是统一安排的，挑个方便的日子过来就好'],
            'text': '面试是统一安排的，挑个方便的日子过来就好',
            'items': [{
                'segments': ['面试是统一安排的，挑个方便的日子过来就好'],
                'answered_questions': [{'question': '我可以后天过来吗？'}],
            }],
        }
        output = lead_reply_with_direct_answer(result)
        self.assertEqual(
            output['segments'][0],
            '可以的，面试是统一安排的，挑个方便的日子过来就好')

    def test_candidate_acknowledgement_gets_at_most_one_closing(self):
        snapshot = dict(self.request['snapshot'], messages=[
            {'role': 'recruiter', 'text': '早上八点上班'},
            {'role': 'candidate', 'text': '好的谢谢'},
        ])
        result = self.client.generate({'snapshot': snapshot})
        self.assertEqual(result['segments'], ['不客气，这是应该的'])
        snapshot['messages'].extend([
            {'role': 'recruiter', 'text': result['text']},
            {'role': 'candidate', 'text': '好'},
        ])
        self.assertEqual(self.client.generate({'snapshot': snapshot})['action'], 'skip')

    def test_thanks_closing_invites_wechat_only_when_eligible(self):
        recruiter = {'role': 'recruiter', 'text': '主要做汽车线束装配'}
        thanks = {'role': 'candidate', 'text': '谢啦，辛苦你了'}
        snapshot = dict(self.request['snapshot'], messages=[recruiter, thanks])
        request = {'snapshot': snapshot, 'wechat_already_requested': False,
                   'recent_reply_rounds': [{'wechat_guided': False}]}
        result = self.client.generate(request)
        self.assertEqual(result['segments'], ['不客气的', '后面有想了解的，可以加一下微信，随时联系'])
        self.assertTrue(result['wechat_guided'])
        for excluded in (dict(request, wechat_already_requested=True),
                         dict(request, recent_reply_rounds=[{'wechat_guided': True}]),
                         dict(request, recent_reply_rounds=[]),
                         dict(request, snapshot=dict(snapshot, messages=[
                             {'role': 'candidate', 'text': '不用加微信，平台聊'}, recruiter, thanks])),
                         dict(request, snapshot=dict(snapshot, messages=[
                             {'role': 'candidate', 'text': '我的微信号：samplewx123'}, recruiter, thanks]))):
            self.assertEqual(self.client.generate(excluded)['segments'], ['不客气，这是应该的'])
        snapshot['messages'].extend([{'role': 'recruiter', 'text': result['text']}, thanks])
        self.assertEqual(self.client.generate(request)['action'], 'skip')

    def test_second_fallback_in_three_rounds_adds_one_relevant_prompt(self):
        from cloud import guide_after_fallback
        answer = {'action': 'reply', 'segments': ['班次是白班', '这项我先确认一下'],
                  'text': '班次是白班 这项我先确认一下',
                  'items': [
                      {'segments': ['班次是白班']},
                      {'segments': ['这项我先确认一下'], 'handoff': {'source': 'knowledge_gap'}},
                  ], 'handoffs': [{'question': '福利'}]}
        request = {'snapshot': {
            'job_id': '05 吉利桐乡', 'job_title': '普工操作/五险一金/包吃住',
            'work_location': '浙江省嘉兴市桐乡市',
            'knowledge_position': '综合岗位',
            'messages': [
                {'role': 'candidate', 'text': '工作内容是什么？班次咋排？福利呢？'},
            ]}, 'recent_reply_rounds': [{'includes_fallback': False}, {'includes_fallback': True}]}
        guided = guide_after_fallback(request, answer)
        self.assertEqual(guided['segments'][0], '班次是白班')
        self.assertEqual(guided['segments'][-1], '您能接受在桐乡市上班吗')
        self.assertEqual(guided['items'][-1]['segments'][-1], guided['segments'][-1])
        self.assertEqual(guided['handoffs'], answer['handoffs'])
        self.assertTrue(guided['topic_guided'])
        for rounds in ([], [{'includes_fallback': True, 'topic_guided': True}],
                       [{'includes_fallback': True}, {'includes_fallback': True}]):
            self.assertEqual(guide_after_fallback(dict(request, recent_reply_rounds=rounds), answer), answer)
        request['snapshot']['messages'].append({'role': 'candidate', 'text': '我只想知道福利'})
        self.assertEqual(guide_after_fallback(request, answer), answer)

    def test_recruiting_question_is_answered_locally_after_smalltalk(self):
        snapshot = dict(self.request['snapshot'], knowledge_position='岗位A',
                        job_recruiting_active=True)
        snapshot['messages'] = [
            {'id': '1', 'role': 'candidate', 'text': '你好'},
            {'id': '2', 'role': 'candidate', 'text': '好久不聊了'},
            {'id': '3', 'role': 'candidate', 'text': '你们还在招人吗'},
        ]
        with patch.object(self.client, 'capabilities',
                          return_value={'external_api': True, 'hr_turn_items': 1}), \
                patch.object(self.client, 'request') as request:
            output = self.client.generate({'snapshot': snapshot})
            request.assert_not_called()
        self.assertEqual(output['action'], 'reply')
        self.assertEqual(output['segments'], ['你好', '这个岗位目前还在招'])

    def test_split_recruiting_item_uses_local_answer(self):
        snapshot = dict(self.request['snapshot'], knowledge_position='岗位A',
                        job_recruiting_active=True)
        snapshot['messages'] = [
            {'id': 'turn', 'role': 'candidate', 'text': '你们还在招人吗？工资多少？'},
        ]
        result = {
            'ok': True, 'mode': 'hr', 'context_scope': 'request', 'conversation_saved': False,
            'scope': {'company': '项目A', 'position': '岗位A'}, 'turn_items_version': 1,
            'sources': [{'library': 'jobs', 'company': '项目A',
                         'positions': ['岗位A'], 'visibility': 'public'}],
            'items': [
                {'message_index': 0, 'question': '你们还在招人吗',
                 'status': 'needs_verification', 'styles': []},
                {'message_index': 0, 'question': '工资多少', 'status': 'answer',
                 'styles': [{'style': '自然亲切', 'replies': ['工资面议'],
                             'evidence_ids': [1]}]},
            ],
        }
        with patch.object(self.client, 'capabilities',
                          return_value={'external_api': True, 'hr_turn_items': 1}), \
                patch.object(self.client, 'request', return_value=result):
            output = self.client.generate({'snapshot': snapshot})
        self.assertEqual(output['segments'], ['你好', '是的，这个岗位目前还在招', '工资面议'])
        self.assertNotIn('handoffs', output)

    def test_turn_protocol_keeps_facts_and_two_notes_on_one_message(self):
        snapshot = dict(self.request['snapshot'], job_id='项目A', knowledge_position='岗位A')
        snapshot['messages'] = [
            {'id': 'history', 'role': 'candidate', 'text': '五险一金怎么交'},
            {'id': 'answered', 'role': 'recruiter', 'text': '之前的话题已记下'},
            {'id': 'turn', 'role': 'candidate', 'text': '几点上班？交五险一金吗？公积金基数呢？'},
        ]
        def item(question, status, replies=(), refs=()):
            return {'message_index': 0, 'question': question, 'status': status, 'styles': [
                {'style': '自然亲切', 'replies': list(replies), 'evidence_ids': list(refs)},
            ]}

        result = {
            'ok': True, 'mode': 'hr', 'context_scope': 'request', 'conversation_saved': False,
            'scope': {'company': '项目A', 'position': '岗位A'}, 'turn_items_version': 1,
            'needs_verification': True,
            'sources': [
                {'library': 'jobs', 'company': '项目A', 'positions': ['岗位A'], 'visibility': 'public'},
                {'library': 'hr-scripts', 'company': '99 HR话术', 'visibility': 'public'},
            ],
            'items': [
                item('几点上班', 'answer', ['早上八点上班'], [1, 2]),
                item('交五险一金吗', 'needs_verification'),
                item('公积金基数呢', 'needs_verification'),
            ],
        }
        with patch.object(self.client, 'capabilities',
                          return_value={'external_api': True, 'hr_turn_items': 1}), \
                patch.object(self.client, 'request', return_value=result) as call:
            output = self.client.generate({'snapshot': snapshot})
            sent = call.call_args.args[1]
            self.assertEqual(sent['turn_messages'],
                             ['几点上班', '交五险一金吗', '公积金基数呢'])
            self.assertIn('五险一金怎么交', sent['background_context'])
        self.assertEqual(output['segments'][0], '早上八点上班')
        self.assertEqual(len(output['segments']), 2)
        self.assertEqual([(n['message_id'], n['question']) for n in output['handoffs']],
                         [('turn', '交五险一金吗'), ('turn', '公积金基数呢')])
        result['items'][0]['styles'][0]['evidence_ids'] = [2]
        with patch.object(self.client, 'capabilities',
                          return_value={'external_api': True, 'hr_turn_items': 1}), \
                patch.object(self.client, 'request', return_value=result):
            with self.assertRaisesRegex(ValueError, 'cloud_turn_answer_missing_job_evidence'):
                self.client.generate({'snapshot': snapshot})

    def test_identity_is_local_and_meal_count_remains_separate_from_price(self):
        snapshot = dict(self.request['snapshot'], knowledge_position='岗位A')
        snapshot['messages'][-1] = {
            'id': 'meal', 'role': 'candidate', 'text': '你是人机？厂里提供免费工作餐吗？一天吃几顿？'}
        source = {'library': 'jobs', 'company': '项目A', 'positions': ['岗位A'],
                  'visibility': 'public', 'text': '福利食堂5元/餐，两荤一素'}
        free = {'message_index': 0, 'question': '厂里提供免费工作餐吗', 'status': 'answer',
                'styles': [{'style': '自然亲切', 'replies': ['不是免费的，5元一餐，自己刷就行'],
                            'evidence_ids': [1]}]}
        result = {
            'ok': True, 'mode': 'hr', 'context_scope': 'request', 'conversation_saved': False,
            'scope': {'company': '项目A', 'position': '岗位A'}, 'turn_items_version': 1,
            'sources': [source], 'items': [
                free, dict(free, status='needs_verification', styles=[]),
                {'message_index': 1, 'question': '一天吃几顿', 'status': 'needs_verification'},
            ],
        }
        with patch.object(self.client, 'capabilities',
                          return_value={'external_api': True, 'hr_turn_items': 1}), \
                patch.object(self.client, 'request', return_value=result) as call:
            output = self.client.generate({'snapshot': snapshot})
        self.assertEqual(call.call_args.args[1]['turn_messages'], ['厂里提供免费工作餐吗', '一天吃几顿'])
        self.assertEqual(output['segments'][0], '我是这边的招聘助理，可以帮您核对岗位信息')
        self.assertEqual([note['question'] for note in output['handoffs']], ['一天吃几顿'])

    def test_identity_output_guard_preserves_other_job_answers(self):
        from cloud import RECRUITING_ASSISTANT, safe_reply_segments

        self.assertEqual(safe_reply_segments(['是招聘助手，不是真人', '工作内容是操作机器人']),
                         [RECRUITING_ASSISTANT, '工作内容是操作机器人'])

    def test_compound_topic_message_is_split_into_separate_questions(self):
        self.assertEqual(
            decompose_question('工作时间和内容'),
            ['工作时间怎么样', '工作内容怎么样'])
        self.assertEqual(
            decompose_question('工作时间和内容是什么'),
            ['工作时间是什么', '工作内容是什么'])
        snapshot = dict(self.request['snapshot'], job_id='项目A', knowledge_position='岗位A')
        snapshot['messages'] = [
            {'id': 'turn', 'role': 'candidate', 'text': '工作时间和内容'},
        ]
        source = {'library': 'jobs', 'company': '项目A',
                  'positions': ['岗位A'], 'visibility': 'public'}
        result = {
            'ok': True, 'mode': 'hr', 'context_scope': 'request', 'conversation_saved': False,
            'scope': {'company': '项目A', 'position': '岗位A'},
            'turn_items_version': 1, 'sources': [source],
            'items': [
                {'message_index': 0, 'question': '工作时间怎么样', 'status': 'answer',
                 'styles': [{'style': '自然亲切', 'replies': ['早八晚五'],
                             'evidence_ids': [1]}]},
                {'message_index': 1, 'question': '工作内容怎么样', 'status': 'answer',
                 'styles': [{'style': '自然亲切', 'replies': ['电子组装'],
                             'evidence_ids': [1]}]},
            ],
        }
        with patch.object(self.client, 'capabilities',
                          return_value={'external_api': True, 'hr_turn_items': 1}), \
                patch.object(self.client, 'request', return_value=result) as call:
            output = self.client.generate({'snapshot': snapshot})
            sent = call.call_args.args[1]
        self.assertEqual(sent['turn_messages'],
                         ['工作时间怎么样', '工作内容怎么样'])
        self.assertEqual(output['segments'], ['你好', '早八晚五', '电子组装'])
        self.assertEqual(len(output['items']), 2)

    def test_question_groups_over_four_segments_keep_their_boundaries(self):
        from cloud import finalize_reply
        result = {
            'action': 'reply',
            'items': [
                {'segments': ['工作时间是十二小时', '班次有长白班', '两班倒半个月一换']},
                {'segments': ['工作内容是电子组装', '还有检验和包装', '车间恒温']},
            ],
            'segments': ['工作时间是十二小时', '班次有长白班', '两班倒半个月一换',
                         '工作内容是电子组装', '还有检验和包装', '车间恒温'],
            'text': '工作时间是十二小时 班次有长白班 两班倒半个月一换 '
                    '工作内容是电子组装 还有检验和包装 车间恒温',
        }
        output = finalize_reply({'messages': [
            {'role': 'candidate', 'text': '工作时间和内容'}]}, result)
        self.assertEqual(len(output['items']), 2)
        self.assertEqual([len(group['segments']) for group in output['items']], [4, 3])
        self.assertEqual(output['segments'], ['你好', *result['segments']])

    def test_common_courtesies_are_answered_without_cloud(self):
        cases = (
            ('谢谢', '不客气，这是应该的'),
            ('收到，谢谢', '不客气，这是应该的'),
            ('辛苦了', '不辛苦，有问题随时问我'),
            ('在吗', '你好，您想了解这个岗位的哪方面？'),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                snapshot = dict(self.request['snapshot'], messages=[
                    {'id': 'c1', 'role': 'candidate', 'text': text},
                ])
                with patch.object(self.client, 'capabilities') as capabilities:
                    output = self.client.generate({'snapshot': snapshot})
                capabilities.assert_not_called()
                self.assertEqual(output['segments'], [expected])

    def test_five_one_segment_items_are_preserved(self):
        from cloud import finalize_reply

        texts = ['工作地点在桐乡', '排班做六休一', '早上八点开始', '工资每月十二号发', '住宿在厂区附近']
        result = {'action': 'reply', 'items': [{'segments': [text], 'text': text} for text in texts]}
        output = finalize_reply(self.request['snapshot'], result)
        self.assertEqual(output['action'], 'reply')
        self.assertEqual(output['segments'], texts)
        self.assertEqual([item['segments'] for item in output['items']], [[text] for text in texts])

    def test_legacy_cloud_is_not_called_as_if_stateless(self):
        with patch.object(self.client, 'capabilities', return_value={}), patch.object(self.client, 'request') as request:
            with self.assertRaisesRegex(ValueError, 'upgrade_required'):
                self.client.generate(self.request)
            request.assert_not_called()

    def test_missing_isolation_receipt_is_rejected(self):
        result = self.result()
        result.pop('context_scope')
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), patch.object(self.client, 'request', return_value=result):
            with self.assertRaisesRegex(ValueError, 'isolation'):
                self.client.generate(self.request)

    def test_current_conversation_only_and_one_style(self):
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), patch.object(self.client, 'request', return_value=self.result()) as post:
            output = self.client.generate(self.request)
            self.assertEqual(output['action'], 'reply')
            payload = post.call_args.args[1]
            self.assertIs(payload['stateless'], True)
            self.assertEqual(payload['question'], '工资呢')
            self.assertIn('岗位1', payload['conversation'])
            self.assertNotIn('conversation_id', payload)

    def test_forced_follow_up_allows_our_last_message(self):
        messages = self.request['snapshot']['messages'] + [
            {'id': '3', 'role': 'recruiter', 'text': '方便的话留个联系方式'}]
        request = {'force_reply': True,
                   'snapshot': dict(self.request['snapshot'], messages=messages)}
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=self.result()) as post:
            output = self.client.generate(request)
            self.assertEqual(output['action'], 'reply')
            payload = post.call_args.args[1]
            self.assertEqual(payload['question'], '工资呢')
            self.assertIn('主动补发', payload['conversation'])
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=self.result()):
            with self.assertRaisesRegex(ValueError, 'latest_message_is_not_candidate'):
                self.client.generate(
                    {'snapshot': dict(self.request['snapshot'], messages=messages)})

    def test_two_quick_messages_are_answered_separately(self):
        messages = [
            {'id': '1', 'role': 'recruiter', 'text': '你好'},
            {'id': '2', 'role': 'candidate', 'text': '工资多少'},
            {'id': '3', 'role': 'candidate', 'text': '包住吗'},
        ]
        request = {'snapshot': dict(self.request['snapshot'], messages=messages)}
        with patch.object(self.client, 'capabilities',
                          return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request',
                             return_value=self.result()) as post:
            output = self.client.generate(request)
        self.assertEqual(len(output['items']), 1)
        self.assertEqual(
            [call.args[1]['question'] for call in post.call_args_list],
            ['工资多少', '包住吗'])
        self.assertEqual(output['segments'],
                         ['这个岗位的工资需要面议'])

    def test_question_batch_deduplicates_before_cloud_generation(self):
        questions = ['请问薪资是多少？', '工资多少', '工资6000吗？', '工资7000吗？']
        messages = [self.request['snapshot']['messages'][0]] + [
            {'id': str(i), 'role': 'candidate', 'text': question}
            for i, question in enumerate(questions, 2)]
        request = {'snapshot': dict(self.request['snapshot'], messages=messages)}
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=self.result()) as post:
            self.client.generate(request)
        self.assertEqual([call.args[1]['question'] for call in post.call_args_list],
                         [questions[0], questions[2], questions[3]])

    def test_identical_questions_alone_generate_one_answer(self):
        messages = self.request['snapshot']['messages'] + [
            {'id': '3', 'role': 'candidate', 'text': '请问，工资呢？'}]
        request = {'snapshot': dict(self.request['snapshot'], messages=messages)}
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=self.result()) as post:
            self.client.generate(request)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[1]['question'], '工资呢')

    def test_similar_questions_keep_shift_and_free_housing_distinct(self):
        questions = ['白班有宿舍吗', '白班包住宿吗', '夜班包住宿吗']
        messages = [self.request['snapshot']['messages'][0]] + [
            {'id': str(i), 'role': 'candidate', 'text': question}
            for i, question in enumerate(questions, 2)]
        request = {'snapshot': dict(self.request['snapshot'], messages=messages)}
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=self.result()) as post:
            self.client.generate(request)
        self.assertEqual([call.args[1]['question'] for call in post.call_args_list], questions)

    def test_configured_style_selects_the_matching_cloud_reply(self):
        result = self.result()
        result['styles'].append(
            {'style': '简洁直接', 'replies': ['工资面议'], 'evidence_ids': [1]})
        self.client.cfg['reply_style'] = '简洁直接'
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=result):
            self.assertEqual(self.client.generate(self.request)['segments'], ['工资面议'])

    def test_similar_replies_preserve_different_numbers_and_negation(self):
        self.assertTrue(similar_reply('白班是7:30到19:30', '白班是 7:30 到 19:30。'))
        self.assertFalse(similar_reply('工资6000元', '工资7000元'))
        self.assertFalse(similar_reply('这个岗位包住宿', '这个岗位不包住宿'))
        self.assertTrue(similar_reply(
            '这个岗位是长白班，7:30到19:30，中间休息半小时到一小时',
            '白班是7:30到19:30，中午能歇半小时到一小时'))
        self.assertFalse(similar_reply('白班是7:30到19:30', '夜班是7:30到19:30'))
        self.assertFalse(similar_reply('长白班是做电子组装', '两班倒是做电子组装'))

    def test_first_greeting_uses_real_name_and_no_fabricated_default(self):
        self.assertEqual(first_greeting({'candidate_name': '李女士', 'messages': []}), '你好，李女生')
        self.assertEqual(first_greeting({'candidate_name': '张', 'candidate_gender': '男', 'messages': []}), '你好，张先生')
        self.assertEqual(first_greeting({'candidate_name': '王某某', 'candidate_gender': '男'}), '你好，王先生')
        self.assertEqual(first_greeting({'candidate_name': '欧阳小雨', 'candidate_gender': 'female'}), '你好，欧阳女生')
        self.assertEqual(first_greeting({'candidate_name': '王某某', 'candidate_gender': ''}), '你好')
        self.assertEqual(first_greeting({'messages': []}), '你好')
        self.assertEqual(first_greeting({'candidate_name': '未命名', 'messages': []}), '你好')
        self.assertEqual(first_greeting({'candidate_name': '无法确认', 'candidate_name_reliable': False}), '你好')
        self.assertEqual(first_greeting({'candidate_name': '李女士', 'messages': [
            {'role': 'recruiter', 'text': '已经问好'}]}), '')

    def test_first_greeting_is_a_separate_message_before_answer(self):
        result = finalize_reply({'candidate_name': '李女士', 'messages': [
            {'role': 'candidate', 'text': '工资多少'}]}, {
                'action': 'reply', 'text': '工资面议', 'segments': ['工资面议']})
        self.assertEqual(result['segments'], ['你好，李女生', '工资面议'])
        generic = finalize_reply({'candidate_name': '', 'messages': [
            {'role': 'candidate', 'text': '工资多少'}]}, {
                'action': 'reply', 'segments': ['您好，工资面议']})
        self.assertEqual(generic['segments'], ['你好', '工资面议'])
        guessed = finalize_reply({'candidate_name_reliable': False, 'messages': [
            {'role': 'candidate', 'text': '工资多少'}]}, {
                'action': 'reply', 'segments': ['你好，张先生，工资面议']})
        self.assertEqual(guessed['segments'], ['你好', '工资面议'])
        full_name = finalize_reply({'candidate_name': '王某某', 'messages': []}, {
            'action': 'reply', 'segments': ['您好，王某某，工资面议']})
        self.assertEqual(full_name['segments'], ['你好', '工资面议'])

    def test_platform_intro_and_recruiting_status_do_not_generate_fallback(self):
        messages = [
            {'id': 'intro', 'role': 'candidate', 'text': '您好，能和您沟通一下吗？我对这个岗位很有兴趣。'},
            {'id': 'status', 'role': 'candidate', 'text': '请问咱们这边还招人吗？'},
        ]
        snapshot = dict(self.request['snapshot'], messages=messages, candidate_name='王某某',
                        job_recruiting_active=True)
        with patch.object(self.client, 'request') as server:
            output = self.client.generate({'snapshot': snapshot})
            server.assert_not_called()
        self.assertEqual(output['segments'], ['你好', '这个岗位目前还在招'])
        self.assertNotIn('handoff', output)
        unverified = self.client.generate({'snapshot': dict(snapshot, job_recruiting_active=False)})
        self.assertEqual(unverified['action'], 'manual')

    def test_platform_intro_alone_invites_the_candidate_to_ask(self):
        messages = [{'id': 'intro', 'role': 'candidate', 'text': '您好，能和您沟通一下吗？我对这个岗位很有兴趣。'}]
        with patch.object(self.client, 'request') as server:
            output = self.client.generate({'snapshot': dict(self.request['snapshot'], messages=messages)})
            server.assert_not_called()
        self.assertEqual(output['segments'], ['你好', '可以的，您想了解这个岗位的哪方面？'])

    def test_current_boss_default_greeting_does_not_trigger_fallback(self):
        messages = [{'id': 'intro', 'role': 'candidate',
                     'text': '你好，我对这个职位很有兴趣，如方便能否聊聊？'}]
        with patch.object(self.client, 'request') as server:
            output = self.client.generate({'snapshot': dict(self.request['snapshot'], messages=messages)})
            server.assert_not_called()
        self.assertEqual(output['segments'], ['你好', '可以的，您想了解这个岗位的哪方面？'])
        self.assertNotIn('handoff', output)

    def test_boss_default_greeting_with_recruiting_question_stays_local(self):
        messages = [
            {'id': 'intro', 'role': 'candidate', 'text': '你好，我对这个职位很有兴趣，如方便能否聊聊？'},
            {'id': 'status', 'role': 'candidate', 'text': '请问还招人吗？'},
        ]
        snapshot = dict(self.request['snapshot'], messages=messages, job_recruiting_active=True)
        with patch.object(self.client, 'request') as server:
            output = self.client.generate({'snapshot': snapshot})
            server.assert_not_called()
        self.assertEqual(output['segments'], ['你好', '这个岗位目前还在招'])
        self.assertNotIn('handoff', output)

    def test_forced_reply_after_boss_greeting_does_not_use_fallback(self):
        messages = [
            {'id': 'intro', 'role': 'candidate', 'text': '你好，我对这个职位很有兴趣，如方便能否聊聊？'},
            {'id': 'own', 'role': 'recruiter', 'text': '你好'},
        ]
        with patch.object(self.client, 'request') as server:
            output = self.client.generate({
                'snapshot': dict(self.request['snapshot'], messages=messages),
                'force_reply': True,
            })
            server.assert_not_called()
        self.assertEqual(output['segments'], ['可以的，您想了解这个岗位的哪方面？'])
        self.assertNotIn('handoff', output)

    def test_verified_recruiting_status_does_not_bypass_knowledge_for_other_questions(self):
        messages = self.request['snapshot']['messages'] + [
            {'id': 'status', 'role': 'candidate', 'text': '还招人吗？'},
        ]
        request = {'snapshot': dict(self.request['snapshot'], messages=messages, job_recruiting_active=True)}
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=self.result()) as server:
            output = self.client.generate(request)
            server.assert_called_once()
            self.assertEqual(server.call_args.args[1]['question'], '工资呢')
        self.assertEqual(output['segments'], ['这个岗位的工资需要面议', '是的，这个岗位目前还在招'])

    def test_received_wechat_avoids_requesting_contacts_in_fallback(self):
        result = self.result()
        result['needs_verification'] = True
        request = {'snapshot': dict(self.request['snapshot'], messages=[
            {'id': '1', 'role': 'candidate', 'text': '我的微信号：13812345678'},
            {'id': '2', 'role': 'candidate', 'text': '工资多少'}])}
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=result):
            output = self.client.generate(request)
        self.assertNotIn('留个联系方式', output['text'])
        self.assertIn('经理确认', output['text'])

    def test_repeated_forced_follow_up_is_skipped(self):
        result = finalize_reply({'messages': [
            {'role': 'candidate', 'text': '几点上班'},
            {'role': 'recruiter', 'text': '白班是7:30到19:30'}]}, {
                'action': 'reply', 'segments': ['白班是 7:30 到19:30。']})
        self.assertEqual(result['action'], 'skip')

    def test_contact_card_without_new_question_acknowledges_receipt(self):
        with patch.object(self.client, 'request') as server:
            output = self.client.generate({'snapshot': {'messages': [
                {'id': '1', 'role': 'recruiter', 'text': '白班是7:30到19:30'},
                {'id': '2', 'role': 'candidate',
                 'text': '13812345678\n候选人的微信号：13812345678\n复制微信号'}]}})
        self.assertEqual(output['action'], 'reply')
        self.assertEqual(output['segments'], ['收到，那我们在v上继续联系'])
        server.assert_not_called()

    def test_platform_phone_exchange_card_is_acknowledged(self):
        card = ('15867886420\n史佳玲的手机号： 15867886420\n复制手机号')
        with patch.object(self.client, 'request') as server:
            output = self.client.generate({'snapshot': {'messages': [
                {'id': '1', 'role': 'candidate', 'text': '可以回我一下吗'},
                {'id': '2', 'role': 'recruiter', 'text': card,
                 'platform': True, 'contact_kind': 'phone'}]}})
        self.assertEqual(output['action'], 'reply')
        self.assertEqual(output['segments'], ['收到，那我们在v上继续联系'])
        server.assert_not_called()

    def test_greeting_is_merged_into_the_following_question(self):
        messages = [
            {'id': '1', 'role': 'recruiter', 'text': '你好'},
            {'id': '2', 'role': 'candidate', 'text': '在吗'},
            {'id': '3', 'role': 'candidate', 'text': '工资多少'},
        ]
        request = {'snapshot': dict(self.request['snapshot'], messages=messages)}
        with patch.object(self.client, 'capabilities',
                          return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request',
                             return_value=self.result()) as post:
            output = self.client.generate(request)
        self.assertNotIn('items', output)
        self.assertEqual(len(post.call_args_list), 1)

    def test_uncertainty_uses_safe_confirmation_reply(self):
        result = self.result()
        result['needs_verification'] = True
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), patch.object(self.client, 'request', return_value=result):
            output = self.client.generate(self.request)
            self.assertEqual(output['action'], 'reply')
            self.assertIn('经理确认', output['text'])
            self.assertIn('联系方式', output['text'])

    def test_confirmation_may_invite_contact_after_prior_invitation(self):
        self.request['snapshot']['messages'].insert(
            1, {'id': '3', 'role': 'recruiter', 'text': '方便加个微信吗'})
        result = self.result()
        result['needs_verification'] = True
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), patch.object(self.client, 'request', return_value=result):
            output = self.client.generate(self.request)
            self.assertEqual(output['action'], 'reply')
            self.assertIn('留个联系方式', output['text'])

    def test_unused_configured_wechat_line_can_be_used_after_contact_is_received(self):
        template = '先让我核对一下，方便的话加个微信'
        self.client.cfg['fallback_replies'] = [template]
        dialogue = [
            {'id': 'wechat', 'role': 'candidate', 'text': '我的微信号：wx123456'},
            {'id': 'q', 'role': 'candidate', 'text': '工资呢'},
        ]
        self.assertEqual(self.client.verification_reply({}, dialogue, '工资呢')['text'], template)

    def test_configured_wechat_fallback_is_used_before_any_contact_request(self):
        template = '这块我先确认一下，方便的话加个微信，确认好我在微信上回您'
        self.client.cfg['fallback_replies'] = [template]
        result = self.result()
        result['needs_verification'] = True
        with patch.object(self.client, 'capabilities',
                          return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=result):
            output = self.client.generate(self.request)
        self.assertEqual(output['text'], template)
        self.assertNotIn('留个联系方式', output['text'])

    def test_selected_cloud_fallbacks_precede_local_and_exclude_unchecked_lines(self):
        from cloud import _fallback_key

        cloud = ['没勾选的话术，加个微信', '云端话术，加个微信']
        local = ['本地话术，加个微信']
        self.client.cfg.update(state_dir='unused', fallback_local_replies=local,
                               fallback_disabled=[_fallback_key(cloud[0])])
        messages = [{'role': 'candidate', 'text': '工资呢', 'id': 'q'}]
        with patch.object(self.client, 'shared_fallback_catalog', return_value=cloud):
            self.assertEqual(self.client.verification_reply({}, messages, '工资呢')['text'], cloud[1])
            messages.insert(0, {'role': 'recruiter', 'text': cloud[1]})
            self.assertEqual(self.client.verification_reply({}, messages, '工资呢')['text'], local[0])
            messages.insert(0, {'role': 'recruiter', 'text': local[0]})
            self.assertEqual(self.client.verification_reply({}, messages, '工资呢')['action'], 'skip')

    def test_cloud_fallback_catalog_uses_cache_after_reconnect_failure(self):
        import tempfile

        with tempfile.TemporaryDirectory() as state:
            self.client.cfg['state_dir'] = state
            with patch.object(self.client, '_request', return_value={'replies': ['云端话术']}):
                self.assertEqual(self.client.shared_fallback_catalog(), ['云端话术'])
            other = Cloud(self.client.cfg)
            with patch.object(other, '_request', side_effect=ValueError('cloud_unavailable')):
                self.assertEqual(other.shared_fallback_catalog(), ['云端话术'])

    def test_unused_wechat_fallback_allowed_after_prior_invitation(self):
        self.client.cfg['fallback_replies'] = [
            '这块我先确认一下，方便的话加个微信，确认好我在微信上回您']
        self.request['snapshot']['messages'].insert(
            1, {'id': '3', 'role': 'recruiter', 'text': '方便加个微信吗'})
        result = self.result()
        result['needs_verification'] = True
        with patch.object(self.client, 'capabilities',
                          return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=result):
            output = self.client.generate(self.request)
        self.assertEqual(output['text'], self.client.cfg['fallback_replies'][0])

    def test_configured_wechat_fallback_remains_eligible_after_platform_chat_message(self):
        self.client.cfg['fallback_replies'] = [
            '这块我先确认一下，方便的话加个微信，确认好我在微信上回您']
        self.request['snapshot']['messages'] = [
            {'id': '1', 'role': 'recruiter', 'text': '你好'},
            {'id': '4', 'role': 'candidate', 'text': '就在平台聊吧'},
        ]
        result = self.result()
        result['needs_verification'] = True
        with patch.object(self.client, 'capabilities',
                          return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=result):
            output = self.client.generate(self.request)
        self.assertEqual(output['text'], self.client.cfg['fallback_replies'][0])

    def test_fallback_selector_can_choose_a_non_first_unused_line(self):
        self.client.cfg['fallback_replies'] = ['话术一', '话术二', '话术三']
        result = self.result()
        result['needs_verification'] = True
        with patch('cloud.FALLBACK_SELECTOR', lambda options: options[-1]), \
                patch.object(self.client, 'capabilities',
                             return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=result):
            output = self.client.generate(self.request)
        self.assertTrue(output['text'].startswith('话术三'))

    def test_fallback_never_repeats_a_line_from_full_conversation_history(self):
        self.client.cfg['fallback_replies'] = ['话术一', '话术二', '话术三']
        dialogue = [{'id': 'old', 'role': 'recruiter', 'text': '话术一'}]
        dialogue.extend({'id': 'f' + str(index), 'role': 'recruiter',
                         'text': '历史回复' + str(index)} for index in range(13))
        dialogue.append({'id': 'question', 'role': 'candidate', 'text': '工资呢'})
        output = self.client.verification_reply(
            {'snapshot': {'messages': dialogue}}, dialogue, '工资呢')
        self.assertTrue(output['text'].startswith('话术二'))

    def test_exhausted_fallbacks_do_not_repeat_a_sentence(self):
        self.client.cfg['fallback_replies'] = ['话术一']
        used = ['话术一', *DEFAULT_FALLBACK_REPLIES, *_fallback_variants()]
        dialogue = [{'id': 'used' + str(index), 'role': 'recruiter', 'text': text}
                    for index, text in enumerate(used)]
        dialogue.append({'id': 'question', 'role': 'candidate', 'text': '工资呢'})
        output = self.client.verification_reply(
            {'snapshot': {'messages': dialogue}}, dialogue, '工资呢')
        self.assertEqual(output['action'], 'skip')
        self.assertEqual(output['reason'], 'fallback_exhausted')
        self.assertTrue(output['handoff']['ignored'])
        self.assertEqual(output['handoff']['source'], 'knowledge_gap')

    def test_configured_fallback_uses_next_unused_line(self):
        result = self.result()
        result['styles'][0]['evidence_ids'] = []
        self.client.cfg['fallback_replies'] = [
            '我向经理确认一下，方便留个微信吗',
            '我先找经理确认。',
            '我和经理核实好再来回复您',
        ]
        self.request['snapshot']['messages'].insert(
            1, {'id': '3', 'role': 'recruiter', 'text': '我先找经理确认，方便的话留个联系方式'})
        self.request['snapshot']['messages'].insert(
            1, {'id': '4', 'role': 'recruiter', 'text': '我向经理确认一下，方便留个微信吗'})
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=result):
            output = self.client.generate(self.request)
        self.assertEqual(output['segments'], ['我和经理核实好再来回复您，方便的话留个联系方式'])
        self.assertEqual(output['handoff']['source'], 'knowledge_gap')

    def test_multiple_unverified_questions_share_one_fallback(self):
        result = self.result()
        result['needs_verification'] = True
        self.request['snapshot']['messages'].extend([
            {'id': '3', 'role': 'candidate', 'text': '上班时间呢'},
            {'id': '4', 'role': 'candidate', 'text': '我的微信号：13812345678'},
        ])
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), \
                patch.object(self.client, 'request', return_value=result):
            output = self.client.generate(self.request)
        self.assertEqual(len(output['segments']), 1)
        self.assertIn('向经理确认', output['text'])
        self.assertNotIn('联系方式', output['text'])
        self.assertEqual([note['message_id'] for note in output['handoffs']],
                         [self.request['snapshot']['messages'][1]['id'], '3'])

    def test_internal_or_other_project_evidence_rejected(self):
        for field, value in [('visibility', 'internal'), ('project', '项目B')]:
            result = self.result()
            result['sources'][0][field] = value
            with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1}), patch.object(self.client, 'request', return_value=result):
                with self.assertRaisesRegex(ValueError, 'scope_mismatch'):
                    self.client.generate(self.request)

    def test_search_filters_nonpublic_records(self):
        with patch.object(self.client, 'login'), patch.object(self.client, 'request', return_value={'results': [
            {'id': 1, 'project': '项目A', 'visibility': 'public'},
            {'id': 2, 'project': '项目B', 'visibility': 'public'},
            {'id': 3, 'project': '项目A', 'visibility': 'internal'}]}):
            self.assertEqual([s['id'] for s in self.client.search('项目A', '工资')], [1])

    def test_total_library_is_not_used_for_candidate_reply(self):
        self.request['snapshot']['job_id'] = '总库'
        with self.assertRaisesRegex(ValueError, 'not_explicitly_allowed'):
            self.client.generate(self.request)

    def test_transient_gateway_error_is_retried(self):
        error = HTTPError('https://new.jiebo.vip/server/api/test', 502,
                          'Bad Gateway', None, None)
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok":true}'
        opener = Mock()
        opener.open.side_effect = [error, response]
        self.client.opener = opener
        with patch('cloud.time.sleep') as sleep:
            self.assertEqual(self.client.request('api/test'), {'ok': True})
        self.assertEqual(opener.open.call_count, 2)
        sleep.assert_called_once()

    def test_v1_requires_exact_company_and_position(self):
        self.request['snapshot']['knowledge_position'] = '岗位1'
        result = self.result()
        result.update(ok=True, mode='hr', scope={'company': '项目A', 'position': '岗位1'})
        result['sources'] = [{'company': '项目A', 'positions': ['岗位1'], 'text': '工资面议'}]
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1, 'external_api': True}), patch.object(self.client, 'request', return_value=result) as post:
            self.assertEqual(self.client.generate(self.request)['action'], 'reply')
            self.assertEqual(post.call_args.args[0], 'api/v1/reply')
            self.assertTrue(post.call_args.kwargs['api'])
            self.assertEqual(post.call_args.args[1]['position'], '岗位1')
        result['scope']['position'] = '另一个岗位'
        with patch.object(self.client, 'capabilities', return_value={'stateless_hr_reply': 1, 'external_api': True}), patch.object(self.client, 'request', return_value=result):
            with self.assertRaisesRegex(ValueError, 'target_mismatch'):
                self.client.generate(self.request)


if __name__ == '__main__':
    unittest.main()
