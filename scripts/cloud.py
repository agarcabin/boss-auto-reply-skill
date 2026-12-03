"""Name-authenticated cloud knowledge client. Cookies stay in process memory."""
from __future__ import annotations

import http.cookiejar
import json
import random
import re
import time
from performance_log import emit, timed_phase
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher
from credentials import load_key
from segmentation import split_reply_text


REPLY_STYLES = ('自然亲切', '简洁直接', '耐心解释')
FALLBACK_REPLY_LIMIT = 120
RETRYABLE_CLOUD_ERRORS = frozenset(('cloud_unavailable', 'cloud_http_429', 'cloud_http_502',
                                    'cloud_http_503', 'cloud_http_504'))
DEFAULT_FALLBACK_REPLIES = (
    '这块我向经理确认一下，确认后第一时间跟您说',
    '您问的这个细节，我先跟经理核实一下，核实好再回复您',
    '我把您的问题记下了，跟经理确认清楚后再给您答复',
)
FALLBACK_SELECTOR = random.choice
CONTACT_REQUEST = re.compile(
    r'联系(?:方式|电话)|微信|手机号|电话号码|留个?号|加个?[vV]|'
    r'留.{0,4}电话|电话联系|交换电话|打个?电话|(?:加我|加个我|加下我)')
CONTACT_RECEIVED_ACK = '收到，那我们在v上继续联系'
RECRUITING_ASSISTANT = '我是这边的招聘助理，可以帮您核对岗位信息'
IDENTITY_QUESTION = re.compile(
    r'(?:请问[，, ]*)?(?:你们?|您)(?:到底|真的)?(?:是(?:不是)?|是不是)'
    r'(?:个|真的)?(?:人机|机器人|真人|人工智能|自动回复|人工|人|AI)(?:吗|么|嘛|啊|呀|吧)?[。！？!?\s]*',
    re.I)
IDENTITY_DISCLOSURE = re.compile(
    r'(?:不(?:是|算)|并非|(?:我|这边|本方)?是)(?:个|真的)?真人'
    r'|(?:^|我|这边|本方)(?:也|并)?(?:是|不是|就是|属于|为)?\s*(?:个|一名)?\s*'
    r'(?:机器人|人机|人工智能|自动回复|AI)(?:\b|[助招生回在为，,。！!?？])'
    r'|(?:^|我|这边)(?:不|并非)(?:是)?(?:活人|人类|人)(?:$|[，,。！!?？])', re.I)
REPLY_GUIDANCE = (
    '身份问题只说明是这边的招聘助理，负责核对岗位信息。'
    '追问工作地点只用岗位资料明确的区、县或县级市，未核实则改问其他筛选项。'
    '工作地点追问不要带公司名称。工作餐是否免费、每天供几顿、每餐价格和支付方式分别判断，'
    '每餐价格不能当作每天供餐次数，同一个已明确回答的问题不要再标待核实。')
RECRUITING_QUESTION = re.compile(
    r'(?:请问|想问一下|我想问一下)?[，,\s]*'
    r'(?:(?:咱们|你们)(?:这边)?|这边|(?:这个|该)(?:岗位|职位))?'
    r'(?:目前|现在|今天)?(?:还)?(?:在)?招(?:人|聘|工)?'
    r'(?:(?:吗|嘛|么|不|呢)[。！!？?]*|[？?])')
FACET_RULES = (
    ('工作时间', re.compile(r'工作时间|上班时间|几点上班|几点下班|班次|排班|作息|工时')),
    ('工作内容', re.compile(r'工作内容|工作职责|岗位职责|做什么|干什么|干啥|(?<!工作)内容')),
    ('工资', re.compile(r'工资|薪资|薪水|待遇|收入|时薪|月薪')),
    ('吃住', re.compile(r'吃住|包吃|管吃|包住|管住|住宿|宿舍|食堂|餐补')),
    ('地址', re.compile(r'地址|厂址|工作地点|上班地点|公司在哪')),
    ('要求', re.compile(r'要求|条件|年龄|学历|经验|需要什么')),
    ('社保', re.compile(r'五险一金|社保|公积金|保险')),
    ('发薪', re.compile(r'工资几号发|几号发(?:工资|薪)|发薪日')),
    ('面试', re.compile(r'面试|入职|报到')),
)
FACET_DEFAULT = {
    '工资': '多少',
    '地址': '在哪里',
    '面试': '怎么安排',
    '发薪': '是什么时候',
    '要求': '是什么',
}
COMPOUND_SURNAMES = ('欧阳', '司马', '上官', '诸葛', '司徒', '司空', '东方', '皇甫', '尉迟',
                     '公孙', '慕容', '令狐', '长孙', '宇文', '夏侯', '端木', '钟离', '独孤')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('cloud_redirect_rejected')


class Cloud:
    def __init__(self, cfg):
        self.cfg = cfg
        self.base = cfg.get('cloud_url', 'https://new.jiebo.vip/rag/').rstrip('/') + '/'
        if self.base not in ('https://new.jiebo.vip/rag/', 'https://new.jiebo.vip/server/'):
            raise ValueError('cloud_url_must_match_authorized_service')
        self.username = cfg.get('cloud_username', '')
        if not self.username:
            raise ValueError('cloud_username_required')
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPCookieProcessor(self.jar))
        self.logged_at = 0
        self.request_attempts = 4

    def request(self, route, payload=None, api=False, attempts=None):
        with timed_phase(self.cfg, 'cloud.request', route=route) as event:
            result = self._request(route, payload, api, attempts)
            elapsed = result.get('elapsed_ms')
            if type(elapsed) in (int, float):
                event['server_ms'] = elapsed
            return result

    def _request(self, route, payload, api, attempts, *, base=None, timeout=45):
        attempts = self.request_attempts if attempts is None else attempts
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if api:
            token = load_key(self.cfg)
            if not token:
                raise ValueError('cloud_api_key_required')
            headers['X-API-Key'] = token
        req = urllib.request.Request((base or self.base) + route, data=data, headers=headers)
        for attempt in range(max(1, int(attempts))):
            started = time.perf_counter()
            try:
                with self.opener.open(req, timeout=timeout) as response:
                    body = response.read(2_000_001)
                    if len(body) > 2_000_000:
                        raise ValueError('cloud_response_too_large')
                    result = json.loads(body)
                    if not isinstance(result, dict):
                        raise ValueError('cloud_response_invalid')
                    emit(self.cfg, 'cloud.attempt', started, route=route, attempt=attempt + 1, result='ok')
                    return result
            except urllib.error.HTTPError as exc:
                emit(self.cfg, 'cloud.attempt', started, route=route, attempt=attempt + 1, status=exc.code)
                if exc.code in (502, 503, 504) and attempt + 1 < attempts:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise ValueError('cloud_http_' + str(exc.code)) from None
            except (urllib.error.URLError, TimeoutError) as exc:
                emit(self.cfg, 'cloud.attempt', started, route=route, attempt=attempt + 1,
                     error_type=type(exc).__name__)
                if attempt + 1 < attempts:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise ValueError('cloud_unavailable') from None

    def login(self):
        if time.monotonic() - self.logged_at < 21600 and self.logged_at:
            return
        data = self.request('api/login', {'username': self.username})
        if not data.get('logged_in') or data.get('username') != self.username:
            raise ValueError('cloud_login_not_verified')
        self.logged_at = time.monotonic()

    def status(self):
        self.login()
        return self.request('api/status')

    def capabilities(self):
        data = self.request('api/v1')
        if 'POST /api/v1/reply' not in data.get('endpoints', {}):
            raise ValueError('cloud_independent_reply_api_missing')
        return {'stateless_hr_reply': 1, 'external_api': True, 'version': data.get('version'),
                'hr_turn_items': data.get('hr_turn_items')}

    def catalog(self):
        return self.request('api/v1/catalog', api=True)

    def greeting_catalog(self):
        data = self._request('api/skill/job-catalog', None, True, 1,
                             base='https://new.jiebo.vip/console/', timeout=9)
        companies = data.get('companies')
        if data.get('source') != '招呼配置' or not isinstance(companies, list):
            raise ValueError('greeting_catalog_invalid')
        return {item['name']: item['positions'] for item in companies
                if isinstance(item, dict) and isinstance(item.get('name'), str)
                and isinstance(item.get('positions'), list)}

    def health(self):
        return self.request('api/v1/health', api=True)

    def identities(self):
        return self.request('api/v1/identities', api=True)

    def search(self, project, question):
        self._scope(project)
        self.login()
        data = self.request('api/search', {'project': project, 'question': question[:2000], 'limit': 8})
        # Existing search endpoint also returns internal records. Never feed them into candidate replies.
        return [s for s in data.get('results', [])
                if s.get('visibility') == 'public' and s.get('project') == project]

    def _scope(self, project):
        if project == '总库' or project not in self.cfg.get('allowed_jobs', []):
            raise ValueError('cloud_project_not_explicitly_allowed')

    def generate(self, request):
        messages = request['snapshot'].get('messages') or []
        if messages and messages[-1].get('platform') and is_contact_receipt(messages[-1]):
            text = CONTACT_RECEIVED_ACK
            return {'action': 'reply', 'text': text, 'segments': [text], 'sources': []}
        if not request.get('_single'):
            active = active_questions(request)
            burst = [message['text'] for message in active]
            if not burst and _burst_indices(request['snapshot']):
                return {'action': 'skip', 'reason': 'questions_already_handled'}
            closing = candidate_closing_reply(request['snapshot'], burst)
            if closing:
                if any(m.get('role') == 'recruiter' and m.get('text') == closing for m in messages[-8:]):
                    return {'action': 'skip', 'reason': 'conversation_already_closed'}
                result = {'action': 'reply', 'text': closing, 'segments': [closing], 'sources': []}
                if (closing.startswith(('不客气', '不辛苦'))
                        and not any(_defer_only(text) for text in burst)
                        and can_invite_contact(request, messages)):
                    if closing.startswith('不客气'):
                        result = dict(result, text='不客气的', segments=['不客气的'])
                    return dict(append_guidance(
                        result, '后面有想了解的，可以加一下微信，随时联系'), wechat_guided=True)
                return result
            if burst and all(_courtesy_only(text) or _greeting_only(text) or _defer_only(text)
                             for text in burst):
                return {'action': 'skip', 'reason': 'smalltalk_already_handled'}
            if burst and any(is_contact_card(text) for text in burst) and all(
                    is_contact_card(text) or _smalltalk(text) for text in burst):
                text = CONTACT_RECEIVED_ACK
                return {'action': 'reply', 'text': text, 'segments': [text], 'sources': []}
        if not request.get('_single') and burst:
            substantive = [text for text in burst if not _smalltalk(text)]
            local_intro = not substantive and any(_platform_intro(text) for text in burst)
            local_status = len(substantive) == 1 and RECRUITING_QUESTION.fullmatch(substantive[0].strip())
            if local_intro or local_status:
                if local_status and request.get('completed_questions'):
                    if request['snapshot'].get('job_recruiting_active') is not True:
                        return {'action': 'manual', 'text': '当天的岗位招聘状态未核实，请人工确认', 'sources': []}
                    local = {'action': 'reply', 'text': '这个岗位目前还在招',
                             'segments': ['这个岗位目前还在招'], 'sources': []}
                else:
                    local = self._generate(request)
                return finalize_reply(request['snapshot'], local) if local['action'] == 'reply' else local
            if substantive and all(IDENTITY_QUESTION.fullmatch(part)
                                   for text in substantive for part in decompose_question(text)):
                return finalize_reply(request['snapshot'], {
                    'action': 'reply', 'text': RECRUITING_ASSISTANT,
                    'segments': [RECRUITING_ASSISTANT], 'sources': []})
            caps = self.capabilities()
            if caps.get('external_api') and caps.get('hr_turn_items') == 1:
                result = self.generate_turn(request)
                if result.get('action') == 'reply':
                    return add_reply_guidance(request, finalize_reply(request['snapshot'], result))
                return result
            if request.get('completed_questions'):
                replacements = {m['id']: m for m in active}
                original = request['snapshot']
                current_indices = set(_burst_indices(original))
                filtered = [replacements.get(m['id'], m) for index, m in enumerate(messages)
                            if index not in current_indices or m['id'] in replacements]
                request = dict(request, snapshot=dict(original, messages=filtered))
            request = dict(request, _capabilities=caps)
        result = self._generate(request)
        if request.get('_single') or result.get('action') != 'reply':
            return result
        return add_reply_guidance(request, finalize_reply(request['snapshot'], result))

    def recruiting_reply(self, snapshot, message):
        if snapshot.get('job_recruiting_active') is True:
            text = '这个岗位目前还在招'
            return {'action': 'reply', 'text': text, 'segments': [text], 'sources': [],
                    'answered_questions': [{'question': message.get('text', ''),
                                             'message_id': message.get('id')}]}
        return {'action': 'manual', 'text': '当天的岗位招聘状态未核实，请人工确认', 'sources': []}

    def generate_turn(self, request):
        snapshot = request['snapshot']
        messages = snapshot['messages']
        burst = _burst_indices(snapshot)
        remaining = active_questions(request)
        active = [message for message in remaining if not _smalltalk(message.get('text', ''))]
        unique = {}
        for message in active:
            unique.setdefault(_question_key(message['text']), message)
        active = list(unique.values()) or remaining[-1:]
        project, position = snapshot['job_id'], snapshot.get('knowledge_position')
        self._scope(project)
        if not position:
            raise ValueError('cloud_position_mapping_required')
        # "还招人吗" is answered from today's verified job status. It stays local
        # even when the same burst also contains small talk or other questions.
        recruiting_positions = {
            position: message for position, message in enumerate(active)
            if RECRUITING_QUESTION.fullmatch(message['text'].strip())}
        recruiting_ids = {id(message) for message in recruiting_positions.values()}
        recruiting = [message for message in active if id(message) in recruiting_ids]
        if recruiting and len(recruiting) == len(active):
            return self.recruiting_reply(snapshot, recruiting[-1])
        cloud_questions = []
        local_identity = {}
        for original_position, message in enumerate(active):
            if id(message) in recruiting_ids:
                continue
            for question in decompose_question(message['text']):
                if IDENTITY_QUESTION.fullmatch(question):
                    local_identity.setdefault(original_position, []).append(
                        {'question': question, 'message_id': message['id']})
                else:
                    cloud_questions.append(dict(
                        message, text=question, original_position=original_position))
        history = [m for m in messages[max(0, burst[0] - 20):burst[0]]
                   if m['role'] in ('candidate', 'recruiter')]
        context = '\n'.join(('候选人：' if m['role'] == 'candidate' else '招聘方：') + m['text']
                            for m in history)
        context = ('本次招聘岗位：' + snapshot.get('job_title', '') + '\n' + context)[-6000:]
        context = (context + '\n回复要求：候选人问是/否、能不能、可不可以一类问题时，'
                   '先明确回答是的、不是、可以、不可以、有或没有，再补充解释；'
                   '一条消息包含多个问题时必须拆成多个独立问题回复。' + REPLY_GUIDANCE)[-6000:]
        raw_items, evidence = [], []
        if cloud_questions:
            result = self.request('api/v1/reply', {
                'company': project, 'position': position, 'question': cloud_questions[-1]['text'],
                'turn_messages': [m['text'] for m in cloud_questions], 'background_context': context,
                'identity': self.cfg.get('reply_identity', 'hr-sim'), 'include_sources': True, 'limit': 8,
            }, api=True)
            scope = result.get('scope') or {}
            if (result.get('ok') is not True or result.get('mode') != 'hr'
                    or scope.get('company') != project or scope.get('position') != position):
                raise ValueError('cloud_reply_target_mismatch')
            if result.get('context_scope') != 'request' or result.get('conversation_saved') is not False:
                raise ValueError('cloud_context_isolation_not_confirmed')
            raw_items, evidence = result.get('items'), result.get('sources')
            if (result.get('turn_items_version') != 1 or not isinstance(raw_items, list)
                    or not raw_items or not isinstance(evidence, list)):
                raise ValueError('cloud_turn_items_invalid')
        notes_by_position = {}
        groups_by_position = {
            index: [{'action': 'reply', 'text': RECRUITING_ASSISTANT,
                     'segments': [RECRUITING_ASSISTANT], 'sources': [], 'status': 'conversation',
                     'answered_questions': questions}]
            for index, questions in local_identity.items()}
        dialogue = [m for m in messages if m['role'] in ('candidate', 'recruiter')]
        for item_index, item in enumerate(raw_items):
            index, question = item.get('message_index'), item.get('question')
            status = item.get('status')
            if (type(index) is not int or not 0 <= index < len(cloud_questions)
                    or not isinstance(question, str) or not question.strip()
                    or status not in ('answer', 'conversation', 'clarify', 'needs_verification')):
                raise ValueError('cloud_turn_item_invalid')
            source_question = cloud_questions[index]
            original_position = source_question['original_position']
            if RECRUITING_QUESTION.fullmatch(question.strip()):
                local = self.recruiting_reply(snapshot, source_question)
                if local['action'] != 'reply':
                    return local
                groups_by_position.setdefault(original_position, []).append(local)
                continue
            if status == 'needs_verification':
                note = {'question': question, 'message_id': source_question['id'],
                        'item_index': item_index, 'source': 'knowledge_gap',
                        'reason': '本轮该事项需要人工核实'}
                notes_by_position.setdefault(original_position, []).append(note)
                continue
            style_name = self.cfg.get('reply_style', REPLY_STYLES[0])
            styles = [style for style in item.get('styles') or [] if style.get('style') == style_name]
            if len(styles) != 1:
                raise ValueError('cloud_style_not_unique')
            texts, ids = styles[0].get('replies'), styles[0].get('evidence_ids')
            if (not isinstance(texts, list) or not 1 <= len(texts) <= 3
                    or any(not isinstance(t, str) or not t.strip() or len(t) > 120
                           or re.search(r'\[\d+\]|知识库|检索|内部提醒', t) for t in texts)):
                raise ValueError('cloud_reply_text_invalid')
            if not isinstance(ids, list) or any(type(i) is not int or not 1 <= i <= len(evidence) for i in ids):
                raise ValueError('cloud_evidence_invalid')
            cited = [evidence[i-1] for i in ids]
            job_source = False
            for source in cited:
                if source.get('visibility') != 'public':
                    raise ValueError('cloud_evidence_scope_mismatch')
                if source.get('library') == 'hr-scripts':
                    continue
                if (source.get('library') != 'jobs' or source.get('company') != project
                        or position not in (source.get('positions') or [])):
                    raise ValueError('cloud_evidence_scope_mismatch')
                job_source = True
            if status == 'answer' and not job_source:
                raise ValueError('cloud_turn_answer_missing_job_evidence')
            segments = safe_reply_segments(texts)
            groups_by_position.setdefault(original_position, []).append({
                'action': 'reply', 'segments': segments, 'text': ' '.join(segments),
                'sources': cited, 'status': status,
                'answered_questions': [{'question': question, 'message_id': source_question['id']}]
                if status == 'answer' else []})
        for message in recruiting:
            local = self.recruiting_reply(snapshot, message)
            if local['action'] != 'reply':
                return local
            position = next(position for position, item in recruiting_positions.items()
                            if item is message)
            groups_by_position[position] = [local]
        groups = [group for position in sorted(groups_by_position)
                  for group in groups_by_position[position]]
        answered = {(question['message_id'], _question_key(question['question']))
                    for group in groups for question in group.get('answered_questions', [])}
        notes = [note for position in sorted(notes_by_position)
                 for note in notes_by_position[position]
                 if (note['message_id'], _question_key(note['question'])) not in answered]
        if notes:
            fallback_group = self.verification_reply(request, dialogue, notes[0]['question'])
            if fallback_group['action'] == 'reply':
                groups.append(dict(fallback_group, handoff=notes[0]))
            elif fallback_group['action'] == 'skip':
                notes = [dict(note, reason=fallback_group['handoff']['reason'], ignored=True)
                         for note in notes]
                if not groups:
                    return dict(fallback_group, handoff=notes[0], handoffs=notes)
        if not groups:
            return {'action': 'manual', 'text': '本轮事项需要人工回复',
                    'handoff': notes[0], 'handoffs': notes}
        segments = [segment for group in groups for segment in group['segments']]
        output = {'action': 'reply', 'items': groups, 'segments': segments, 'text': ' '.join(segments),
                  'sources': [source for group in groups for source in group.get('sources', [])]}
        if notes:
            output.update(handoff=notes[0], handoffs=notes)
        return output

    def _generate(self, request):
        snapshot = request['snapshot']
        if not request.get('_single'):
            burst = _burst_indices(snapshot)
            substantive = [
                index for index in burst
                if not _smalltalk(snapshot['messages'][index].get('text', ''))
            ]
            if len(substantive) >= 2:
                distinct = {}
                for index in substantive:
                    text = snapshot['messages'][index]['text']
                    distinct.setdefault(_question_key(text), index)
                duplicates = set(substantive) - set(distinct.values())
                dialogue = [message for message in snapshot['messages']
                            if message.get('role') in ('candidate', 'recruiter')]
                has_contact = fallback_contact_available(dialogue)
                results = []
                for index in list(distinct.values())[-3:]:
                    sub = dict(request, _single=True,
                               _focus_text=snapshot['messages'][index]['text'],
                               _contact_available=has_contact,
                               snapshot=dict(snapshot, messages=[
                                   message for position, message in enumerate(snapshot['messages'][:index + 1])
                                   if position not in duplicates]))
                    try:
                        results.append(self.generate(sub))
                    except Exception as exc:
                        if str(exc) in RETRYABLE_CLOUD_ERRORS:
                            raise
                        results.append({
                            'action': 'manual', 'text': '', 'sources': [],
                        })
                budget = 4
                items = []
                handoffs = [item['handoff'] for item in results if item.get('handoff')]
                used_fallback = False
                for item in results:
                    if item.get('action') != 'reply' or (used_fallback and item.get('handoff')):
                        continue
                    segments = [s for s in
                                (item.get('segments') or [item.get('text', '')])
                                if s]
                    segments = segments[:2][:budget]
                    budget -= len(segments)
                    if segments:
                        items.append(dict(item, segments=segments,
                                          text=' '.join(segments)))
                        used_fallback |= bool(item.get('handoff'))
                if items:
                    total = [s for item in items for s in item['segments']]
                    if not handoffs and any(
                            item.get('action') == 'manual' for item in results):
                        handoffs.append({
                            'reason': '部分候选人消息无法自动回答，需要人工补充',
                            'source': 'knowledge_gap',
                        })
                    output = {
                        'action': 'reply',
                        'text': ' '.join(total),
                        'segments': total,
                        'sources': [s for item in items
                                    for s in (item.get('sources') or [])],
                        'items': items,
                    }
                    if handoffs:
                        output['handoff'] = handoffs[0]
                        output['handoffs'] = handoffs
                    return output
                if results and all(item.get('action') == 'skip' for item in results):
                    return dict(results[0], handoff=handoffs[0], handoffs=handoffs) if handoffs else results[0]
                return {'action': 'manual', 'text': results[0].get('text') or
                        '这批问题需要人工核实后回复', 'sources': []}
        project = snapshot['job_id']
        self._scope(project)
        dialogue = [m for m in snapshot['messages'] if m['role'] in ('candidate', 'recruiter')]
        if not dialogue:
            raise ValueError('no_readable_dialogue')
        forced = bool(request.get('force_reply'))
        if dialogue[-1]['role'] != 'candidate' and not forced:
            raise ValueError('latest_message_is_not_candidate')
        if request.get('_focus_text') and dialogue[-1]['role'] == 'candidate':
            boundary = len(dialogue) - 1
            question = str(request['_focus_text']).strip()
        elif dialogue[-1]['role'] == 'candidate':
            # Latest consecutive candidate messages form one question; the rest is isolated context.
            boundary = len(dialogue) - 1
            while boundary > 0 and dialogue[boundary - 1]['role'] == 'candidate':
                boundary -= 1
            turn = [m['text'] for m in dialogue[boundary:]]
            substantive = [text for text in turn if not _smalltalk(text)]
            question = '\n'.join(substantive or turn)
            if not substantive and any(_platform_intro(text) for text in turn):
                text = '可以的，您想了解这个岗位的哪方面？'
                return {'action': 'reply', 'text': text, 'segments': [text], 'sources': []}
        else:
            # Explicit "reply now" after our own last message: anchor retrieval
            # on the most recent candidate turn and ask for a fresh follow-up.
            boundary = len(dialogue)
            index = len(dialogue) - 1
            while index >= 0 and dialogue[index]['role'] != 'candidate':
                index -= 1
            if index >= 0:
                start = index
                while start > 0 and dialogue[start - 1]['role'] == 'candidate':
                    start -= 1
                turn = [m['text'] for m in dialogue[start:index + 1]]
                question = '\n'.join(turn)
                if (all(_smalltalk(text) for text in turn)
                        and any(_platform_intro(text) for text in turn)):
                    text = '可以的，您想了解这个岗位的哪方面？'
                    return {'action': 'reply', 'text': text, 'segments': [text], 'sources': []}
            else:
                question = '请继续跟进这位候选人'
        if not question.strip():
            question = '请继续跟进这位候选人'
        if len(question) > 2000:
            raise ValueError('candidate_question_too_long')
        if IDENTITY_QUESTION.fullmatch(question):
            return {'action': 'reply', 'text': RECRUITING_ASSISTANT,
                    'segments': [RECRUITING_ASSISTANT], 'sources': []}
        if dialogue[-1]['role'] == 'candidate' and RECRUITING_QUESTION.fullmatch(question.strip()):
            return self.recruiting_reply(snapshot, dialogue[-1])
        caps = request.get('_capabilities') or self.capabilities()
        if caps.get('stateless_hr_reply') != 1:
            raise ValueError('cloud_stateless_reply_upgrade_required')
        context = '\n'.join(('候选人：' if m['role'] == 'candidate' else '招聘方：') + m['text']
                            for m in dialogue[max(0, boundary - 20):boundary])[-5500:]
        context = ('本次招聘岗位：' + snapshot.get('job_title', '') + '\n' + context)[-6000:]
        if forced and dialogue[-1]['role'] != 'candidate':
            context += ('\n本次为招聘方主动补发：上一条是我方消息，'
                        '请基于上下文生成一条新的、自然简短、不重复的跟进消息')
            context = context[-6000:]
        context = (context + '\n回复要求：只补充候选人的新问题，不重复之前已说明的信息，'
                   '不反复确认已收到的微信；是/否、能不能、可不可以一类问题先给出明确结论，再解释。'
                   + REPLY_GUIDANCE)[-6000:]
        if caps.get('external_api'):
            position = snapshot.get('knowledge_position')
            if not position:
                raise ValueError('cloud_position_mapping_required')
            result = self.request('api/v1/reply', {'company': project, 'position': position,
                'question': question, 'conversation': context, 'identity': self.cfg.get('reply_identity', 'hr-sim'),
                'include_sources': True, 'limit': 8}, api=True)
            scope = result.get('scope', {})
            if (not result.get('ok') or result.get('mode') != 'hr' or
                    scope.get('company') != project or scope.get('position') != position):
                raise ValueError('cloud_reply_target_mismatch')
        else:
            # Compatibility only for an explicitly capability-verified isolated legacy service.
            result = self.request('api/hr-reply', {'project': project, 'question': question,
                                  'conversation': context, 'stateless': True, 'limit': 8})
        if result.get('context_scope') != 'request' or result.get('conversation_saved') is not False:
            raise ValueError('cloud_context_isolation_not_confirmed')
        if result.get('needs_verification') is not False:
            return self.verification_reply(request, dialogue, question)
        styles = result.get('styles')
        if not isinstance(styles, list):
            raise ValueError('cloud_styles_missing')
        chosen = [s for s in styles if s.get('style') == self.cfg.get('reply_style', REPLY_STYLES[0])]
        if len(chosen) != 1:
            raise ValueError('cloud_style_not_unique')
        chosen = chosen[0]
        replies = chosen.get('replies', [])
        if not isinstance(replies, list) or not 1 <= len(replies) <= 3 or any(
                not isinstance(x, str) or not x.strip() or len(x) > 120 for x in replies):
            raise ValueError('cloud_reply_text_invalid')
        evidence = result.get('sources', [])
        indices = chosen.get('evidence_ids', [])
        if not isinstance(indices, list) or any(type(i) is not int or not 1 <= i <= len(evidence) for i in indices):
            raise ValueError('cloud_evidence_invalid')
        greeting = re.fullmatch(r'(你好[呀啊]?|您好|在吗|你好在吗|嗨|hello|hi)[！!？?。\s]*', question.strip(), re.I)
        if not greeting and not indices:
            if forced:
                contact_mentioned = contact_already_available(dialogue)
                text = ('您看还有哪方面想了解的，我再详细跟您说' if contact_mentioned
                        else '方便的话留个联系方式，我把岗位说明发您核对一下')
                return {
                    'action': 'reply',
                    'text': text,
                    'segments': [text],
                    'sources': [],
                }
            return self.verification_reply(request, dialogue, question)
        sources = [evidence[i - 1] for i in indices]
        if caps.get('external_api'):
            if any(s.get('company') != project for s in sources):
                raise ValueError('cloud_evidence_scope_mismatch')
        elif any(s.get('visibility') != 'public' or s.get('project') != project for s in sources):
            raise ValueError('cloud_evidence_scope_mismatch')
        segments = safe_reply_segments(replies)
        text = ' '.join(segments)
        if re.search(r'\[\d+\]|知识库|检索|内部提醒', text):
            return {
                'action': 'manual',
                'text': '生成内容包含内部提示或引用标记，需要人工处理',
                'sources': sources,
            }
        return {'action': 'reply', 'text': text, 'segments': segments, 'sources': sources}

    def verification_reply(self, request, dialogue, question):
        if self.cfg.get('needs_verification_reply', True) is False:
            return {'action': 'manual', 'text': '知识库无法确认该问题，自动保底已关闭，需要人工确认',
                    'sources': []}
        templates = configured_fallback_replies(self.cfg.get('fallback_replies'))
        used = {_fallback_key(message['text']) for message in dialogue
                if message['role'] == 'recruiter'}
        history = '\n'.join(used)

        def unused(text):
            key = _fallback_key(text)
            return bool(key) and key not in used and key not in history

        eligible = [text for text in templates if not IDENTITY_DISCLOSURE.search(text)]
        if re.search(r'五险|公积金|社保|社会保险', question):
            eligible = [text for text in eligible
                        if not re.search(r'五险|公积金|社保|社会保险', text)]
        eligible = [text for text in eligible if unused(text)]
        if not eligible:
            eligible = [text for text in DEFAULT_FALLBACK_REPLIES if unused(text)]
        if not eligible:
            eligible = [text for text in _fallback_variants() if unused(text)]
        if not eligible:
            note = {
                'question': question,
                'message_id': next((message.get('id') for message in reversed(dialogue)
                                    if message['role'] == 'candidate'
                                    and message['text'] == question), None),
                'reason': '可用保底话术已全部使用，本题已跳过',
                'source': 'knowledge_gap',
                'ignored': True,
            }
            return {'action': 'skip', 'reason': 'fallback_exhausted',
                    'handoff': note, 'handoffs': [note], 'sources': []}
        text = FALLBACK_SELECTOR(eligible)
        if not CONTACT_REQUEST.search(text):
            has_contact = request.get('_contact_available')
            if has_contact is None:
                has_contact = fallback_contact_available(dialogue)
            if not has_contact:
                text = text.rstrip('。！？.!?') + '，方便的话留个联系方式'
        text = text.rstrip('。').strip()
        return {'action': 'reply', 'text': text, 'segments': [text], 'sources': [],
                'handoff': {'question': question,
                            'message_id': next((m.get('id') for m in reversed(dialogue)
                                                if m['role'] == 'candidate' and m['text'] == question), None),
                            'reason': '知识库无法确认该问题，已安排保底话术，等待人工补充',
                            'source': 'knowledge_gap'}}


def _fallback_key(text):
    return re.sub(r'[\s，,。！!？?；;～~]+', '', str(text or ''))


def safe_reply_segments(replies):
    return list(dict.fromkeys(
        RECRUITING_ASSISTANT if IDENTITY_DISCLOSURE.search(text) else text
        for text in _reply_segments(replies)))


def _fallback_variants():
    leads = ('这块', '这个细节', '这项', '您问的这点')
    actions = ('我先确认一下', '我先核实一下', '我去问一下负责同事', '我先跟现场对一下')
    closes = ('确认好回您', '有结果第一时间告诉您', '问清楚再答复您', '核实好在这里回您')
    return [lead + action + '，' + close
            for lead in leads for action in actions for close in closes]


def configured_fallback_replies(value):
    if not isinstance(value, (list, tuple)):
        return list(DEFAULT_FALLBACK_REPLIES)
    lines = (line.strip() for line in value if isinstance(line, str))
    return list(dict.fromkeys(
        line for line in lines if 0 < len(line) <= FALLBACK_REPLY_LIMIT
        and not re.search(r'[\r\n\0]', line))) or list(DEFAULT_FALLBACK_REPLIES)


def active_questions(request):
    snapshot = request['snapshot']
    messages = snapshot.get('messages') or []
    completed = request.get('completed_questions') or []
    settled_by_message = {}
    settled_fallbacks = set()
    for note in completed:
        key = _question_key(note['question'])
        if note.get('message_id'):
            settled_by_message.setdefault(note['message_id'], set()).add(key)
        if note.get('fallback'):
            settled_fallbacks.add(key)
    active = []
    for index in _burst_indices(snapshot):
        message = messages[index]
        text = message['text']
        settled = settled_fallbacks | settled_by_message.get(message.get('id'), set())
        if _question_key(text) in settled:
            continue
        if settled:
            # Remove only whole questions or adjacent clauses with an exact
            # normalized match. A new question with a changed condition stays.
            fragments = [part.strip() for part in re.split(r'[\n，,。！？?；;]+', text) if part.strip()]
            leftover = []
            start = 0
            while start < len(fragments):
                end = next((end for end in range(min(start + 8, len(fragments)), start, -1)
                            if _question_key('，'.join(fragments[start:end])) in settled), start)
                if end > start:
                    start = end
                else:
                    leftover.append(fragments[start])
                    start += 1
            if not leftover:
                continue
            if len(leftover) != len(fragments):
                text = '；'.join(leftover)
        active.append(dict(message, text=text))
    return active


def _question_key(text):
    original = unicodedata.normalize('NFKC', text).lower().strip()
    text = original
    text = re.sub(r'^(?:(?:你好|您好|请问|想问一下|问一下|麻烦问下)[\s,。!！]*)+', '', text)
    text = re.sub(r'[\s,。!?、;]+', '', text).rstrip('.')
    text = re.sub(r'^(?:请问|想问一下|问一下)', '', text)
    text = re.sub(r'(?:(?:呢|呀|啊|哦|吗|嘛)|请问)+$', '', text)
    text = re.sub(r'薪资待遇|工资待遇|薪资|薪水|薪酬', '工资', text)
    text = re.sub(r'^(?:这个岗位|这个工作|这个职位)(?=的?工资)', '', text).removeprefix('的')
    if re.fullmatch(r'(?:月工资|工资)(?:每月|一个月)?(?:是)?多少(?:钱)?|(?:一个月|每月)工资(?:是)?多少(?:钱)?', text):
        return '月工资多少'
    text = re.sub(r'提供住宿|有宿舍|提供宿舍', '有住宿', text)
    return text.replace('包住宿', '包住') or original


def decompose_question(text):
    """Turn one candidate message into independent question units."""
    text = str(text or '').strip()
    if not text:
        return ['']
    clauses = [part.strip() for part in re.split(r'[？?\n]+', text) if part.strip()]
    if len(clauses) > 1:
        questions = []
        for clause in clauses:
            questions.extend(_facet_questions(clause) or [clause])
        return questions[:3]
    return _facet_questions(text) or [text]


def _facet_questions(text):
    matches = []
    for facet, pattern in FACET_RULES:
        matches.extend((match.start(), match.end(), facet)
                       for match in pattern.finditer(text))
    matches.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    selected = []
    seen = set()
    last_end = -1
    for start, end, facet in matches:
        if start < last_end or facet in seen:
            continue
        selected.append((start, end, facet))
        seen.add(facet)
        last_end = end
    if len(selected) < 2:
        return []
    tail = text[selected[-1][1]:].strip('，,。！!？?；; ')
    questions = [_facet_question(facet, _facet_suffix(facet, tail, text))
                 for _, _, facet in selected[:2]]
    if len(selected) > 2:
        rest = '、'.join(facet for _, _, facet in selected[2:])
        questions.append(_facet_question(rest, _facet_suffix('', tail, text)))
    return questions


def _facet_suffix(facet, tail, text):
    if tail in ('是什么', '什么', '啥'):
        return '是什么'
    if tail in ('怎么样', '咋样', '如何'):
        return tail
    if '多少' in tail or (not tail and facet == '工资'):
        return '多少'
    if not tail and facet == '发薪':
        return '是什么时候'
    if not tail:
        return FACET_DEFAULT.get(facet, '怎么样')
    return tail


def _facet_question(facet, suffix):
    return facet + suffix


def _reply_segments(replies):
    parts = split_reply_text('。'.join(str(reply) for reply in replies))
    if not parts:
        raise ValueError('cloud_reply_text_invalid')
    return parts


def _burst_indices(snapshot):
    messages = snapshot.get('messages') or []
    indices = []
    for index in range(len(messages) - 1, -1, -1):
        role = messages[index].get('role')
        if role == 'system':
            continue
        if role != 'candidate':
            break
        indices.insert(0, index)
    return indices


def _smalltalk(text):
    if _platform_intro(text) or is_contact_card(text):
        return True
    if _courtesy_only(text) or _greeting_only(text) or _defer_only(text):
        return True
    return bool(re.fullmatch(
        r'(在吗|在不在|你好|您好|嗨|hello|hi|好的|好|嗯|哦|谢谢|行|'
        r'可以|收到|在的|稍等|等会|好久不见|好久不聊了|好久没聊了|'
        r'最近怎么样|最近好吗|最近咋样|忙不忙|忙吗|谢谢(?:你|您)?|'
        r'感谢(?:你|您)?|辛苦了|辛苦啦|再见|拜拜|回头聊|先这样|'
        r'明白|明白了|知道|知道了|了解|了解了)[呀啊嘛呢啦哈嘞。！!？?\s]*',
        (text or '').strip(), re.I))


def _courtesy_only(text):
    compact = re.sub(r'[\s，,。！!？?~～]+', '', str(text or ''))
    return bool(re.fullmatch(
        r'(?:好的|好嘞|好|嗯|哦|收到|明白|明白了|知道|知道了|了解|了解了|'
        r'谢谢(?:你|您)?啦?|谢啦|感谢(?:你|您)?啦?|辛苦(?:你|您)?(?:了|啦)|行)+', compact))


def _greeting_only(text):
    compact = re.sub(r'[\s，,。！!？?~～]+', '', str(text or '')).lower()
    return compact in ('在吗', '在不在', '你好', '您好', '嗨', 'hello', 'hi')


def _defer_only(text):
    compact = re.sub(r'[\s，,。！!？?~～]+', '', str(text or ''))
    return compact in ('不用了', '暂不考虑', '不考虑了', '再考虑下', '我考虑一下')


def _platform_intro(text):
    compact = re.sub(r'[\s，,。！!？?；;～~]+', '', str(text or ''))
    if not compact:
        return False
    greeting = r'(?:你|您)好'
    interest = (r'我(?:对)?(?:这个|这份|该|贵)(?:职位|岗位|工作)'
                r'(?:很|非常|挺|比较)?(?:有|感)?兴趣')
    chat = (r'(?:(?:如|如果)?方便(?:的话)?)?(?:能否|能|可以|想)?(?:和您|跟您)?'
            r'(?:聊聊|聊一聊|聊一下|聊下|沟通一下|沟通下|沟通|交流一下|交流)'
            r'(?:吗|呢|呀)?')
    return bool(re.fullmatch(
        r'(?:' + greeting + interest + chat + '|'
        + greeting + chat + interest + r')', compact))


def is_contact_card(text):
    return bool(re.search(r'复制(?:微信号|手机号|电话号码)', text or '') or re.fullmatch(
        r'\s*(?:我的?)?(?:微信号?|wx|vx|手机号|手机|电话)\s*(?:是|为)?'
        r'[:：\s]*[A-Za-z0-9_-]{6,20}\s*', text or '', re.I))


def is_contact_receipt(message):
    if not isinstance(message, dict):
        return False
    if message.get('contact_kind'):
        return True
    text = message.get('text') or ''
    role = message.get('role')
    if role == 'candidate' and is_contact_card(text):
        return True
    if role == 'recruiter' and re.search(
            r'复制手机号|的手机号|复制微信号|的微信号|的简历', text):
        return True
    return bool(re.search(r'这是我的简历|简历如下|简历在这里|简历发您|发给您简历',
                          text))


def similar_reply(left, right):
    left_times = re.findall(r'\d{1,2}[:：]\d{2}', str(left))
    right_times = re.findall(r'\d{1,2}[:：]\d{2}', str(right))
    def normalize(text):
        return re.sub(r'[^\w\u4e00-\u9fff]', '', str(text).lower())
    left, right = normalize(left), normalize(right)
    if not left or not right:
        return False
    if left == right:
        return True
    if re.findall(r'\d+', left) != re.findall(r'\d+', right):
        return False
    if bool(re.search(r'不|无|没有|自费', left)) != bool(re.search(r'不|无|没有|自费', right)):
        return False
    if (('白班' in left and '夜班' in right)
            or ('夜班' in left and '白班' in right)
            or ('长白班' in left and '两班倒' in right)
            or ('两班倒' in left and '长白班' in right)):
        return False
    threshold = .72 if len(left_times) >= 2 and left_times == right_times else .78
    return SequenceMatcher(None, left, right).ratio() >= threshold


def contact_already_available(dialogue):
    from reply_records import extract_contacts

    if any(re.search(r'微信|联系方式|电话|留个号|加个[vV]', message['text'])
           for message in dialogue if message['role'] == 'recruiter'):
        return True
    contacts = extract_contacts([
        message for message in dialogue if message.get('role') == 'candidate'])
    return any((contacts.get(kind) or {}).get('value') for kind in ('wechat', 'phone'))


def fallback_contact_available(dialogue):
    from reply_records import extract_contacts

    contacts = extract_contacts(dialogue)
    return any((contacts.get(kind) or {}).get('value')
               and (contacts.get(kind) or {}).get('role') == 'candidate'
               for kind in ('wechat', 'phone'))


def first_greeting(snapshot):
    if any(message.get('role') == 'recruiter'
           for message in snapshot.get('messages') or []):
        return ''
    name = str(snapshot.get('candidate_name') or '').strip()
    if (snapshot.get('candidate_name_reliable') is False
            or name in ('候选人', '未命名', '未知', '牛人', '用户')):
        return '你好'
    gender = snapshot.get('candidate_gender')
    suffix = {'male': '先生', 'female': '女生', '男': '先生', '女': '女生'}.get(gender, '')
    explicit = next((title for title in ('先生', '女士', '女生') if name.endswith(title)), '')
    if explicit:
        name = name.removesuffix(explicit)
        suffix = '先生' if explicit == '先生' else '女生'
    if not suffix or not re.fullmatch(r'[\u4e00-\u9fff]{1,4}', name):
        return '你好'
    surname = next((prefix for prefix in COMPOUND_SURNAMES if name.startswith(prefix)), name[0])
    return '你好，' + surname + suffix


def candidate_closing_reply(snapshot, burst):
    if not burst:
        return ''
    short = re.sub(r'[。！!~～，,\s]+', '', burst[-1])
    if not all(_courtesy_only(text) or _greeting_only(text) or _defer_only(text)
               for text in burst):
        return ''
    recruiter_texts = [m.get('text', '') for m in snapshot.get('messages', [])
                       if m.get('role') == 'recruiter']
    if recruiter_texts and recruiter_texts[-1].startswith(
            ('不客气', '好的，有问题随时问我', '好的，祝您', '不辛苦')):
        if (re.search(r'谢谢|谢啦|感谢|辛苦', short)
                or short in ('好', '好的', '嗯', '哦', '行', '收到', '明白',
                             '明白了', '知道', '知道了', '了解', '了解了')):
            return ''
    if re.search(r'谢谢|谢啦|感谢', short):
        return '不客气，这是应该的'
    if '辛苦' in short:
        return '不辛苦，有问题随时问我'
    if short in ('再见', '拜拜', '回头聊', '先这样'):
        return '好的，祝您顺利，有需要再联系'
    if short in ('在吗', '在不在', '你好', '您好', '嗨', 'hello', 'hi'):
        return '你好，您想了解这个岗位的哪方面？'
    if short in ('不用了', '暂不考虑', '不考虑了', '再考虑下', '我考虑一下'):
        return '好的，您先考虑，有需要再联系'
    if recruiter_texts:
        return '好的，有问题随时问我'
    return ''


def can_invite_contact(request, dialogue):
    rounds = request.get('recent_reply_rounds') or []
    return (request.get('wechat_already_requested') is False
            and bool(rounds) and not rounds[0].get('wechat_guided')
            and not contact_already_available(dialogue)
            and not any(re.search(r'不(?:加微信|用加|想加|方便加)|平台聊|在这(?:里|边)聊',
                                  message.get('text', ''))
                        for message in dialogue if message.get('role') == 'candidate'))


def add_reply_guidance(request, result):
    result = lead_reply_with_direct_answer(result)
    result = guide_after_fallback(request, result)
    if result.get('action') != 'reply' or request.get('wechat_already_requested') is not False:
        return result
    groups = result.get('items') or []
    if groups and all(group.get('status') == 'conversation' for group in groups):
        return result
    snapshot = request['snapshot']
    messages = snapshot.get('messages') or []
    dialogue = [m for m in messages if m.get('role') in ('candidate', 'recruiter')]
    tail = [messages[i]['text'] for i in _burst_indices(snapshot)]
    if not tail or not any(not _smalltalk(text) for text in tail):
        return result
    if CONTACT_REQUEST.search(result['text']):
        return dict(result, wechat_guided=True)
    if (not can_invite_contact(request, dialogue)
            or result.get('handoff')
            or re.search(r'不用|不考虑|不加|不想|就在平台|平台聊|先不|先别', ' '.join(tail))):
        return result
    phrase = contact_guidance(snapshot)
    if len(result['segments'][-1]) + len(phrase) + 1 > 300 or len(result['text']) + len(phrase) + 1 > 1000:
        return result
    return dict(append_guidance(result, phrase, -1), wechat_guided=True)


def contact_guidance(snapshot):
    job_text = ' '.join(str(snapshot.get(key) or '') for key in
                        ('job_title', 'knowledge_position', 'job_id'))
    family = next((name for name, pattern in JOB_FAMILY_RULES
                   if pattern.search(job_text)), '')
    if family in ('factory', 'warehouse'):
        return '要不您加一下我的微信，我把工厂环境和工作内容的照片或视频发给您看看'
    return '要不您加一下我的微信，我把工作详细内容和工作详细要求发给您看看'


def lead_reply_with_direct_answer(result):
    if result.get('action') != 'reply' or not result.get('items'):
        return result
    changed = False
    groups = []
    segments = []
    for group in result['items']:
        texts = list(group.get('segments') or [group.get('text') or ''])
        questions = group.get('answered_questions') or []
        if questions and texts and not group.get('handoff') and group.get('status') != 'conversation':
            lead = direct_answer_lead(questions[0].get('question') or '')
            if lead:
                index = next((position for position, text in enumerate(texts)
                              if not re.fullmatch(r'(?:你好|您好)(?:，[^，]{1,12})?', text)), 0)
                updated = apply_direct_answer(texts[index], lead)
                if updated != texts[index]:
                    texts[index] = updated
                    changed = True
        groups.append(dict(group, segments=texts, text=' '.join(texts)))
        segments.extend(texts)
    if not changed:
        return result
    return dict(result, items=groups, segments=segments, text=' '.join(segments))


def direct_answer_lead(question):
    first = next((part.strip() for part in re.split(r'[。？！?!]+', question) if part.strip()), '')
    if not first:
        return ''
    if re.search(r'(?:可以|能不能|能否|可不可以|行不行).*(?:吗|嘛|么)$', first):
        return '可以的'
    if re.search(r'(?:有没有|有).*(?:吗|嘛|么)$', first):
        return '有的'
    if re.search(r'(?:是不是|是否|吗|嘛|么)$', first):
        return '是的'
    return ''


def apply_direct_answer(text, lead):
    text = str(text or '').strip()
    if not text or text.startswith(lead):
        return text
    if lead == '可以的' and text.startswith('可以'):
        rest = text[len('可以'):].lstrip('，, ')
        return '可以的，' + rest if rest else '可以的'
    if lead == '是的' and text.startswith('是') and not text.startswith('是不是'):
        rest = text[len('是'):].lstrip('，, ')
        return '是的，' + rest if rest else '是的'
    if text.startswith(('不是', '不可以', '不能', '没有', '没', '不', '无需', '不用',
                        '可以', '有的', '能', '会', '需要', '包', '管')):
        return text
    return lead + '，' + text


def append_guidance(result, phrase, index=-1):
    segments = list(result['segments'])
    index %= len(segments)
    phrase = phrase.strip().rstrip('。！？!?；;，, ')
    current = segments[index].rstrip('。！？!?；;，, ')
    segments[index] = (current + '，' + phrase) if current and phrase else (current or phrase)
    output = dict(result, segments=segments, text=' '.join(segments))
    if result.get('items'):
        groups = []
        start = 0
        for group in result['items']:
            end = start + len(group['segments'])
            texts = segments[start:end]
            groups.append(dict(group, segments=texts, text=' '.join(texts)))
            start = end
        output['items'] = groups
    return output


JOB_FAMILY_RULES = (
    ('factory', re.compile(r'普工|操作工|装配|生产|车间|工厂|一线|包装|打磨|铆工|挂件|计件')),
    ('sales', re.compile(r'销售|业务|客户经理|招商|渠道|门店')),
    ('service', re.compile(r'客服|文员|助理|行政|前台|接待')),
    ('warehouse', re.compile(r'仓管|仓库|质检|检验|巡检|品检')),
)
EXPERIENCE_QUESTIONS = {
    'factory': '您有工厂经验吗？',
    'sales': '您有销售经验吗？',
    'service': '您有客服经验吗？',
    'warehouse': '您有仓库或质检经验吗？',
}


def screening_guidance(snapshot, messages, sources=()):
    """Ask job-specific screening questions instead of generic small talk."""
    recent = ' '.join(str(message.get('text') or '') for message in messages[-12:])
    job_text = ' '.join(str(snapshot.get(key) or '') for key in
                        ('job_title', 'knowledge_position', 'job_id'))
    family = next((name for name, pattern in JOB_FAMILY_RULES if pattern.search(job_text)), '')
    questions = []
    locations = [str(snapshot.get(key) or '') for key in ('work_district', 'work_location')]
    for source in sources:
        if source.get('library') != 'jobs' or source.get('company') != snapshot.get('job_id'):
            continue
        locations.extend(re.findall(
            r'(?:工作地点|工作地址|上班地点|厂址)\s*[:：是为在]?\s*([\u4e00-\u9fff]{2,30})',
            source.get('text') or ''))
    districts = set()
    for location in locations:
        location = re.sub(r'^.*?省', '', location)
        if location.count('市') > 1 or ('市' in location and not location.endswith('市')):
            location = location.split('市', 1)[1]
        match = re.match(r'^([\u4e00-\u9fff]{1,6}?(?:区|县|市))', location)
        if match and not match[1].endswith(('园区', '厂区', '小区')):
            districts.add(match[1])
    if len(districts) == 1 and not re.search(r'工作地点|上班地点|地址|在哪|哪儿|通勤|远不远', recent):
        questions.append(f'您能接受在{next(iter(districts))}上班吗？')
    if not re.search(r'离职|在职|待业|目前没上班|刚辞职|已经辞职', recent):
        questions.append('您目前是离职状态吗？')
    if not re.search(r'经验|做过|干过|没做过|没干过', recent):
        questions.append(EXPERIENCE_QUESTIONS.get(family, '您之前做过相关岗位吗？'))
    if (len(questions) < 3 and family in ('factory', 'warehouse')
            and not re.search(r'倒班|夜班|白班|班次|排班', recent)):
        questions.append('您能接受倒班吗？')
    return questions[0] if questions else ''


def guide_after_fallback(request, result):
    if result.get('action') != 'reply':
        return result
    prior = request.get('recent_reply_rounds', [])[:2]
    groups = result.get('items') or [result]
    if (sum(round_.get('includes_fallback', False) for round_ in prior) != 1
            or any(round_.get('topic_guided') for round_ in prior)
            or not any((group.get('handoff') or {}).get('source') == 'knowledge_gap'
                       for group in groups)):
        return result
    dialogue = request['snapshot'].get('messages') or []
    recent = ' '.join(message.get('text', '') for message in dialogue[-12:]
                      if message.get('role') == 'candidate')
    if re.search(r'只想知道|就想知道|别问|不用问|不用介绍|不用了|不考虑|不用说别的|先回答', recent):
        return result
    if any(re.search(r'[？?]', segment) for segment in result['segments']):
        return result
    guidance = screening_guidance(request['snapshot'], dialogue, result.get('sources') or ())
    if not guidance:
        return result
    guidance = guidance.rstrip('。！？!?；;，, ')
    segments = list(result['segments'])
    groups = result.get('items')
    last_group = groups[-1] if groups else None
    group_segments = list(last_group.get('segments') or []) if last_group else []
    if (len(segments) >= 4 or len(group_segments) >= 3
            or len(segments[-1]) + len(guidance) + 1 > 300
            or len(result['text']) + len(guidance) + 1 > 1000):
        return dict(append_guidance(result, guidance, -1), topic_guided=True)
    if last_group:
        groups = [dict(group) for group in groups]
        group_segments.append(guidance)
        groups[-1].update(segments=group_segments, text=' '.join(group_segments))
        segments.append(guidance)
        return dict(result, segments=segments, text=' '.join(segments),
                    items=groups, topic_guided=True)
    if len(segments) >= 3:
        return dict(append_guidance(result, guidance, -1), topic_guided=True)
    segments.append(guidance)
    return dict(result, segments=segments, text=' '.join(segments), topic_guided=True)


def finalize_reply(snapshot, result):
    groups = result.get('items') or [result]
    dialogue = [message for message in snapshot.get('messages') or []
                if message.get('role') in ('candidate', 'recruiter')]
    seen = ([message['text'] for message in dialogue[-8:]
             if message.get('role') == 'recruiter']
            if dialogue and dialogue[-1].get('role') == 'recruiter' else [])
    kept = []
    for group in groups:
        segments = []
        for text in group.get('segments') or [group.get('text') or '']:
            if text and not any(similar_reply(text, previous) for previous in seen):
                segments.append(text)
                seen.append(text)
        if segments:
            kept.append(dict(group, segments=segments, text=' '.join(segments)))
    if not kept:
        notes = result.get('handoffs') or []
        if notes:
            notes = [dict(note, reason='重复话术已省略，本题已跳过', ignored=True) for note in notes]
            return {'action': 'skip', 'reason': 'duplicate_reply',
                    'handoff': notes[0], 'handoffs': notes}
        return {'action': 'skip', 'reason': 'duplicate_reply'}
    greeting = first_greeting(snapshot)
    if greeting:
        body = list(kept[0]['segments'])
        if re.match(r'^(?:你好|您好)', body[0]):
            body[0] = re.sub(r'^(?:你好|您好)[，,！!\s]*', '', body[0])
            full_name = str(snapshot.get('candidate_name') or '').strip()
            if full_name:
                body[0] = re.sub(r'^' + re.escape(full_name) + r'(?:[，,！!\s]+|$)', '', body[0])
            name = greeting.split('，', 1)[1] if '，' in greeting else ''
            if name and body[0].startswith(name):
                body[0] = body[0][len(name):].lstrip('，,！! ')
            else:
                body[0] = re.sub(
                    r'^[\u4e00-\u9fffA-Za-z·]{1,12}(?:先生|女士|女生|师傅)[，,！!\s]*',
                    '', body[0])
            body = [text for text in body if text]
        first = [greeting] + body
        if len(first) > 3:
            first = first[:2] + [' '.join(first[2:])]
        kept[0].update(segments=first, text=' '.join(first))
    segments = [text for group in kept for text in group['segments']]
    grouped = (len(kept) <= 3 and all(len(group['segments']) <= 3 for group in kept))
    if len(segments) > 4 and not grouped:
        compact = list(segments)
        while len(compact) > 4:
            protected = 1 if greeting and compact[0] == greeting else 0
            fitting = [
                (len(compact[i]) + len(compact[i + 1]) + 1, i)
                for i in range(len(compact) - 1)
                if len(compact[i]) + len(compact[i + 1]) + 1 <= 300
                and not (protected and i == 0)
            ]
            if not fitting:
                note = {'question': '', 'source': 'agent_handoff',
                        'reason': '本轮问题较多，回复超过平台单次发送长度'}
                notes = [*(result.get('handoffs') or []), note]
                return {'action': 'manual', 'text': note['reason'], 'handoff': note, 'handoffs': notes}
            _, index = min(fitting)
            compact[index:index + 2] = [compact[index] + ' ' + compact[index + 1]]
        if len(' '.join(compact)) > 1000:
            note = {'question': '', 'source': 'agent_handoff',
                    'reason': '本轮问题较多，回复超过平台单次发送长度'}
            notes = [*(result.get('handoffs') or []), note]
            return {'action': 'manual', 'text': note['reason'], 'handoff': note, 'handoffs': notes}
        combined = {'segments': compact, 'text': ' '.join(compact), 'action': 'reply',
                    'answered_questions': [question for group in kept
                                           for question in group.get('answered_questions') or []]}
        fallback = next((group['handoff'] for group in kept if group.get('handoff')), None)
        if fallback:
            combined['handoff'] = fallback
        kept = [combined]
        segments = compact
    if grouped and (len(' '.join(segments)) > 1000 or any(len(text) > 300 for text in segments)):
        note = {'question': '', 'source': 'agent_handoff',
                'reason': '本轮问题较多，回复超过平台单次发送长度'}
        notes = [*(result.get('handoffs') or []), note]
        return {'action': 'manual', 'text': note['reason'], 'handoff': note, 'handoffs': notes}
    if not snapshot.get('candidate_gender'):
        def strip_salutation(text):
            return re.sub(
                r'^[\u4e00-\u9fffA-Za-z·]{1,4}(?:先生|女士|女生)[，,！!\s]*', '',
                text or '').strip()
        for group in kept:
            group['segments'] = [part for part in
                                 (strip_salutation(text) for text in group['segments'])
                                 if part]
            group['text'] = ' '.join(group['segments'])
        segments = [part for part in
                    (strip_salutation(text) for text in segments) if part]
    output = dict(result, segments=segments, text=' '.join(segments))
    if result.get('items'):
        output['items'] = kept
    return output
