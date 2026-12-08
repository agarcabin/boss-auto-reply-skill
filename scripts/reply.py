"""CLI and unattended listener for boss-auto-reply (Python standard library)."""
from __future__ import annotations

import argparse
import copy
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from concurrent.futures import Future
from pathlib import Path
from performance_log import binding_scope, emit, log_path, request_context, timed_phase
from threading import Thread

from engine import Store, candidate_question
from cloud import (Cloud, DEFAULT_FALLBACK_REPLIES, FALLBACK_REPLY_LIMIT, REPLY_STYLES,
                   RETRYABLE_CLOUD_ERRORS, configured_fallback_replies)
from fallback_catalog import local_lines

ROOT = Path(__file__).resolve().parents[1]
# Windows Store Python virtualizes AppData; native PowerShell cannot see those files.
# A user-owned .codex directory is shared by Python, native helpers and the mapping UI.
STATE = Path(os.environ.get('BOSS_REPLY_STATE_DIR') or Path.home() / '.codex/state/boss-auto-reply')
REPLY_CONFIG_ROOT = Path.home() / 'Desktop/自动招呼/04 回复配置'
LEGACY_CONFIG_ROOT = Path.home() / 'Desktop/自动招呼/03 岗位配置'
REPLY_RECORDS_ROOT = Path.home() / 'Desktop/自动招呼/03 回复记录'
CONVERSATION_READ_ERRORS = ('conversation_snapshot_failed', 'conversation_not_opened',
                            'conversation_not_uniquely_available', 'selected_contact_not_unique')
ACCOUNT_CONFIG_FIELDS = (
    'reply_style', 'fallback_replies', 'fallback_local_replies', 'fallback_disabled',
    'poll_seconds', 'max_rounds',
    'allowed_jobs', 'job_aliases', 'job_enabled',
    'enabled_jobs', 'disabled_jobs', 'daily_mapping_file',
)
ACCOUNT_CONFIG_DEFAULTS = {
    'reply_style': REPLY_STYLES[0],
    'fallback_replies': list(DEFAULT_FALLBACK_REPLIES),
    'fallback_local_replies': None,
    'fallback_disabled': [],
    'poll_seconds': 5,
    'max_rounds': 0,
    'allowed_jobs': [],
    'job_aliases': {},
    'job_enabled': {},
    'enabled_jobs': [],
    'disabled_jobs': [],
    'daily_mapping_file': '',
}


def output(value):
    print(json.dumps(value, ensure_ascii=False, default=str), flush=True)


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def save(path, value):
    path = Path(path)
    if path.resolve() == (STATE / 'config.json').resolve() and isinstance(value, dict):
        value['version'] = 2
        account = str(value.get('account') or '').strip()
        if account:
            value.setdefault('accounts', {})[account] = {
                field: copy.deepcopy(value.get(field, ACCOUNT_CONFIG_DEFAULTS[field]))
                for field in ACCOUNT_CONFIG_FIELDS
            }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + str(os.getpid()) + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, path)


def transient_native_error(exc):
    message = str(exc)
    return message in {'COMError'} or any(marker in message for marker in (
        'NULL COM pointer access',
        'bound_chat_or_boss_not_visible',
        'message_page_not_ready',
        'message_page_not_opened',
        'boss_page_navigation_not_confirmed',
        'native_control_not_unique',
        'inbox_scroll_depth_not_verified',
        'inbox_row_not_readable',
        'inbox_scan_incomplete',
    ))


def clear_own_draft(native, store):
    """Remove an editor echo that exactly matches a reply we already produced."""
    try:
        draft = (native.call('draft_text') or {}).get('text') or ''
    except Exception:
        return False
    if not draft.strip() or not store.is_own_draft(draft):
        return False
    try:
        native.call('clear_draft', text=draft)
        return True
    except Exception:
        return False


def overlay_label(snapshot):
    """Candidate + short cloud job name, without the leading project number."""
    name = (snapshot.get('candidate_name') or '').strip()
    job = (snapshot.get('job_id') or snapshot.get('job_title') or '').strip()
    job = re.sub(r'^\d+\s*', '', job)
    if name and job:
        return f'{name}（{job}）'
    return name


def config():
    value = load(STATE / 'config.json')
    value.setdefault('state_dir', str(STATE))
    changed = False
    config_root = str(value.get('job_config_root') or '')
    if config_root and Path(config_root).name == LEGACY_CONFIG_ROOT.name:
        value['job_config_root'] = str(REPLY_CONFIG_ROOT)
        changed = True
    preferences_path = str(value.get('cloud_mapping_preferences') or '')
    if preferences_path and Path(preferences_path).parent.name == LEGACY_CONFIG_ROOT.name:
        value['cloud_mapping_preferences'] = str(
            REPLY_CONFIG_ROOT / Path(preferences_path).name)
        changed = True
    if not value.get('reply_records_root'):
        value['reply_records_root'] = str(REPLY_RECORDS_ROOT)
        changed = True
    if value.get('version', 1) < 2:
        value['version'] = 2
        value.setdefault('accounts', {})
        account = str(value.get('account') or '').strip()
        if account:
            value['accounts'][account] = {
                field: copy.deepcopy(value.get(field, ACCOUNT_CONFIG_DEFAULTS[field]))
                for field in ACCOUNT_CONFIG_FIELDS
            }
        changed = True
    if changed:
        save(STATE / 'config.json', value)
    return value


def switch_account(cfg, account):
    account = str(account or '').strip()
    if not account:
        raise ValueError('boss_account_name_required')
    cfg.setdefault('accounts', {})
    current = str(cfg.get('account') or '').strip()
    if current and current != account:
        cfg['accounts'][current] = {
            field: copy.deepcopy(cfg.get(field, ACCOUNT_CONFIG_DEFAULTS[field]))
            for field in ACCOUNT_CONFIG_FIELDS
        }
    saved = cfg['accounts'].get(account) or {}
    for field in ACCOUNT_CONFIG_FIELDS:
        cfg[field] = copy.deepcopy(saved.get(field, ACCOUNT_CONFIG_DEFAULTS[field]))
    cfg['version'] = 2
    cfg['account'] = account
    save(STATE / 'config.json', cfg)
    return cfg


def save_reply_preferences(account, style, text, *, shared=None, disabled=None):
    if style not in REPLY_STYLES:
        raise ValueError('请选择一个回复风格。')
    lines = text.splitlines()
    for number, line in enumerate(lines, 1):
        if len(line.strip()) > FALLBACK_REPLY_LIMIT or '\0' in line:
            raise ValueError(f'第 {number} 条话术须在 {FALLBACK_REPLY_LIMIT} 字以内。')
    cfg = config()
    if not account or str(cfg.get('account') or '').strip() != account:
        raise ValueError('BOSS 账号已切换，请重新打开设置。')
    cfg['reply_style'] = style
    if disabled is None:
        cfg['fallback_replies'] = configured_fallback_replies(lines)
    else:
        cfg['fallback_local_replies'] = local_lines(
            {'fallback_local_replies': lines}, shared or [], DEFAULT_FALLBACK_REPLIES)
        cfg['fallback_disabled'] = sorted(set(disabled))
    cfg['automation_revision'] = str(time.time_ns())
    save(STATE / 'config.json', cfg)
    return cfg


def sync_job_selection(cfg):
    """Make the latest mapping-window checkbox state the reply allowlist."""
    from daily import today

    path = Path(
        cfg.get('cloud_mapping_preferences')
        or (Path(cfg.get('job_config_root') or REPLY_CONFIG_ROOT) / '岗位对应关系.json')
    )
    if not path.is_file():
        return False
    data = load(path)
    account = str(cfg.get('account') or '')
    records = (
        (data.get('accounts') or {}).get(account, {}).get('records') or []
    )
    if not records:
        return False
    mapping_path = Path(cfg.get('daily_mapping_file') or '')
    mapping = load(mapping_path) if mapping_path.is_file() else {}
    current_titles = None
    if (mapping.get('confirmed') and mapping.get('account') == account
            and mapping.get('date') == today()):
        current_titles = {
            str(row.get('title') or '').strip()
            for row in mapping.get('mappings') or []
        }
    job_enabled = {}
    enabled_jobs = []
    disabled_jobs = []
    allowed_jobs = set()
    job_aliases = {}
    for record in records:
        title = str(record.get('boss_title') or '').strip()
        if not title:
            continue
        if current_titles is not None and title not in current_titles:
            continue
        enabled = bool(record.get('enabled'))
        job_enabled[title] = enabled
        company = str(record.get('cloud_company') or '').strip()
        position = str(record.get('cloud_position') or '').strip()
        if enabled and company and position:
            enabled_jobs.append(title)
            allowed_jobs.add(company)
            job_aliases[title] = company
        else:
            disabled_jobs.append(title)
    changes = {
        'job_enabled': dict(sorted(job_enabled.items())),
        'enabled_jobs': sorted(enabled_jobs),
        'disabled_jobs': sorted(disabled_jobs),
        'allowed_jobs': sorted(allowed_jobs),
        'job_aliases': dict(sorted(job_aliases.items())),
        'job_selection_source': str(path),
    }
    changed = False
    for key, value in changes.items():
        if cfg.get(key) != value:
            cfg[key] = value
            changed = True
    if mapping_path.is_file():
        mapping_changed = False
        for row in mapping.get('mappings') or []:
            title = str(row.get('title') or '').strip()
            if title in job_enabled and bool(row.get('enabled')) != job_enabled[title]:
                row['enabled'] = job_enabled[title]
                mapping_changed = True
        for key in ('job_enabled', 'enabled_jobs', 'disabled_jobs'):
            value = changes[key]
            if mapping.get(key) != value:
                mapping[key] = value
                mapping_changed = True
        new_root = str(cfg.get('job_config_root') or REPLY_CONFIG_ROOT)
        if mapping.get('config_root') != new_root:
            mapping['config_root'] = new_root
            mapping_changed = True
        if mapping_changed:
            save(mapping_path, mapping)
    return changed


def refresh_live_settings(cfg):
    """Apply a settings save to a running listener without native re-calibration."""
    latest = config()
    if latest.get('account') != cfg.get('account'):
        return False
    cfg['performance_log_scope'] = latest.get('performance_log_scope')
    revision = str(latest.get('automation_revision') or '')
    if not revision or revision == str(cfg.get('automation_revision') or ''):
        return False
    for field in ('allowed_jobs', 'job_aliases', 'job_enabled', 'enabled_jobs',
                  'disabled_jobs', 'daily_mapping_file', 'reply_style', 'fallback_replies',
                  'fallback_local_replies', 'fallback_disabled',
                  'needs_verification_reply', 'poll_seconds', 'max_rounds', 'mode'):
        if field in latest:
            cfg[field] = copy.deepcopy(latest[field])
    cfg['automation_revision'] = revision
    return True


def ps_host():
    host = shutil.which('pwsh')
    bundled = Path.home() / '.cache/codex-runtimes/codex-primary-runtime/dependencies/native/powershell/pwsh.exe'
    return host or (str(bundled) if bundled.is_file() else None)


def defaults():
    return {
        'version': 1, 'mode': 'agent', 'poll_seconds': 5, 'max_rounds': 3,
        'cloud_url': 'https://new.jiebo.vip/rag/', 'cloud_username': '小八',
        'reply_style': REPLY_STYLES[0],
        'fallback_replies': list(DEFAULT_FALLBACK_REPLIES),
        'needs_verification_reply': True,
        'job_config_root': str(REPLY_CONFIG_ROOT),
        'reply_records_root': str(REPLY_RECORDS_ROOT),
        'allowed_jobs': [], 'job_aliases': {}, 'job_enabled': {},
        'enabled_jobs': [], 'disabled_jobs': [], 'binding': None,
        'profile': {
            'verified': False, 'stable_ids_verified': False,
            'draft_verified': False, 'send_verified': False,
            'first_send_verification_required': False,
            'layout_mode': 'text_sequence', 'loaded_list_complete_verified': False,
            'list_class': '', 'item_class': '', 'unread_class': '', 'selected_class': '',
            'contact_name_class': '', 'message_root_class': '', 'message_class': '',
            'message_text_class': '', 'job_class': '', 'name_class': '', 'editor_class': '',
            'send_class': '', 'send_name': '', 'incoming_classes': ['item-friend'],
            'outgoing_classes': ['item-myself'],
            'system_classes': ['system-message', 'message-card-wrap', 'item-system'],
        },
    }


class Native:
    def __init__(self, cfg):
        self.cfg = cfg

    def call(self, action, **kwargs):
        with timed_phase(self.cfg, 'native.call', action=action) as event:
            result = self._call(action, **kwargs)
            event['result'] = result.get('state')
            return result

    def _call(self, action, **kwargs):
        native_python = Path(self.cfg.get('native_python') or ROOT / 'runtime/env/Scripts/python.exe')
        if os.name != 'nt' or not native_python.is_file():
            raise ValueError('windows_native_uia3_runtime_required')
        STATE.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='native-', suffix='.json', dir=STATE)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump({'action': action, 'config': self.cfg, 'trace_request_id': request_context.get(),
                           **kwargs}, f, ensure_ascii=False)
            timeout = 50
            if action == 'send_many':
                timeout = max(timeout, 12 * sum(len(group) for group in kwargs['groups']))
            result = subprocess.run([str(native_python), '-X', 'utf8',
                                     str(ROOT / 'scripts/native_uia.py'), name],
                                    capture_output=True, text=True, encoding='utf-8-sig',
                                    errors='replace', timeout=timeout,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                value = json.loads(result.stdout)
            except ValueError:
                raise RuntimeError('native_bridge_failed') from None
            if value.get('error'):
                raise RuntimeError(value['error'])
            if result.returncode:
                raise RuntimeError('native_bridge_failed')
            return value
        finally:
            Path(name).unlink(missing_ok=True)

    def scan(self, deep=False):
        return self.call('scan', deep=deep)

    def read(self, cid, candidate_name=None, job_title=None, restore_all=False):
        return self.call(
            'read', conversation_id=cid,
            candidate_name=candidate_name, job_title=job_title,
            restore_all=restore_all)['snapshot']

    def send(self, snapshot, text):
        result = self.call('send', expected=snapshot, text=text)
        if result.get('state') == 'sent':
            latest = config()
            if latest.get('account') == self.cfg.get('account'):
                latest['profile']['send_verified'] = True
                latest['profile']['first_send_verification_required'] = False
                save(STATE / 'config.json', latest)
        return result

    def send_segments(self, snapshot, segments):
        result = self.call('send_segments', expected=snapshot, segments=segments)
        if result.get('state') == 'sent':
            latest = config()
            if latest.get('account') == self.cfg.get('account'):
                latest['profile']['send_verified'] = True
                latest['profile']['first_send_verification_required'] = False
                save(STATE / 'config.json', latest)
        return result

    def send_many_quoted(self, snapshot, groups, quote_ids):
        return self.send_many(snapshot, groups, quote_ids=quote_ids)

    def send_many(self, snapshot, groups, quote_ids=None):
        result = self.call('send_many', expected=snapshot, groups=groups, quote_ids=quote_ids)
        if result.get('state') == 'sent':
            latest = config()
            if latest.get('account') == self.cfg.get('account'):
                latest['profile']['send_verified'] = True
                latest['profile']['first_send_verification_required'] = False
                save(STATE / 'config.json', latest)
        return result

    def click_exchange(self, kind):
        return self.call('click_exchange', kind=kind)

    def accept_exchange_request(self):
        return self.call('accept_exchange_request')

    def test_send(self, expected_name, text):
        result = self.call('test_send', expected_name=expected_name, text=text)
        if result.get('state') == 'test_sent':
            latest = config()
            if latest.get('account') == self.cfg.get('account'):
                latest['profile']['send_verified'] = True
                latest['profile']['first_send_verification_required'] = False
                save(STATE / 'config.json', latest)
        return result


def jobs(cfg):
    catalog = Cloud(cfg).catalog()
    return {j['name']: {'id': j['name'], 'title': j['name'], 'chunks': j['chunks'], 'positions': j['positions']}
            for j in catalog['companies']}


def enrich(request, cfg):
    snapshot = request['snapshot']
    question = '\n'.join(m['text'] for m in snapshot['messages'][-6:] if m['role'] == 'candidate')
    evidence = Cloud(cfg).request('api/v1/reply', {'company': snapshot['job_id'],
        'position': snapshot['knowledge_position'], 'question': question,
        'identity': 'pure-query', 'include_sources': True}, api=True).get('results', [])
    return {**request, 'evidence': evidence, 'knowledge_source': cfg['cloud_url'],
            'response_schema': {'request_id': request['request_id'], 'version': request['version'],
                                'action': 'reply|manual', 'text': '一条回复', 'sources': []}}


def doctor(cfg):
    problems = []
    if os.name != 'nt' or not Path(cfg.get('native_python') or ROOT / 'runtime/env/Scripts/python.exe').is_file():
        problems.append('Windows / native UIA3 runtime unavailable')
    if not cfg.get('binding') or cfg['binding'].get('version') != 2:
        problems.append('native UIA3 page is not bound')
    p = cfg['profile']
    if not p.get('verified') or not p.get('stable_ids_verified'):
        problems.append('native UIA profile and stable identities are not calibrated')
    required = ['list_class', 'item_class', 'message_root_class', 'message_class',
                'message_text_class', 'job_class', 'name_class', 'editor_class']
    if p.get('layout_mode') == 'classic':
        required += ['unread_class', 'selected_class', 'contact_name_class']
    for key in required:
        if not p.get(key):
            problems.append('profile missing ' + key)
    if (not cfg.get('cloud_username')
            or cfg.get('cloud_url') not in ('https://new.jiebo.vip/rag/', 'https://new.jiebo.vip/server/')):
        problems.append('authorized cloud URL and username required')
    if not cfg.get('allowed_jobs') or '总库' in cfg.get('allowed_jobs', []):
        problems.append('explicit individual cloud projects required')
    if not cfg.get('job_aliases') or any(j not in cfg.get('allowed_jobs', []) for j in cfg.get('job_aliases', {}).values()):
        problems.append('exact page job aliases are missing or invalid')
    if cfg.get('mode') not in ('agent', 'cloud'):
        problems.append('unsupported provider mode')
    return {'ready_to_listen': not problems,
            'ready_to_send': not problems and bool(
                p.get('draft_verified')
                and (p.get('send_verified') or p.get('first_send_verification_required'))
                and (p.get('send_class') or p.get('send_name'))),
            'cloud_checked': False, 'problems': problems, 'config': str(STATE / 'config.json')}


def cloud_preflight(cfg):
    cloud = Cloud(cfg)
    cloud.health()
    available = jobs(cfg)
    if any(j not in available for j in cfg['allowed_jobs']):
        raise ValueError('configured_project_not_in_cloud')
    if cfg['mode'] == 'cloud' and cloud.capabilities().get('stateless_hr_reply') != 1:
        raise ValueError('cloud_stateless_reply_upgrade_required')
    return cloud


class ProcessLock:
    """OS-held byte lock survives stale files and is released on process exit."""
    def __init__(self, name='listener.lock'):
        self.name = name

    def __enter__(self):
        STATE.mkdir(parents=True, exist_ok=True)
        self.file = (STATE / self.name).open('a+b')
        self.file.seek(0)
        self.file.write(b'0')
        self.file.flush()
        self.file.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise ValueError('listener_already_running')
        return self

    def __exit__(self, *args):
        self.file.close()


def accept_pending_exchange(native, store, snapshot=None):
    if (not store.setting('overlay_exchange_pending')
            and not store.setting('exchange_request_conversation')
            and not (snapshot and snapshot.get('exchange_request'))):
        return True
    result = native.call('accept_exchange_request')
    state = result.get('state')
    pending = state in ('request_without_button', 'request_not_visible', 'unconfirmed',
                        'accepted_more_pending')
    store.setting('overlay_exchange_pending', '1' if pending else '')
    if state in ('accepted', 'accepted_more_pending'):
        store.setting('exchange_request_conversation', '')
        store.setting('overlay_notice', '已优先同意候选人的交换申请')
        store.setting('overlay_notice_until', time.time() + 12)
        if snapshot is not None:
            snapshot['exchange_request'] = False
    elif state == 'none':
        store.setting('exchange_request_conversation', '')
        if snapshot is not None:
            snapshot['exchange_request'] = False
    elif pending:
        store.setting('overlay_stage', '正在优先处理交换申请，等待平台确认')
    return not pending


def generate_in_background(cloud, request):
    future = Future()

    def generate():
        token = request_context.set(request.get('request_id', ''))
        try:
            with timed_phase(getattr(cloud, 'cfg', {}), 'generation') as event:
                if type(request.get('created')) in (int, float):
                    event['queue_wait_ms'] = round(max(0, time.time() - request['created']) * 1000, 2)
                answer = cloud.generate(request)
                event['result'] = answer.get('action')
                event['segments'] = len(answer.get('segments') or [])
            future.set_result(answer)
        except Exception as exc:
            future.set_exception(exc)
        finally:
            request_context.reset(token)

    # The worker only computes an answer. The listener owns the queue and UI.
    Thread(target=generate, name='boss-reply-generation', daemon=True).start()
    return future


class CurrentConversationReader:
    def __init__(self, native):
        self.native = native
        self.fingerprint = None
        self.resync_at = 0.0

    def invalidate(self):
        self.fingerprint = None

    def probe(self):
        try:
            return self.native.call('watch_current')
        except Exception:
            return {}

    def read(self, force=False):
        before = self.probe()
        fingerprint = before.get('fingerprint') if before.get('state') == 'watch' else None
        if (not force and fingerprint and fingerprint == self.fingerprint
                and time.monotonic() < self.resync_at):
            return {'state': 'unchanged', 'conversation_id': before['conversation_id']}
        self.invalidate()
        current = self.native.call('read_current')
        if (fingerprint and current.get('state') == 'snapshot'
                and current['snapshot']['conversation_id'] == before['conversation_id']):
            if fingerprint == self.probe().get('fingerprint'):
                self.fingerprint = fingerprint
                self.resync_at = time.monotonic() + 45
        return current

    def snapshot_for(self, conversation_id, expected):
        """Reuse the bound snapshot when the lightweight tail check is unchanged."""
        before = self.probe()
        if (before.get('state') == 'watch'
                and before.get('conversation_id') == conversation_id
                and self.fingerprint
                and before.get('fingerprint') == self.fingerprint):
            return expected
        fresh = self.native.read(
            conversation_id, candidate_name=expected.get('candidate_name'),
            job_title=expected.get('job_title'))
        self.refresh_fingerprint()
        return fresh

    def refresh_fingerprint(self):
        probe = self.probe()
        if probe.get('state') == 'watch':
            self.fingerprint = probe['fingerprint']
            self.resync_at = time.monotonic() + 45
        else:
            self.invalidate()


def listen(send=False):
    cfg = config()
    if sync_job_selection(cfg):
        save(STATE / 'config.json', cfg)
    check = doctor(cfg)
    if not check['ready_to_listen'] or (send and not check['ready_to_send']):
        raise ValueError('preflight_failed: ' + json.dumps(check, ensure_ascii=False))
    with ProcessLock():
        store = Store(STATE / 'reply.sqlite3')
        store.recover()
        native = Native(cfg)
        def read_previous(cid, previous):
            return native.read(cid, candidate_name=previous.get('candidate_name'),
                               job_title=previous.get('job_title'))
        if clear_own_draft(native, store):
            store.setting('overlay_stage', '已清理上次未发送完的草稿')
        if store.status()['counts'].get('unknown'):
            store.setting('overlay_stage', '正在核对上次未确认的发送结果')
            try:
                result = store.reconcile_unknown(
                    read_previous,
                    cfg['allowed_jobs'])
                store.setting('overlay_notice', '已核对上次发送结果：' + json.dumps(
                    [item.get('state') for item in result], ensure_ascii=False))
                store.setting('overlay_notice_until', time.time() + 20)
            except Exception as exc:
                store.setting('last_error', 'unknown_send_reconcile_failed:' + str(exc))
        cloud = cloud_preflight(cfg)
        store.setting('listener_started_at', int(time.time()))
        store.setting('control', 'running')
        store.setting('pid', os.getpid())
        store.setting('send_enabled', str(bool(send)).lower())
        emit(cfg, 'listener.started', send_enabled=bool(send))
        seeded = False
        skipped = set()
        transient_failures = 0
        draft_retries = 0
        was_paused = False
        current_since_none = True
        restart_from_left = False
        deferred_force_current = False
        generation = None
        generation_retries = {}
        opening_retries = {}
        ready_retries = {}
        last_turn = ''
        forced_request = ''
        account = cfg.get('account', '')
        from reply_records import Recorder, backfill_from_store
        recorder = Recorder(cfg.get('account', ''), cfg.get('reply_records_root'))
        try:
            backfill_from_store(
                STATE / 'reply.sqlite3', cfg.get('account', ''),
                cfg.get('reply_records_root'))
            store.setting('records_backfill_error', '')
        except Exception as exc:
            store.setting('records_backfill_error', str(exc))

        def remember(snapshot, handoffs=(), last_reply_hint=''):
            try:
                request_cid = store.setting('exchange_request_conversation')
                if snapshot.get('exchange_request'):
                    store.setting('exchange_request_conversation', snapshot['conversation_id'])
                elif request_cid == snapshot['conversation_id']:
                    store.setting('exchange_request_conversation', '')
                handoff = store.latest_handoff(snapshot['conversation_id'])
                notes = [dict(note, at=handoff['at']) for note in handoffs] if handoff else []
                recorder.record(snapshot, handoff=None if notes else handoff, handoffs=notes,
                                last_reply_hint=last_reply_hint)
                store.setting('records_error', '')
            except Exception as exc:
                store.setting('records_error', str(exc))

        selected_reader = CurrentConversationReader(native)

        def save_inbox_counts(batch):
            store.setting('overlay_visible_count',
                          batch.get('visible_conversation_count',
                                    batch.get('loaded_conversation_count', 0)))
            store.setting('overlay_unread_count',
                          batch.get('visible_unread_conversation_count',
                                    len(batch.get('unread_ids', []))))

        def record_unread(batch, current_cid=''):
            if not batch.get('complete'):
                raise ValueError('inbox_scan_incomplete')
            targets = [cid for cid in batch['unread_ids'] if cid != current_cid and cid not in skipped]
            store.note_unread_openings(account, targets, batch.get('unread_contacts', {}))
            save_inbox_counts(batch)

        def available_ready():
            rows = store.ready()
            active_keys = {(row['id'], row['version']) for row in rows}
            for key in ready_retries.keys() - active_keys:
                del ready_retries[key]
            now = time.monotonic()
            return [row for row in rows
                    if ready_retries.get((row['id'], row['version']), (0, 0))[1] <= now]

        def wait_next():
            base_delay = max(3.0, min(float(cfg['poll_seconds']), 30.0))
            deadline = time.monotonic() + base_delay * random.uniform(.8, 1.35)
            last_beat = time.monotonic()
            while time.monotonic() < deadline:
                if store.setting('control') != 'running':
                    return
                if store.setting('overlay_reply_current'):
                    return
                if generation and generation[1].done() and not store.setting('overlay_exchange_pending'):
                    return
                if time.monotonic() - last_beat >= 2.5:
                    store.setting('heartbeat', time.time())
                    last_beat = time.monotonic()
                time.sleep(min(.5, max(.05, deadline - time.monotonic())))

        try:
            from reply_overlay import launch as launch_overlay
            launch_overlay(STATE)
            store.setting('overlay_error', '')
        except Exception as exc:
            store.setting('overlay_error', str(exc))
        # Baseline a conversation that was already open when listening started.
        try:
            initial = ({} if store.next_unread_opening(account, in_progress=True)
                       else selected_reader.read(force=True))
            if initial.get('state') == 'snapshot':
                remember(initial['snapshot'])
                store.setting('overlay_current', overlay_label(initial['snapshot']))
                store.ingest(initial['snapshot'], cfg['allowed_jobs'], cfg['max_rounds'])
                current_since_none = False
        except Exception:
            pass
        # Inspect the selected thread and collect sidebar unread rows even while
        # a cloud answer is pending. Only the listener changes the selected thread.
        try:
            while store.setting('control') != 'stopped':
                store.setting('heartbeat', time.time())
                try:
                    if refresh_live_settings(cfg):
                        store.prune_jobs(cfg['allowed_jobs'])
                        store.setting('overlay_notice', '挂机设置已更新，新岗位对应已生效')
                        store.setting('overlay_notice_until', time.time() + 15)
                except Exception as exc:
                    store.setting('last_error', 'settings_reload_failed:' + str(exc))
                if store.setting('control') == 'paused':
                    transient_failures = 0
                    was_paused = True
                    time.sleep(1)
                    continue
                if was_paused:
                    was_paused = False
                    selected_reader.invalidate()
                    if clear_own_draft(native, store):
                        store.setting('overlay_stage', '已清理残留草稿，继续监听')
                opening = None
                try:
                    if store.status()['counts'].get('unknown'):
                        store.setting('overlay_stage', '正在核对上次未确认的发送结果')
                        store.reconcile_unknown(read_previous, cfg['allowed_jobs'])
                    force_current = store.consume_current_reply() or deferred_force_current
                    deferred_force_current = False
                    if force_current:
                        store.cancel_unread_openings(account)
                        skipped.clear()
                        opening_retries.clear()
                        seeded = False
                        current_since_none = True
                        restart_from_left = True
                        forced_request = ''
                    opening = store.next_unread_opening(account, in_progress=True)
                    if send and not accept_pending_exchange(native, store):
                        deferred_force_current = force_current
                        if not force_current:
                            record_unread(native.call('scan', recover_unread=False))
                        wait_next()
                        continue
                    current_cid = ''
                    current_event = False
                    force_in_queue = forced_request and store.is_pending(forced_request)
                    if opening or (restart_from_left and not force_current and not force_in_queue
                                   and generation is None):
                        current = {'state': 'none'}
                        restart_from_left = False
                    else:
                        current = selected_reader.read(force=bool(force_current))
                    if store.setting('overlay_reply_current'):
                        continue
                    if current.get('state') == 'snapshot':
                        snapshot = current['snapshot']
                        remember(snapshot)
                        store.setting('overlay_current', overlay_label(snapshot))
                        current_cid = snapshot['conversation_id']
                        if current_since_none and not force_current:
                            queued = store.queue_unread(
                                snapshot, cfg['allowed_jobs'], cfg['max_rounds'])
                            current_event = queued.get('state') in ('pending', 'ready')
                            current_since_none = False
                        else:
                            ingested = store.ingest(
                                snapshot, cfg['allowed_jobs'], cfg['max_rounds'])
                            current_event = (
                                ingested.get('state') == 'pending'
                                or (ingested.get('state') == 'observed'
                                    and ingested.get('new_candidate')
                                    and ingested.get('last_role') == 'candidate'))
                            if force_current:
                                queued = store.requeue_current(
                                    snapshot, cfg['allowed_jobs'], cfg['max_rounds'],
                                    release_latches=True, force_reply=True)
                                state = queued.get('state')
                                if state in ('pending', 'ready'):
                                    current_event = True
                                    forced_request = queued['request_id']
                                    store.setting(
                                        'overlay_notice',
                                        '旧任务已清空，正在回复当前窗口，随后重新检测左侧')
                                    store.setting('overlay_notice_until', time.time() + 12)
                                elif state == 'manual':
                                    store.setting(
                                        'overlay_stage', '当前窗口有人工草稿，未自动排队')
                                    store.setting(
                                        'overlay_notice',
                                        '未排队：' + str(queued.get('reason') or ''))
                                    store.setting('overlay_notice_until', time.time() + 12)
                            current_since_none = False
                        contact = snapshot.get('contact_received') or {}
                        last_message = snapshot['messages'][-1]
                        if (contact and last_message.get('platform') and not current_event
                                and not force_current
                                and store.setting('control') == 'running'):
                            marker = str(contact.get('message_id') or '')
                            latch = 'contact_ack:' + current_cid
                            if marker and store.setting(latch) != marker:
                                queued = store.requeue_current(
                                    snapshot, cfg['allowed_jobs'], cfg['max_rounds'],
                                    release_latches=True, force_reply=True)
                                if queued.get('state') in ('pending', 'ready'):
                                    store.setting(latch, marker)
                                    current_event = True
                                    forced_request = queued['request_id']
                        if current_event:
                            store.setting(
                                'overlay_stage',
                                '正在按请求回复当前窗口' if force_current else
                                f"当前窗口有新消息，正在回复 {snapshot.get('candidate_name', '候选人')}")
                    elif current.get('state') == 'unchanged':
                        current_cid = current['conversation_id']
                    elif current.get('state') == 'none':
                        current_since_none = True
                    elif current.get('state') == 'unmapped':
                        current_since_none = True
                        store.setting('overlay_stage', '当前会话岗位未映射，已转人工处理')
                    elif current.get('state') == 'closed':
                        current_since_none = True
                        closed_id = current.get('conversation_id')
                        if closed_id:
                            store.skip_closed_conversation(closed_id)
                            skipped.add(closed_id)
                        store.setting('overlay_stage', '沟通职位已关闭，已跳过该会话')
                    pending_rows = store.pending(include_created=True)
                    ready_rows = available_ready() if send else []
                    occupied = generation is not None or bool(pending_rows or ready_rows)
                    priority_current = current_event and current_cid != last_turn
                    if not force_current and not force_in_queue:
                        opening = opening or store.next_unread_opening(account)
                        if occupied or opening or priority_current:
                            batch = native.call('scan', recover_unread=False)
                        else:
                            batch = native.scan(deep=not seeded)
                        if store.setting('overlay_reply_current'):
                            continue
                        record_unread(batch, current_cid)
                        opening = opening or store.next_unread_opening(account)
                        if not opening and not occupied:
                            store.setting('overlay_stage', '等待左侧红点提醒')
                    opened = False
                    # Compare previously opened work with newly detected unread.
                    # A steady stream of new sidebar rows must not bury older work.
                    prefer_pending = opening and cfg['mode'] == 'cloud' and any(
                        row['created'] <= opening['detected']
                        and row['snapshot']['conversation_id'] != last_turn
                        and generation_retries.get((row['request_id'], row['version']), (0, 0))[1] <= time.monotonic()
                        for row in pending_rows)
                    if not (force_current or force_in_queue or priority_current or generation or ready_rows or prefer_pending):
                        if opening and store.setting('control') == 'running':
                            cid = opening['conversation']
                            store.begin_unread_opening(opening)
                            name = opening['candidate']
                            store.setting('overlay_stage', f'正在核对未读会话 {name}'.rstrip())
                            try:
                                fresh = native.read(
                                    cid, candidate_name=name or None, job_title=opening['job_title'] or None,
                                    restore_all=opening['state'] == 'opening')
                            except Exception as exc:
                                if 'conversation_closed' in str(exc):
                                    store.skip_closed_conversation(cid)
                                    skipped.add(cid)
                                    store.finish_unread_opening(opening, 'closed', 'conversation_closed')
                                    store.setting('overlay_stage', '沟通职位已关闭，已跳过该会话')
                                    continue
                                if 'job_not_mapped' in str(exc):
                                    skipped.add(cid)
                                    store.finish_unread_opening(opening, 'manual', 'job_not_mapped')
                                    store.setting('overlay_stage', '该会话岗位未映射，已打开并转人工处理')
                                    store.setting('overlay_notice', '该会话岗位未映射，已打开并转人工处理')
                                    store.setting('overlay_notice_until', time.time() + 30)
                                    continue
                                if (any(marker in str(exc) for marker in CONVERSATION_READ_ERRORS)
                                        or transient_native_error(exc)):
                                    failures = opening_retries.get(opening['id'], 0) + 1
                                    if failures <= 2:
                                        opening_retries[opening['id']] = failures
                                        delay = 0 if failures == 1 else 10
                                        store.finish_unread_opening(opening, 'opening', str(exc),
                                                                    retry_after=delay)
                                        store.setting(
                                            'overlay_stage',
                                            '会话读取失败，正在重试' if delay == 0
                                            else '会话读取失败，10 秒后重试')
                                    else:
                                        opening_retries.pop(opening['id'], None)
                                        skipped.add(cid)
                                        store.finish_unread_opening(opening, 'manual', str(exc))
                                        store.record_handoff(cid, '', '会话无法可靠打开，请人工查看未读消息',
                                                             'agent_handoff')
                                        store.setting('last_error', '')
                                    wait_next()
                                    continue
                                store.finish_unread_opening(
                                    opening, 'opening', str(exc) or type(exc).__name__)
                                raise
                            if store.setting('overlay_reply_current'):
                                continue
                            if send and not accept_pending_exchange(native, store, fresh):
                                wait_next()
                                continue
                            queued = store.queue_unread(fresh, cfg['allowed_jobs'], cfg['max_rounds'])
                            opening_retries.pop(opening['id'], None)
                            store.finish_unread_opening(
                                opening, queued['state'], queued.get('reason', ''),
                                queued.get('request_id', ''))
                            remember(fresh)
                            store.setting('overlay_current', overlay_label(fresh))
                            current_cid = fresh['conversation_id']
                            opened = True
                            current_since_none = False
                            store.setting('overlay_stage',
                                          f"正在读取 {fresh.get('candidate_name', '候选人')} 的消息上下文")
                    if store.setting('control') == 'running':
                        seeded = True
                    if generation and generation[1].done() and store.setting('control') == 'running':
                        request, future = generation
                        generation = None
                        key = (request['request_id'], request['version'])
                        active = store.is_pending(*key)
                        if active and not store.setting('overlay_reply_current'):
                            try:
                                answer = future.result()
                            except ValueError as exc:
                                if str(exc) not in RETRYABLE_CLOUD_ERRORS:
                                    raise
                                failures = generation_retries.get(key, (0, 0))[0] + 1
                                if failures <= 2:
                                    generation_retries[key] = (failures, time.monotonic() + 5 * failures)
                                    store.setting('overlay_stage', '云端暂不可用，稍后重试该会话')
                                    answer = None
                                else:
                                    answer = {'action': 'manual', 'text': '云端回复多次超时或暂不可用，请人工处理'}
                            if answer:
                                generation_retries.pop(key, None)
                                if answer['action'] == 'skip' and not answer.get('handoff'):
                                    store.discard_request(request['request_id'], answer.get('reason') or 'duplicate_reply',
                                                          version=request['version'])
                                else:
                                    try:
                                        token = request_context.set(key[0])
                                        try:
                                            with timed_phase(cfg, 'store.answer'):
                                                store.respond(*key, **answer)
                                        finally:
                                            request_context.reset(token)
                                    except ValueError as exc:
                                        if str(exc) not in ('request_not_pending_or_version_changed',
                                                            'conversation_changed_or_manual'):
                                            raise
                                    else:
                                        if answer['action'] == 'manual' or answer.get('handoff'):
                                            remember(request['snapshot'], answer.get('handoffs') or
                                                     ([answer['handoff']] if answer.get('handoff') else []))

                    if store.setting('control') == 'running':
                        exchange_pending = store.setting('overlay_exchange_pending')
                        ready_rows = available_ready() if send and not exchange_pending else []
                        if forced_request:
                            ready_rows.sort(key=lambda row: row['id'] != forced_request)
                        if (cfg['mode'] == 'cloud' and generation is None and not ready_rows
                                and not exchange_pending and not store.setting('overlay_reply_current')
                                and (not opening or opened or priority_current or prefer_pending
                                     or force_in_queue or force_current)):
                            pending_rows = store.pending(include_created=True)
                            active_keys = {(row['request_id'], row['version']) for row in pending_rows}
                            generation_retries = {key: value for key, value in generation_retries.items()
                                                  if key in active_keys}
                            pending_rows = [row for row in pending_rows
                                            if generation_retries.get(
                                                (row['request_id'], row['version']), (0, 0))[1] <= time.monotonic()]
                            if forced_request:
                                pending_rows.sort(key=lambda row: row['request_id'] != forced_request)
                            elif opened or priority_current:
                                pending_rows.sort(key=lambda row: row['snapshot']['conversation_id'] != current_cid)
                            elif last_turn:
                                pending_rows.sort(key=lambda row: row['snapshot']['conversation_id'] == last_turn)
                            if pending_rows:
                                request = pending_rows[0]
                                last_turn = request['snapshot']['conversation_id']
                                request = dict(request, recent_reply_rounds=store.recent_reply_rounds(last_turn),
                                               wechat_already_requested=bool(store.exchange_counts(last_turn).get('wechat')),
                                               completed_questions=store.completed_questions(last_turn))
                                store.setting('overlay_stage', '正在获取知识库推荐回复')
                                worker_cloud = cloud
                                if isinstance(cloud, Cloud):
                                    worker_cloud = copy.copy(cloud)
                                    worker_cloud.cfg = copy.deepcopy(cfg)
                                    worker_cloud.request_attempts = 1
                                generation = (request, generate_in_background(worker_cloud, request))
                        if ready_rows:
                            store.setting('overlay_stage', '正在输入并发送推荐回复')
                        for r in ready_rows[:1]:
                            if store.setting('control') != 'running':
                                break
                            if store.setting('overlay_reply_current'):
                                break
                            # Re-read immediately before sending. Bridge rechecks once more.
                            expected = json.loads(r['payload'])['snapshot']
                            last_turn = r['conversation']
                            ready_key = (r['id'], r['version'])
                            try:
                                token = request_context.set(r['id'])
                                try:
                                    with timed_phase(cfg, 'pre_dispatch.read'):
                                        fresh = selected_reader.snapshot_for(
                                            r['conversation'], expected)
                                finally:
                                    request_context.reset(token)
                            except Exception as exc:
                                if 'conversation_closed' in str(exc):
                                    store.skip_closed_conversation(r['conversation'])
                                    skipped.add(r['conversation'])
                                    continue
                                if 'job_not_mapped' in str(exc):
                                    store.discard_request(r['id'], 'job_not_mapped', r['version'])
                                    skipped.add(r['conversation'])
                                    continue
                                if any(marker in str(exc) for marker in CONVERSATION_READ_ERRORS):
                                    failures = ready_retries.get(ready_key, (0, 0))[0] + 1
                                    if failures <= 2:
                                        ready_retries[ready_key] = (failures, time.monotonic() + 5 * failures)
                                    else:
                                        ready_retries.pop(ready_key, None)
                                        store.discard_request(r['id'], 'ready_conversation_unreadable', r['version'])
                                        store.record_handoff(r['conversation'], candidate_question(expected),
                                                             '发送前无法可靠读取会话，请人工查看',
                                                             'agent_handoff', r['id'])
                                        remember(expected)
                                    continue
                                raise
                            ready_retries.pop(ready_key, None)
                            if store.setting('overlay_reply_current'):
                                break
                            if fresh['conversation_id'] != r['conversation']:
                                try:
                                    store.adopt_conversation(r['id'], fresh)
                                except ValueError as exc:
                                    if str(exc) == 'request_not_pending_or_ready':
                                        continue
                                    if str(exc) not in ('adopted_conversation_history_mismatch',
                                                        'adopted_conversation_identity_mismatch'):
                                        raise
                                    store.discard_request(r['id'], str(exc), r['version'])
                                    store.record_handoff(r['conversation'], candidate_question(expected),
                                                         '发送前会话身份或历史有变化，请人工核对',
                                                         'agent_handoff', r['id'])
                                    remember(expected)
                                    continue
                            store.ingest(fresh, cfg['allowed_jobs'], cfg['max_rounds'])
                            selected_reader.invalidate()
                            if not accept_pending_exchange(native, store, fresh):
                                break
                            token = request_context.set(r['id'])
                            try:
                                with timed_phase(cfg, 'dispatch') as event:
                                    event['queue_age_ms'] = round((time.time() - r['created']) * 1000, 2)
                                    result = store.dispatch(r['id'], fresh, native, enabled=send)
                                    event['result'] = result['state']
                            finally:
                                request_context.reset(token)
                            if result['state'] == 'unknown':
                                break
                            if result['state'] == 'sent':
                                store.setting('overlay_stage', '发送完成，等待当前窗口或下一条红点')
                                exchange = result.get('exchange') or {}
                                if exchange.get('state') == 'error':
                                    store.setting(
                                        'overlay_notice',
                                        '交换按钮点击失败：' + str(exchange.get('error') or ''))
                                    store.setting('overlay_notice_until', time.time() + 20)
                                reply_at = datetime.now().astimezone().isoformat(timespec='seconds')
                                token = request_context.set(r['id'])
                                try:
                                    with timed_phase(cfg, 'post_dispatch.records'):
                                        sent = [
                                            {'id': message_id, 'role': 'recruiter',
                                             'text': text, 'kind': 'text'}
                                            for message_id, text in zip(
                                                result.get('message_ids') or [],
                                                result.get('texts') or [])
                                            if message_id and text
                                        ]
                                        after = (dict(fresh, messages=[*fresh['messages'], *sent],
                                                      draft='')
                                                 if sent else fresh)
                                        remember(after, last_reply_hint=reply_at)
                                        selected_reader.refresh_fingerprint()
                                except Exception:
                                    pass
                                finally:
                                    request_context.reset(token)
                    try:
                        store.setting('overlay_queue_next',
                                      store.next_queued_name(current_cid))
                    except Exception:
                        pass
                    store.setting('last_error', '')
                    transient_failures = 0
                    draft_retries = 0
                except Exception as exc:
                    if (store.setting('overlay_reply_current')
                            and store.setting('control') == 'running'):
                        continue
                    message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
                    store.setting('last_error', message)
                    if not isinstance(exc, (ValueError, RuntimeError)):
                        try:
                            import traceback
                            with (STATE / 'listener-error.log').open(
                                    'a', encoding='utf-8') as log:
                                log.write(time.strftime('%Y-%m-%d %H:%M:%S') + '\n')
                                log.write(traceback.format_exc() + '\n')
                        except OSError:
                            pass
                    if 'human_draft_present' in message:
                        # The web editor can still hold the just-sent text for
                        # a moment. Clear our own echo, then re-check before
                        # treating it as a human takeover.
                        if clear_own_draft(native, store):
                            store.setting('overlay_stage', '已清理发送残留草稿')
                            draft_retries = 0
                            continue
                        if draft_retries < 4:
                            draft_retries += 1
                            store.setting('overlay_stage', '输入框刚有内容，稍后重试')
                            time.sleep(1.5)
                            continue
                        # A real human draft belongs to this conversation, but
                        # it must not put the whole listener into a stopped
                        # state. Wait read-only until the draft is sent or
                        # cleared, then continue automatically.
                        store.setting('last_error', '')
                        store.setting('overlay_stage', '输入框有人工草稿，等待发送或清空')
                        store.setting('overlay_notice', '检测到输入框草稿，暂不操作该会话')
                        store.setting('overlay_notice_until', time.time() + 10)
                        draft_retries = 4
                        time.sleep(2)
                        continue
                    if transient_native_error(exc) and transient_failures < 8:
                        selected_reader.invalidate()
                        transient_failures += 1
                        store.setting('overlay_stage', '页面刷新，正在自动恢复')
                        if transient_failures == 1:
                            try:
                                native.call('prepare_messages')
                            except Exception:
                                pass
                        time.sleep(2)
                        continue
                    if opening:
                        store.setting('overlay_stage', '未读会话仍待核对，已暂停监听')
                    store.control('pause')
                wait_next()
        finally:
            store.setting('pid', '')
            store.setting('heartbeat', time.time())
            if store.setting('control') == 'running':
                store.setting('control', 'paused')


def pending(store):
    cfg = config()
    return [enrich(r, cfg) for r in store.pending()]


def records_history(candidate='', job='', conversation='', limit=20):
    import reply_records
    return reply_records.history(
        candidate=candidate, job=job, conversation=conversation, limit=limit,
    )


def open_report():
    import reply_report
    cfg = config()
    return reply_report.open_report(STATE, cfg.get('reply_records_root'))


def export_records():
    import reply_records
    cfg = config()
    return reply_records.backfill_from_store(
        STATE / 'reply.sqlite3', cfg.get('account', ''), cfg.get('reply_records_root'))


def wait(store, timeout=45):
    deadline = time.monotonic() + max(0, min(float(timeout), 50))
    while True:
        requests = pending(store)
        state = store.status()
        if requests or state['control'] != 'running' or time.monotonic() >= deadline:
            return {'requests': requests, **state}
        time.sleep(.5)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('init', 'doctor', 'status', 'pending', 'pause', 'resume',
                 'stop', 'jobs', 'probe', 'cloud-check', 'daily-status', 'overlay'):
        sub.add_parser(name)
    sub.add_parser('report')
    tracing = sub.add_parser('trace')
    tracing.add_argument('mode', choices=('on', 'off', 'status'))
    sub.add_parser('reply-current')
    sub.add_parser('export-records')
    sub.add_parser('export-report')
    p = sub.add_parser('history')
    p.add_argument('--candidate', default='')
    p.add_argument('--job', default='')
    p.add_argument('--conversation', default='')
    p.add_argument('--limit', type=int, default=20)
    p = sub.add_parser('bind')
    p.add_argument('--window', required=True, type=int)
    p.add_argument('--chat-title', required=True)
    p = sub.add_parser('run')
    p.add_argument('--send', action='store_true')
    p = sub.add_parser('start')
    p.add_argument('--send', action='store_true')
    p = sub.add_parser('wait')
    p.add_argument('--seconds', type=float, default=45)
    p = sub.add_parser('respond')
    p.add_argument('--file', required=True)
    p = sub.add_parser('prepare')
    p.add_argument('--inventory', required=True)
    for name in ('takeover', 'release'):
        p = sub.add_parser(name)
        p.add_argument('--conversation', required=True)
    p = sub.add_parser('resolve')
    p.add_argument('--request', required=True)
    p.add_argument('--outcome', required=True, choices=['sent', 'not_sent'])
    p.add_argument('--message-id', default='')
    args = parser.parse_args()
    if args.command == 'trace':
        cfg = config()
        cfg['state_dir'] = str(STATE)
        if args.mode == 'on':
            scope = binding_scope(cfg.get('binding') or {})
            if not scope:
                raise ValueError('native_uia3_binding_required')
            cfg['performance_log_scope'] = scope
            save(STATE / 'config.json', cfg)
            emit(cfg, 'trace.enabled')
        elif args.mode == 'off':
            emit(cfg, 'trace.disabled')
            cfg.pop('performance_log_scope', None)
            save(STATE / 'config.json', cfg)
        path = log_path(cfg)
        return output({'enabled': path is not None, 'path': str(path) if path else ''})
    if args.command == 'init':
        for path in (STATE, REPLY_CONFIG_ROOT, REPLY_RECORDS_ROOT):
            path.mkdir(parents=True, exist_ok=True)
        if not (STATE / 'config.json').exists():
            save(STATE / 'config.json', defaults())
        config()
        return output({'config': str(STATE / 'config.json'), 'state_dir': str(STATE)})
    if args.command == 'report':
        return output(open_report())
    if args.command == 'history':
        return output(records_history(
            args.candidate, args.job, args.conversation, args.limit))
    if args.command == 'export-records':
        return output(export_records())
    if args.command == 'export-report':
        import reply_report
        cfg = config()
        return output(reply_report.export_daily_snapshot(
            cfg.get('reply_records_root')))
    store = Store(STATE / 'reply.sqlite3')
    if args.command == 'reply-current':
        return output({
            **store.request_current_reply(),
            'message': '已清空旧任务，优先回复当前窗口后重新检测左侧'})
    if args.command == 'overlay':
        from reply_overlay import launch as launch_overlay
        return output(launch_overlay(STATE))
    if args.command in ('pause', 'resume', 'stop'):
        if args.command == 'stop':
            request_file = STATE / 'start-request.json'
            if request_file.exists():
                request = load(request_file)
                request['state'] = 'cancelled'
                save(request_file, request)
        return output(store.control(args.command))
    if args.command == 'status':
        return output(store.status())
    if args.command == 'respond':
        return output(store.respond(**load(args.file)))
    if args.command in ('takeover', 'release'):
        return output(store.manual(args.conversation, args.command == 'release'))
    if args.command == 'resolve':
        return output(store.resolve(args.request, args.outcome, args.message_id))
    if args.command == 'wait':
        return output(wait(store, args.seconds))
    if args.command == 'pending':
        return output(pending(store))
    cfg = config()
    if args.command in ('prepare', 'daily-status'):
        import startup
        return output(startup.prepare(load(args.inventory)) if args.command == 'prepare' else startup.status())
    if args.command == 'doctor':
        return output(doctor(cfg))
    if args.command == 'jobs':
        return output([{'id': j['id'], 'title': j['title']} for j in jobs(cfg).values()])
    if args.command == 'cloud-check':
        cloud = Cloud(cfg)
        status = cloud.health()
        caps = cloud.capabilities()
        catalog = cloud.catalog()
        return output({'username': cfg['cloud_username'], 'url': cfg['cloud_url'],
                       'chunks': status.get('chunks'), 'companies': catalog.get('total_companies'),
                       'positions': catalog.get('total_positions'), 'auth': 'dedicated API key',
                       'stateless_hr_reply': caps.get('stateless_hr_reply', 0)})
    if args.command == 'bind':
        result = Native(cfg).call('bind', window=args.window, chat_title=args.chat_title)
        cfg['binding'] = result['binding']
        cfg['state_dir'] = str(STATE)
        # New browser binding invalidates any previous native calibration.
        cfg['profile']['verified'] = cfg['profile']['stable_ids_verified'] = False
        cfg['profile']['draft_verified'] = cfg['profile']['send_verified'] = False
        cfg['profile']['first_send_verification_required'] = False
        save(STATE / 'config.json', cfg)
        return output(result)
    if args.command == 'probe':
        return output(Native(cfg).call('probe'))
    if args.command == 'run':
        return listen(args.send)
    if args.command == 'start':
        from stable_update import check_daily

        update = check_daily()
        if sync_job_selection(cfg):
            save(STATE / 'config.json', cfg)
        check = doctor(cfg)
        if not check['ready_to_listen'] or (args.send and not check['ready_to_send']):
            return output(check)
        cloud_preflight(cfg)
        if os.name != 'nt':
            raise ValueError('Windows required for detached launch')
        # Explicit breakaway: rejection means no child. Do not silently launch a cancellable worker.
        command = [sys.executable, str(Path(__file__).resolve()), 'run'] + (['--send'] if args.send else [])
        with (STATE / 'listener.stderr.log').open('a', encoding='utf-8') as err:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=err, creationflags=subprocess.CREATE_NO_WINDOW |
                                    subprocess.CREATE_BREAKAWAY_FROM_JOB)
        time.sleep(.7)
        if proc.poll() is not None:
            raise ValueError('listener_did_not_stay_running; inspect listener.stderr.log')
        return output({'pid': proc.pid, 'state': 'started', 'send_enabled': args.send,
                       'mode': cfg['mode'], 'stable_update': update, 'note': 'Cloud mode generates automatically; Agent mode requires an active consumer'})


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    try:
        main()
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        output({'error': str(exc)})
        sys.exit(1)
