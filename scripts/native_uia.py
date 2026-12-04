"""Native Windows UIA3/MSAA bridge. No DOM, CDP or browser attachment."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
from pathlib import Path
from performance_log import request_context, timed_method, timed_phase
from reply_records import reply_text_matches
import random
import re
import subprocess
import sys
import time

import comtypes.client
comtypes.client.GetModule('UIAutomationCore.dll')
from comtypes.gen import UIAutomationClient as U


_CONTACT_DATE = re.compile(
    r'^(?:刚刚|今天|昨天|前天|\d{1,2}分钟前|\d{1,2}小时前|'
    r'\d{1,2}:\d{2}|'
    r'\d{1,4}[-/]\d{1,2}(?:[-/]\d{1,2})?|'
    r'\d{1,2}月\d{1,2}日)$'
)
_UNREAD_COUNT = re.compile(r'^\d{1,3}\+?$')
_EDITOR_OBJECT_CHARS = re.compile(r'[\ufeff\ufffc\u200b]')
_MESSAGE_METADATA = {'已读', '未读', '送达', '已送达', '发送中'}
_PLATFORM_NOTICE_MARKERS = (
    '该职位是集招职位', '该职位为集招职位',
    '回复需消耗沟通权益', '本条消息不消耗权益',
    '使用企业VIP回复',
    '请求交换微信', '请求交换电话', '请求交换简历',
    '交换微信已发送', '交换电话已发送',
)


def parse_contact_texts(values):
    """Parse the current BOSS row's stable text order without DOM selectors."""
    values = [value.strip() for value in values if isinstance(value, str) and value.strip()]
    date_index = next((i for i, value in enumerate(values[:3]) if _CONTACT_DATE.fullmatch(value)), None)
    if date_index is None or date_index not in (0, 1):
        raise ValueError('contact_date_not_found')
    unread = ''
    if date_index == 1:
        if not _UNREAD_COUNT.fullmatch(values[0]):
            raise ValueError('contact_unread_count_invalid')
        unread = values[0]
    if len(values) < date_index + 3:
        raise ValueError('contact_row_fields_incomplete')
    return {
        'unread': unread,
        'date': values[date_index],
        'candidate_name': values[date_index + 1],
        'job_title': values[date_index + 2],
        'preview': ' '.join(values[date_index + 3:]),
    }


def normalized_editor_text(value):
    """Chromium exposes an empty contenteditable as an object-replacement glyph."""
    return _EDITOR_OBJECT_CHARS.sub('', value or '').strip()


def recover_inventory_title(accessible_name, trailing_texts):
    """Recover a full job title from BOSS's full+ellipsized accessible name."""
    name = (accessible_name or '').strip()
    suffix = ''.join(trailing_texts or [])
    if suffix and name.endswith(suffix):
        name = name[:-len(suffix)].rstrip()
    if '…' not in name:
        return name.strip()
    before = name.split('…', 1)[0]
    candidates = []
    for start in range(1, len(before)):
        tail = before[start:]
        if before.startswith(tail):
            candidates.append(start)
    if len(candidates) != 1:
        raise ValueError('inventory_title_truncated_unrecoverable')
    return before[:candidates[0]].strip()


def parse_job_card_texts(texts):
    """Parse one Job Management card exposed as ordered accessibility texts."""
    values = [str(value).strip() for value in (texts or []) if str(value).strip()]
    if len(values) < 4:
        return None
    title = values[0]
    if not title:
        return None
    offset = 1
    if values[offset] == '集':
        offset += 1
    if len(values) <= offset + 2:
        return None
    return {
        'title': title,
        'company': values[offset],
        'city': values[offset + 1],
        'status': 'active' if '开放中' in values else
                  ('inactive' if '已关闭' in values else 'unknown'),
    }


def classify_message(direct_classes, incoming_classes, outgoing_classes, system_classes):
    """Classify from direct native children, never from message text guesses."""
    tokens = set()
    for value in direct_classes:
        tokens.update(value.split())
    system = set(system_classes) | {'message-card-wrap', 'item-system'}
    incoming = set(incoming_classes)
    outgoing = set(outgoing_classes)
    if tokens.intersection(system):
        return 'system'
    if tokens.intersection(incoming) or 'figure' in tokens:
        return 'candidate'
    if tokens.intersection(outgoing) or 'text' in tokens:
        return 'recruiter'
    return 'unknown'


def is_platform_notice_text(text):
    return any(marker in (text or '') for marker in _PLATFORM_NOTICE_MARKERS)


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ('wVk', wintypes.WORD),
        ('wScan', wintypes.WORD),
        ('dwFlags', wintypes.DWORD),
        ('time', wintypes.DWORD),
        ('dwExtraInfo', ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ('dx', wintypes.LONG),
        ('dy', wintypes.LONG),
        ('mouseData', wintypes.DWORD),
        ('dwFlags', wintypes.DWORD),
        ('time', wintypes.DWORD),
        ('dwExtraInfo', ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ('uMsg', wintypes.DWORD),
        ('wParamL', wintypes.WORD),
        ('wParamH', wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [('mi', _MOUSEINPUT), ('ki', _KEYBDINPUT), ('hi', _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ('union',)
    _fields_ = [('type', wintypes.DWORD), ('union', _INPUTUNION)]


def _keyboard_record(wvk=0, wscan=0, flags=0):
    record = _INPUT(type=1)
    record.ki = _KEYBDINPUT(wVk=wvk, wScan=wscan, dwFlags=flags, time=0, dwExtraInfo=0)
    return record


def _send_keyboard_records(records):
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user.SendInput.restype = wintypes.UINT
    array = (_INPUT * len(records))(*records)
    if user.SendInput(len(records), array, ctypes.sizeof(_INPUT)) != len(records):
        raise ValueError('native_keyboard_input_rejected')


def click_screen_point(x, y, right=False):
    """Click the center of a verified native control."""
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user.SetCursorPos.restype = wintypes.BOOL
    if not user.SetCursorPos(int(x), int(y)):
        raise ValueError('native_mouse_position_rejected')
    down = _INPUT(type=0)
    down.mi = _MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=0x0008 if right else 0x0002,
                          time=0, dwExtraInfo=0)
    up = _INPUT(type=0)
    up.mi = _MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=0x0010 if right else 0x0004,
                        time=0, dwExtraInfo=0)
    array = (_INPUT * 2)(down, up)
    user.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user.SendInput.restype = wintypes.UINT
    if user.SendInput(2, array, ctypes.sizeof(_INPUT)) != 2:
        raise ValueError('native_mouse_input_rejected')


def scroll_screen_wheel(x, y, clicks):
    """Scroll a verified area with the mouse wheel (negative = down)."""
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user.SetCursorPos.restype = wintypes.BOOL
    if not user.SetCursorPos(int(x), int(y)):
        raise ValueError('native_mouse_position_rejected')
    record = _INPUT(type=0)
    record.mi = _MOUSEINPUT(
        dx=0, dy=0,
        mouseData=ctypes.c_uint32(int(clicks) * 120).value,
        dwFlags=0x0800, time=0, dwExtraInfo=0)
    array = (_INPUT * 1)(record)
    user.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user.SendInput.restype = wintypes.UINT
    if user.SendInput(1, array, ctypes.sizeof(_INPUT)) != 1:
        raise ValueError('native_mouse_input_rejected')


def is_exchange_request_text(text):
    text = text or ''
    if re.match(r'^(?:对方|候选人).{0,16}(?:发送|发给您).{0,5}简历.{0,12}(?:是否同意|是否接收)', text):
        return True
    if '交换' not in text:
        return False
    if not any(kind in text for kind in ('微信', '电话', '手机', '简历')):
        return False
    if '已发送' in text or '已通过' in text:
        return False
    return any(marker in text for marker in (
        '请求', '是否同意', '想和您交换', '我想要和您交换', '希望和您交换'))


def is_closed_conversation_text(text):
    return bool(re.match(
        r'^(?:沟通职位已关闭|沟通已关闭|对方已关闭沟通)',
        str(text or '').strip()))


_RECALL_NOTICE = re.compile(
    r'^(?:你|您|对方|候选人|[\u4e00-\u9fffA-Za-z·]{1,12})?'
    r'撤回(?:了)?(?:一条)?(?:消息|语音|图片|视频|文件|表情)[。！!]?$')


def is_recall_notice_text(text):
    return bool(_RECALL_NOTICE.fullmatch(str(text or '').strip()))


def contact_card_kind(text, role=''):
    """Return phone/wechat/resume for a BOSS contact-exchange card."""
    text = str(text or '').strip()
    if not text:
        return ''
    if re.search(r'的手机号|复制手机号|的手机号码', text):
        return 'phone'
    if re.search(r'的微信号|复制微信号|的微信', text):
        return 'wechat'
    if (role == 'recruiter'
            and re.search(r'的?简历', text)
            and re.search(r'发送|发给您|查收|收到|交换|附件|下载', text)):
        return 'resume'
    if role == 'candidate':
        if re.search(r'(?:手机号|手机号码|电话)\s*(?:是|为)?\s*[:：]?\s*1[3-9]\d{9}', text):
            return 'phone'
        if re.search(r'(?:微信号|微信|wx|vx)\s*(?:是|为)?\s*[:：]?\s*[A-Za-z0-9_-]{6,20}',
                     text, re.I):
            return 'wechat'
        if re.search(r'这是我的简历|简历如下|简历在这里|简历发您|发给您简历', text):
            return 'resume'
    return ''


def _send_unicode_text(value):
    units = value.encode('utf-16-le')
    records = []
    for index in range(0, len(units), 2):
        unit = int.from_bytes(units[index:index + 2], 'little')
        records.append(_keyboard_record(wscan=unit, flags=0x0004))
        records.append(_keyboard_record(wscan=unit, flags=0x0004 | 0x0002))
    if records:
        _send_keyboard_records(records)


def foreground_hwnd():
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.GetForegroundWindow.restype = wintypes.HWND
    return int(user.GetForegroundWindow() or 0)


def hash_value(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def birth(pid):
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k.OpenProcess(0x1000, False, int(pid))
    if not handle:
        raise ValueError('bound_process_unavailable')
    values = [ctypes.c_uint64() for _ in range(4)]
    try:
        if not k.GetProcessTimes(handle, *[ctypes.byref(v) for v in values]):
            raise ValueError('process_creation_time_unavailable')
        return str(values[0].value)
    finally:
        k.CloseHandle(handle)


class Bridge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.uia = comtypes.client.CreateObject(U.CUIAutomation, interface=U.IUIAutomation)
        self.walker = self.uia.RawViewWalker

    def all(self, root):
        a = root.FindAll(4, self.uia.CreateTrueCondition())
        if a.Length > 6000:
            raise ValueError('native_tree_exceeds_bound')
        return [a.GetElement(i) for i in range(a.Length)]

    def rid(self, node):
        return ','.join(map(str, node.GetRuntimeId()))

    def url(self, node):
        value = node.GetCurrentPropertyValue(30045)
        return value if isinstance(value, str) else ''

    def docs(self, root):
        a = root.FindAll(4, self.uia.CreatePropertyCondition(30003, 50030))
        return [a.GetElement(i) for i in range(a.Length)]

    def window_docs(self, hwnd):
        # Electron's embedded browser can be a separate native fragment root.
        # A FindAll on only the main HWND may return a cached inactive chat document.
        user = ctypes.WinDLL('user32', use_last_error=True)
        user.IsWindowVisible.argtypes = [wintypes.HWND]
        user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        windows = [int(hwnd)]
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def collect(child, _):
            if len(windows) >= 80:
                return False
            name = ctypes.create_unicode_buffer(256)
            user.GetClassNameW(child, name, len(name))
            if user.IsWindowVisible(child) and ('Chrome' in name.value or 'WebView' in name.value):
                windows.append(int(child))
            return True
        callback = callback_type(collect)
        user.EnumChildWindows.argtypes = [wintypes.HWND, callback_type, wintypes.LPARAM]
        user.EnumChildWindows(int(hwnd), callback, 0)
        result = {}
        for handle in windows:
            try:
                node = self.uia.ElementFromHandle(handle)
                docs = self.docs(node)
                if node.CurrentControlType == 50030:
                    docs.append(node)
                for doc in docs:
                    result[self.rid(doc)] = doc
            except Exception:
                continue
        return list(result.values())

    def browser_child_windows(self, hwnd):
        user = ctypes.WinDLL('user32', use_last_error=True)
        user.IsWindowVisible.argtypes = [wintypes.HWND]
        user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        handles = []
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def collect(child, _):
            if len(handles) >= 80:
                return False
            name = ctypes.create_unicode_buffer(256)
            user.GetClassNameW(child, name, len(name))
            if user.IsWindowVisible(child) and (
                    name.value.startswith('Chrome_RenderWidgetHost') or 'WebView' in name.value):
                handles.append(int(child))
            return True

        callback = callback_type(collect)
        user.EnumChildWindows.argtypes = [wintypes.HWND, callback_type, wintypes.LPARAM]
        user.EnumChildWindows(int(hwnd), callback, 0)
        return handles

    def boss_render_window(self):
        matches = []
        for handle in self.browser_child_windows(self.cfg['binding']['hwnd']):
            try:
                node = self.uia.ElementFromHandle(handle)
                docs = self.docs(node)
                if node.CurrentControlType == 50030:
                    docs.append(node)
                if any(not doc.CurrentIsOffscreen
                       and self.url(doc).startswith('https://www.zhipin.com/web/chat/')
                       and not self.url(doc).startswith('https://www.zhipin.com/web/frame/')
                       for doc in docs):
                    matches.append(handle)
            except Exception:
                continue
        if len(matches) != 1:
            raise ValueError('boss_render_window_not_unique')
        return matches[0]

    def pattern(self, node, ident, interface):
        try:
            pointer = node.GetCurrentPattern(ident)
            return pointer.QueryInterface(interface) if pointer else None
        except Exception:
            return None

    def find_all_named(self, root, name):
        """Fast UIA name lookup; avoids walking the whole BOSS tree."""
        try:
            condition = self.uia.CreatePropertyCondition(30005, name)
            found = root.FindAll(4, condition)
            return [found.GetElement(i) for i in range(found.Length)]
        except Exception:
            return []

    def text(self, node):
        p = self.pattern(node, 10002, U.IUIAutomationValuePattern)
        if p:
            return p.CurrentValue or ''
        p = self.pattern(node, 10014, U.IUIAutomationTextPattern)
        if p:
            return p.DocumentRange.GetText(-1) or ''
        return node.CurrentName or ''

    def text_values(self, root, excluded=None):
        excluded = set(excluded or ())
        values = []
        for item in self.all(root):
            if item.CurrentControlType != 50020:
                continue
            value = self.text(item).strip()
            if value and value not in excluded:
                values.append(value)
        return values

    def single_text(self, root, token, error):
        values = self.text_values(self.one(root, token))
        if not values:
            raise ValueError(error)
        # BOSS can split one name into multiple adjacent accessibility Text
        # nodes (for example "刘极" + "伋").
        return ''.join(values)

    def contact_fields(self, row):
        return parse_contact_texts(self.text_values(row))

    def contact_id(self, fields, row=None, runtime=None):
        b = self.cfg['binding']
        runtime = runtime or (self.rid(row) if row is not None else '')
        return 'session:' + hash_value([
            b.get('hwnd'), b.get('pid'), b.get('birth'), b.get('chat_title'),
            self.cfg.get('account', ''), fields['candidate_name'], fields['job_title'], runtime,
        ])[:32]

    def editor_text(self, editor=None):
        editor = editor or self.one(self.bound(), self.cfg['profile']['editor_class'], visible=True)
        return normalized_editor_text(self.text(editor))

    def focus_editor(self):
        main = int(self.cfg['binding']['hwnd'])
        if foreground_hwnd() != main:
            raise ValueError('native_typing_requires_existing_foreground')
        editor = self.one(self.bound(), self.cfg['profile']['editor_class'], visible=True)
        render = self.boss_render_window()
        user = ctypes.WinDLL('user32', use_last_error=True)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user.GetWindowThreadProcessId.restype = wintypes.DWORD
        kernel.GetCurrentThreadId.restype = wintypes.DWORD
        user.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user.SetFocus.argtypes = [wintypes.HWND]
        user.SetFocus.restype = wintypes.HWND
        user.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        user.ScreenToClient.restype = wintypes.BOOL
        user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM]
        user.PostMessageW.restype = wintypes.BOOL
        process_id = wintypes.DWORD()
        target_thread = user.GetWindowThreadProcessId(main, ctypes.byref(process_id))
        current_thread = kernel.GetCurrentThreadId()
        attached = bool(user.AttachThreadInput(current_thread, target_thread, True))
        try:
            user.SetFocus(render)
            time.sleep(.08)
            editor.SetFocus()
            if self.focused(editor, main, timeout=1.2):
                return editor
            # The in-app browser can leave DOM focus in the Codex composer
            # after UIA SetFocus. A click on the editor's own accessible point
            # restores focus without using coordinates for submit.
            point, ok = editor.GetClickablePoint()
            if ok:
                client = wintypes.POINT(point.x, point.y)
                if user.ScreenToClient(render, ctypes.byref(client)):
                    lparam = (client.y << 16) | (client.x & 0xffff)
                    user.PostMessageW(render, 0x0200, 0, lparam)
                    user.PostMessageW(render, 0x0201, 1, lparam)
                    user.PostMessageW(render, 0x0202, 0, lparam)
                    if self.focused(editor, main, timeout=1.0):
                        return editor
        finally:
            if attached:
                user.AttachThreadInput(current_thread, target_thread, False)
        raise ValueError('native_editor_focus_not_verified')

    def focused(self, editor, main, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if foreground_hwnd() != main:
                raise ValueError('foreground_changed_during_typing')
            try:
                focused = self.uia.GetFocusedElement()
                if self.rid(focused) == self.rid(editor):
                    return True
            except Exception:
                pass
            time.sleep(.04)
        return False

    def wait_editor_text(self, editor, expected):
        # Chromium/editor text is normalized on read, so a verification point
        # that lands right after a space must compare the same normalized form.
        expected = normalized_editor_text(expected)
        deadline = time.monotonic() + .9
        while time.monotonic() < deadline:
            actual = self.editor_text(editor)
            if actual == expected:
                return
            time.sleep(.025)
        raise ValueError('native_editor_text_not_verified')

    @timed_method('uia.write_draft')
    def type_editor_text(self, value, before_write=None):
        if not isinstance(value, str) or not value or len(value) > 1000:
            raise ValueError('reply_text_invalid')
        if value != value.strip() or any(char in value for char in '\r\n\0'):
            raise ValueError('reply_text_must_be_single_line')
        editor = self.focus_editor()
        if self.editor_text(editor):
            raise ValueError('human_draft_present')
        if before_write:
            before_write(editor)
        typed = ''
        for index, char in enumerate(value):
            if foreground_hwnd() != int(self.cfg['binding']['hwnd']):
                raise ValueError('foreground_changed_during_typing')
            _send_unicode_text(char)
            typed += char
            time.sleep(random.uniform(.025, .065) + (.12 if char in '，。？！；：' else 0))
            if (index + 1) % 4 == 0 or char in '，。？！；：' or index + 1 == len(value):
                self.wait_editor_text(editor, typed)
        return editor

    def clear_editor(self, expected, before_clear=None):
        editor = self.focus_editor()
        if self.editor_text(editor) != expected:
            raise ValueError('draft_changed_refusing_to_clear')
        if before_clear:
            before_clear(editor)
        _send_keyboard_records([
            _keyboard_record(wvk=0x11),
            _keyboard_record(wvk=0x41),
            _keyboard_record(wvk=0x41, flags=0x0002),
            _keyboard_record(wvk=0x11, flags=0x0002),
            _keyboard_record(wvk=0x08),
            _keyboard_record(wvk=0x08, flags=0x0002),
        ])
        self.wait_editor_text(editor, '')

    def nodes(self, root, token, visible=False):
        if not token:
            raise ValueError('native_selector_not_configured')
        required = set(token.split())
        # UIA property lookup is much cheaper than materializing every
        # descendant. Full class strings (for example the list container) still
        # work; multi-class tokens fall back when BOSS adds extra state classes.
        try:
            found = self.exact_class_elements(root, token)
            result = [found.GetElement(i) for i in range(found.Length)]
        except Exception:
            result = None
        if result:
            return [n for n in result if not visible or not n.CurrentIsOffscreen]
        return [n for n in self.all(root) if required.issubset(set(n.CurrentClassName.split()))
                and (not visible or not n.CurrentIsOffscreen)]

    def one(self, root, token, visible=False):
        nodes = self.nodes(root, token, visible=visible)
        if not nodes:
            # Chromium may expose a virtual list container through element
            # ancestry while omitting it from Document.FindAll descendants.
            # Walk the tree once instead of climbing ten parents for every node.
            required = set(token.split())
            candidates = {}
            stack = [root]
            while stack:
                node = stack.pop()
                if (required.issubset(set(node.CurrentClassName.split()))
                        and (not visible or not node.CurrentIsOffscreen)):
                    candidates[self.rid(node)] = node
                try:
                    child = self.walker.GetFirstChildElement(node)
                except Exception:
                    child = None
                while child:
                    stack.append(child)
                    try:
                        child = self.walker.GetNextSiblingElement(child)
                    except Exception:
                        break
            nodes = list(candidates.values())
        if len(nodes) != 1:
            raise ValueError('native_control_not_unique:' + token)
        return nodes[0]

    def bound(self):
        b = self.cfg.get('binding') or {}
        if b.get('version') != 2 or birth(b.get('pid', 0)) != b.get('birth'):
            raise ValueError('native_uia3_binding_required')
        w = self.uia.ElementFromHandle(int(b['hwnd']))
        if w.CurrentProcessId != b['pid']:
            raise ValueError('bound_window_changed')
        self.dismiss_boss_login_notice(int(b['hwnd']))
        docs = self.window_docs(b['hwnd'])
        chats = [d for d in docs if d.CurrentName == b['chat_title'] and self.url(d).startswith('app://')]
        bosses = [d for d in docs if not d.CurrentIsOffscreen
                  and self.url(d).startswith('https://www.zhipin.com/web/chat/')
                  and not self.url(d).startswith('https://www.zhipin.com/web/frame/')]
        if len(chats) != 1 or chats[0].CurrentIsOffscreen or len(bosses) != 1:
            raise ValueError('bound_chat_or_boss_not_visible')
        self.cfg['binding']['runtime_id'] = self.rid(bosses[0])
        return bosses[0]

    def bind(self, hwnd, chat_title):
        w = self.uia.ElementFromHandle(int(hwnd))
        self.dismiss_boss_login_notice(int(hwnd))
        docs = self.window_docs(hwnd)
        chats = [d for d in docs if d.CurrentName == chat_title and self.url(d).startswith('app://')]
        bosses = [d for d in docs if self.url(d).startswith('https://www.zhipin.com/web/chat/')]
        if len(chats) != 1 or len(bosses) != 1 or chats[0].CurrentIsOffscreen:
            raise ValueError('unique_current_chat_and_boss_required')
        pid = int(w.CurrentProcessId)
        return {'binding': {'version': 2, 'hwnd': int(hwnd), 'pid': pid, 'birth': birth(pid),
                            'chat_title': chat_title, 'runtime_id': self.rid(bosses[0])}}

    def host_window(self):
        user = ctypes.WinDLL('user32', use_last_error=True)
        user.IsWindowVisible.argtypes = [wintypes.HWND]
        user.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        allowed_pids = set()
        for image in ('ChatGPT.exe', 'Codex.exe'):
            try:
                output = subprocess.run(
                    ['tasklist', '/FI', f'IMAGENAME eq {image}', '/FO', 'CSV', '/NH'],
                    capture_output=True, text=True, encoding='utf-8-sig',
                    timeout=3, creationflags=subprocess.CREATE_NO_WINDOW).stdout
                for line in output.splitlines():
                    if line.startswith('"'):
                        allowed_pids.add(int(line.split('","')[1]))
            except Exception:
                pass
        callback_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        matches = []

        def collect(hwnd, _):
            if not user.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in allowed_pids:
                return True
            try:
                docs = self.window_docs(int(hwnd))
                chats = [
                    doc for doc in docs
                    if self.url(doc).startswith('app://')
                    and not doc.CurrentIsOffscreen]
                if len(chats) == 1:
                    matches.append((int(hwnd), chats[0].CurrentName))
            except Exception:
                pass
            return True

        callback = callback_type(collect)
        user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
        user.EnumWindows(callback, 0)
        if len(matches) != 1:
            raise ValueError('unique_visible_codex_chat_window_required')
        return matches[0]

    def visible_boss_docs(self, hwnd):
        return [
            doc for doc in self.window_docs(hwnd)
            if not doc.CurrentIsOffscreen
            and self.url(doc).startswith('https://www.zhipin.com/web/chat/')
            and not self.url(doc).startswith('https://www.zhipin.com/web/frame/')]

    def collapse_sidebar(self, root):
        hide_names = {
            'Hide sidebar', 'Close sidebar', '隐藏侧边栏', '隐藏边栏',
            '收起侧边栏', '关闭侧边栏', '收起聊天列表'}
        show_names = {
            'Show sidebar', 'Open sidebar', '显示侧边栏', '展开侧边栏',
            '打开侧边栏'}

        def find():
            return [
                node for node in self.all(root)
                if node.CurrentControlType == 50000
                and not node.CurrentIsOffscreen
                and node.CurrentName in hide_names | show_names]

        nodes = find()
        if len(nodes) != 1:
            raise ValueError('sidebar_control_not_unique')
        if nodes[0].CurrentName in show_names:
            return {'state': 'collapsed', 'changed': False}
        expand = self.pattern(
            nodes[0], 10005, U.IUIAutomationExpandCollapsePattern)
        if expand:
            expand.Collapse()
        else:
            self.invoke(nodes[0])
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            time.sleep(.1)
            nodes = find()
            if len(nodes) == 1 and nodes[0].CurrentName in show_names:
                return {'state': 'collapsed', 'changed': True}
        raise ValueError('sidebar_collapse_unconfirmed')

    def open_boss_tab(self, root):
        url = 'https://www.zhipin.com/web/chat/index'

        def boss_tabs():
            return [
                node for node in self.all(root)
                if node.CurrentControlType == 50019
                and not node.CurrentIsOffscreen
                and node.CurrentName == 'BOSS直聘']

        tabs = boss_tabs()
        if tabs:
            self.invoke(tabs[0])
            return 'existing_tab'
        show = [
            node for node in self.all(root)
            if node.CurrentControlType == 50000
            and not node.CurrentIsOffscreen
            and node.CurrentName in ('Show tabs', '显示标签页')]
        if len(show) == 1:
            toggle = self.pattern(
                show[0], 10015, U.IUIAutomationTogglePattern)
            if toggle:
                toggle.Toggle()
            else:
                self.invoke(show[0])
            time.sleep(.5)
            tabs = boss_tabs()
            if tabs:
                self.invoke(tabs[0])
                return 'existing_tab'
        addresses = [
            node for node in self.all(root)
            if node.CurrentControlType == 50003
            and not node.CurrentIsOffscreen
            and ('搜索或输入网址' in node.CurrentName
                 or '搜索文件或输入 URL' in node.CurrentName)]
        if len(addresses) != 1:
            raise ValueError('codex_address_bar_not_unique')
        value = self.pattern(
            addresses[0], 10002, U.IUIAutomationValuePattern)
        if not value:
            raise ValueError('codex_address_bar_value_pattern_unavailable')
        value.SetValue(url)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            suggestions = [
                node for node in self.all(root)
                if node.CurrentControlType == 50007
                and not node.CurrentIsOffscreen
                and node.CurrentName.startswith('BOSS直聘')
                and 'zhipin.com/web/chat' in node.CurrentName]
            if suggestions:
                self.invoke(suggestions[0])
                return 'new_tab'
            time.sleep(.1)
        raise ValueError('boss_address_suggestion_not_found')

    def open_boss(self):
        hwnd, chat_title = self.host_window()
        self.dismiss_boss_login_notice(int(hwnd))
        root = self.uia.ElementFromHandle(int(hwnd))
        sidebar = self.collapse_sidebar(root)
        bosses = self.visible_boss_docs(hwnd)
        opened = 'already_open'
        if not bosses:
            opened = self.open_boss_tab(root)
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                time.sleep(.25)
                self.dismiss_boss_login_notice(int(hwnd))
                bosses = self.visible_boss_docs(hwnd)
                if len(bosses) == 1:
                    break
        if len(bosses) != 1:
            raise ValueError('boss_page_not_ready_after_open')
        sidebar = self.collapse_sidebar(self.uia.ElementFromHandle(int(hwnd)))
        binding = self.bind(hwnd, chat_title)
        return {
            'state': 'ready',
            'opened': opened,
            'sidebar': sidebar,
            'chat_title': chat_title,
            **binding}

    def auto_bind(self):
        user = ctypes.WinDLL('user32', use_last_error=True)
        user.IsWindowVisible.argtypes = [wintypes.HWND]
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        allowed_pids = set()
        for image in ('ChatGPT.exe', 'Codex.exe'):
            try:
                output = subprocess.run(['tasklist', '/FI', f'IMAGENAME eq {image}', '/FO', 'CSV', '/NH'],
                                        capture_output=True, text=True, encoding='utf-8-sig',
                                        timeout=3, creationflags=subprocess.CREATE_NO_WINDOW).stdout
                for line in output.splitlines():
                    if line.startswith('"'):
                        allowed_pids.add(int(line.split('","')[1]))
            except Exception:
                pass
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        matches = []
        def collect(hwnd, _):
            if not user.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in allowed_pids:
                return True
            try:
                docs = self.window_docs(int(hwnd))
                chats = [d for d in docs if self.url(d).startswith('app://') and not d.CurrentIsOffscreen]
                bosses = [d for d in docs if self.url(d).startswith('https://www.zhipin.com/web/chat/')
                          and not d.CurrentIsOffscreen]
                if len(chats) == 1 and len(bosses) == 1:
                    matches.append((int(hwnd), chats[0].CurrentName))
            except Exception:
                pass
            return True
        callback = callback_type(collect)
        user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
        user.EnumWindows(callback, 0)
        if len(matches) != 1:
            raise ValueError('unique_visible_codex_boss_window_required')
        return self.bind(*matches[0])

    def invoke(self, node):
        # Native MSAA default action first; choose a route BEFORE dispatch, never retry an unknown dispatch.
        legacy = self.pattern(node, 10018, U.IUIAutomationLegacyIAccessiblePattern)
        if legacy and legacy.CurrentDefaultAction:
            legacy.DoDefaultAction()
            return 'msaa_default_action'
        invoke = self.pattern(node, 10000, U.IUIAutomationInvokePattern)
        if invoke:
            invoke.Invoke()
            return 'uia_invoke'
        select = self.pattern(node, 10010, U.IUIAutomationSelectionItemPattern)
        if select:
            select.Select()
            return 'uia_select'
        raise ValueError('native_action_pattern_unavailable')

    def invoke_submit(self, node):
        """Prefer UIA Invoke for BOSS submit; its MSAA default action is a no-op."""
        invoke = self.pattern(node, 10000, U.IUIAutomationInvokePattern)
        if invoke:
            invoke.Invoke()
            return 'uia_invoke'
        return self.invoke(node)

    def invoke_with_parents(self, node):
        for _ in range(6):
            if self.pattern(node, 10000, U.IUIAutomationInvokePattern):
                return self.invoke(node)
            legacy = self.pattern(node, 10018, U.IUIAutomationLegacyIAccessiblePattern)
            if legacy and legacy.CurrentDefaultAction:
                return self.invoke(node)
            node = self.walker.GetParentElement(node)
        raise ValueError('native_named_target_not_invokable')

    def invoke_near(self, node, depth=2):
        """Invoke the node or a close ancestor; never the whole document."""
        for _ in range(depth + 1):
            if self.pattern(node, 10000, U.IUIAutomationInvokePattern):
                return self.invoke(node)
            legacy = self.pattern(node, 10018, U.IUIAutomationLegacyIAccessiblePattern)
            if legacy and legacy.CurrentDefaultAction:
                return self.invoke(node)
            try:
                node = self.walker.GetParentElement(node)
            except Exception:
                break
        return None

    def click_node_center(self, node):
        """Invoke a node, or click the verified center of its closest container."""
        route = self.invoke_near(node, depth=1)
        if route:
            return route
        target = node
        try:
            parent = self.walker.GetParentElement(node)
            if parent is not None:
                inner = node.CurrentBoundingRectangle
                outer = parent.CurrentBoundingRectangle
                if (outer.right > outer.left and outer.bottom > outer.top
                        and outer.left <= inner.left and outer.top <= inner.top
                        and outer.right >= inner.right and outer.bottom >= inner.bottom):
                    target = parent
        except Exception:
            pass
        rect = target.CurrentBoundingRectangle
        if rect.right <= rect.left or rect.bottom <= rect.top:
            raise ValueError('toolbar_target_not_clickable')
        if foreground_hwnd() != int(self.cfg['binding']['hwnd']):
            raise ValueError('native_click_requires_foreground')
        click_screen_point((rect.left + rect.right) // 2,
                           (rect.top + rect.bottom) // 2)
        return 'screen_click'

    def confirm_exchange_dialog(self, label):
        """BOSS asks 确定与对方交换微信/电话吗？ before sending the request."""
        texts = {
            '换微信': ('确定与对方交换微信吗？',),
            '换电话': ('确定与对方交换电话吗？', '确定与对方交换手机吗？',
                       '确定与对方交换手机号吗？'),
            '求简历': ('确定与对方交换简历吗？',),
        }
        dialog_texts = texts.get(label)
        if not dialog_texts:
            return None
        for _ in range(8):
            time.sleep(.25)
            try:
                root = self.bound()
            except Exception:
                continue
            dialog = [n for text in dialog_texts
                      for n in self.find_all_named(root, text)
                      if not n.CurrentIsOffscreen]
            if not dialog:
                continue
            rect = dialog[0].CurrentBoundingRectangle
            center = ((rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2)
            confirms = [n for n in self.find_all_named(root, '确定')
                        if not n.CurrentIsOffscreen]
            if confirms:
                def distance(node):
                    box = node.CurrentBoundingRectangle
                    return (abs((box.left + box.right) / 2 - center[0])
                            + abs((box.top + box.bottom) / 2 - center[1]))
                confirms.sort(key=distance)
                return self.click_node_center(confirms[0])
            cancels = [n for n in self.find_all_named(root, '取消')
                       if not n.CurrentIsOffscreen]
            if cancels:
                self.click_node_center(cancels[0])
            raise ValueError('exchange_confirm_unavailable:' + label)
        return None

    def named_action(self, root, label):
        found = [n for n in self.all(root) if n.CurrentName == label and not n.CurrentIsOffscreen]
        if len(found) > 1:
            preferred = [n for n in found
                         if n.CurrentControlType in (50020, 50005)]
            if preferred:
                found = preferred
        if len(found) > 1:
            def area(node):
                rect = node.CurrentBoundingRectangle
                return max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
            found.sort(key=area)
            if area(found[1]) > area(found[0]) * 1.2:
                found = [found[0]]
        if len(found) != 1:
            raise ValueError('native_named_target_not_unique:' + label)
        return self.invoke_with_parents(found[0])

    def find_toolbar(self, label):
        root = self.bound()
        found = []
        for node in self.all(root):
            try:
                if node.CurrentIsOffscreen:
                    continue
                name = (node.CurrentName or '').strip()
                if name == label or (name.startswith(label)
                                     and len(name) <= len(label) + 3):
                    found.append(node)
            except Exception:
                continue
        if len(found) > 1:
            links = [n for n in found if n.CurrentControlType == 50005]
            if len(links) == 1:
                found = links
        if len(found) != 1:
            raise ValueError('toolbar_target_not_unique:' + label)
        return found[0]

    def click_toolbar(self, label):
        """Click a BOSS conversation toolbar action by its visible label.

        The WeChat/phone exchange spans can carry a remaining-count badge, so
        the label may be followed by a short number.
        """
        node = self.find_toolbar(label)
        if not node.CurrentIsEnabled:
            raise ValueError('toolbar_target_disabled:' + label)
        route = self.click_node_center(node)
        confirmed_dialog = self.confirm_exchange_dialog(label)
        return {'state': 'exchange_sent' if confirmed_dialog else 'exchange_clicked',
                'label': label, 'route': route,
                'confirm_route': confirmed_dialog}

    def dismiss_boss_login_notice(self, hwnd):
        # Chromium exposes this tab-modal as a separate RootView window rather
        # than a document descendant. Dismiss only the exact known login notice.
        try:
            root = self.uia.ElementFromHandle(int(hwnd))
            dialogs = [n for n in self.all(root)
                       if n.CurrentControlType == 50032
                       and 'zhipin.com' in (n.CurrentName or '').lower()]
        except Exception:
            return 'not_found'
        for dialog in dialogs:
            try:
                items = self.all(dialog)
            except Exception:
                continue
            notice = [n for n in items if n.CurrentControlType == 50020
                      and ('登录过' in (n.CurrentName or '')
                           or '请勿重复登录' in (n.CurrentName or ''))]
            if not notice:
                continue
            buttons = [n for n in items if n.CurrentControlType == 50000
                       and (n.CurrentName or '').strip() in ('确定', '确认', 'OK')
                       and not n.CurrentIsOffscreen]
            if len(buttons) != 1:
                raise ValueError('boss_login_notice_confirm_not_unique')
            self.invoke(buttons[0])
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    remaining = [n for n in self.all(self.uia.ElementFromHandle(int(hwnd)))
                                 if n.CurrentControlType == 50032
                                 and 'zhipin.com' in (n.CurrentName or '').lower()
                                 and not n.CurrentIsOffscreen]
                except Exception:
                    remaining = []
                if not remaining:
                    return 'dismissed'
                time.sleep(.15)
            raise ValueError('boss_login_notice_dismiss_unconfirmed')
        return 'not_found'

    def inspect(self, pattern='chat|message|editor|user-list|job|select|position|name'):
        root = self.bound()
        hints = []
        for n in self.all(root):
            if not re.search(pattern, n.CurrentClassName):
                continue
            legacy = self.pattern(n, 10018, U.IUIAutomationLegacyIAccessiblePattern)
            hints.append({'class': n.CurrentClassName, 'name': n.CurrentName, 'id': n.CurrentAutomationId,
                          'runtime': self.rid(n), 'offscreen': bool(n.CurrentIsOffscreen),
                          'parent_class': self.walker.GetParentElement(n).CurrentClassName,
                          'legacy_action': legacy.CurrentDefaultAction if legacy else None,
                          'value_pattern': bool(self.pattern(n, 10002, U.IUIAutomationValuePattern)),
                          'scroll_pattern': bool(self.pattern(n, 10004, U.IUIAutomationScrollPattern))})
            if len(hints) >= 100:
                break
        return {'state': 'inspect', 'url': self.url(root), 'hints': hints}

    def wait_url(self, fragment, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if fragment in self.url(self.bound()):
                    return
            except Exception:
                pass
            time.sleep(.15)
        raise ValueError('boss_page_navigation_not_confirmed')

    def wait_messages_ready(self, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                root = self.bound()
                if '/web/chat/index' not in self.url(root):
                    raise ValueError('message_page_not_opened')
                editors = self.nodes(root, self.cfg['profile']['editor_class'], visible=True)
                rows = self.nodes(root, self.cfg['profile']['item_class'], visible=True)
                names = self.nodes(root, self.cfg['profile']['name_class'], visible=True)
                jobs = self.nodes(root, self.cfg['profile']['job_class'], visible=True)
                if len(editors) == 1 and rows and len(names) == 1 and len(jobs) == 1:
                    return root
            except Exception:
                pass
            time.sleep(.2)
        raise ValueError('message_page_not_ready')

    def child_texts(self, node):
        values = []
        for item in self.all(node):
            if item.CurrentControlType == 50020 and item.CurrentName.strip():
                values.append(item.CurrentName)
        return values

    def detect_account(self):
        root = self.bound()
        ignored = {'更多', '全部职位', '今日数据'}
        candidates = []
        for node in self.all(root):
            if 'ui-dropmenu-label' not in node.CurrentClassName.split() or node.CurrentIsOffscreen:
                continue
            values = self.text_values(node)
            if len(values) == 1 and values[0] not in ignored and values[0].strip():
                candidates.append(values[0].strip())
        candidates = list(dict.fromkeys(candidates))
        if len(candidates) != 1:
            raise ValueError('boss_account_name_not_unique')
        return candidates[0]

    def inventory(self):
        root = self.bound()
        if '/web/chat/data-recruit' not in self.url(root):
            self.named_action(root, '招聘数据')
            self.wait_url('/web/chat/data-recruit')
        deadline = time.monotonic() + 8
        while True:
            root = self.bound()
            selections = [n for n in self.all(root)
                          if 'ui-select-selection' in n.CurrentClassName.split()
                          and not n.CurrentIsOffscreen]
            candidates = []
            for node in selections:
                parent = node
                for _ in range(3):
                    parent = self.walker.GetParentElement(parent)
                    if 'select-job' in parent.CurrentClassName.split():
                        candidates.append(node)
                        break
            if not candidates:
                candidates = [n for n in self.all(root)
                              if not n.CurrentIsOffscreen and n.CurrentName.strip()
                              and ('\ue603' in n.CurrentName or n.CurrentName.endswith(''))]
            if len(candidates) == 1:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(.2)
        if len(candidates) != 1:
            raise ValueError('inventory_job_dropdown_not_unique')
        dropdowns = [n for n in self.all(root)
                     if 'ui-dropdown-list' in n.CurrentClassName.split()
                     and not n.CurrentIsOffscreen]
        if not dropdowns:
            self.invoke(candidates[0])
            time.sleep(.3)
            dropdowns = [n for n in self.all(self.bound())
                         if 'ui-dropdown-list' in n.CurrentClassName.split()
                         and not n.CurrentIsOffscreen]
        if len(dropdowns) != 1:
            raise ValueError('inventory_dropdown_not_unique')
        dropdown = dropdowns[0]
        option_nodes = [n for n in self.all(dropdown)
                        if n.CurrentControlType == 50007
                        and 'ui-select-item' in n.CurrentClassName.split()
                        and n.CurrentName.strip()]
        options = [recover_inventory_title(n.CurrentName, self.child_texts(n))
                   for n in option_nodes]
        if '全部职位' not in options:
            raise ValueError('inventory_dropdown_not_opened')
        discovered = list(dict.fromkeys(value for value in options if value != '全部职位'))
        if not discovered:
            raise ValueError('inventory_dropdown_empty')
        # User-defined scope: the current visible options in the Recruitment
        # Data job selector are the daily jobs that may be mapped. Do not open
        # Job Management or infer additional statuses.
        jobs = []
        for title in discovered:
            closed = bool(re.search(r'[（(]关闭[)）]', title))
            jobs.append({
                'platform_id': '',
                'title': title,
                'status': 'inactive' if closed else 'active',
                'status_evidence': ('招聘数据岗位名称含“关闭”' if closed
                                    else '招聘数据右上角岗位下拉可见岗位'),
                'visibility_warning': '',
            })
        account = self.detect_account()
        selected = [n for n in option_nodes
                    if 'ui-select-item-selected' in n.CurrentClassName.split()]
        if len(selected) == 1:
            try:
                self.invoke(selected[0])
                time.sleep(.2)
            except Exception:
                pass
        return {'source': 'native_uia', 'account': account, 'complete': True, 'jobs': jobs,
                'daily_dropdown_count': len(discovered)}

    def job_companies(self, timeout=15):
        """Read company names from visible Job Management cards."""
        deadline = time.monotonic() + timeout
        last_error = None
        while True:
            try:
                root = self.bound()
                if '/web/chat/job/list' not in self.url(root):
                    self.named_action(root, '职位管理')
                    self.wait_url('/web/chat/job/list', timeout=3)
                cards = {}
                for node in self.all(root):
                    if (node.CurrentControlType != 50007
                            or 'job-item-container' not in node.CurrentClassName.split()
                            or node.CurrentIsOffscreen):
                        continue
                    parsed = parse_job_card_texts(self.child_texts(node))
                    if not parsed:
                        continue
                    previous = cards.get(parsed['title'])
                    if previous is None or (previous.get('status') != 'active'
                                            and parsed.get('status') == 'active'):
                        cards[parsed['title']] = parsed
                if cards:
                    return {'source': 'native_uia_job_management',
                            'complete': True, 'jobs': list(cards.values())}
            except Exception as exc:
                last_error = exc
            if time.monotonic() >= deadline:
                raise ValueError('job_management_cards_not_readable:' + str(last_error or ''))
            time.sleep(.3)

    def conversation_job_title(self, root):
        p = self.cfg['profile']
        try:
            return self.single_text(root, p['job_class'], 'job_title_not_unique')
        except ValueError as exc:
            if str(exc) != 'native_control_not_unique:' + p['job_class']:
                raise
            if self.nodes(root, p['job_class'], visible=True):
                raise
        scope = self.one(root, p['message_root_class'], visible=True)
        titles = set()
        for card in self.nodes(scope, 'message-card-top-title'):
            name = (card.CurrentName or '').strip()
            match = re.fullmatch(r'(?:(?:\d{4}年)?\d{1,2}月\d{1,2}日\s*)?沟通的职位\s*[-－—：:]\s*(.+)', name)
            if match:
                titles.add(match[1].strip())
        if len(titles) != 1:
            raise ValueError('job_title_not_unique')
        return titles.pop()

    def selected(self, root):
        p = self.cfg['profile']
        # The selected wrapper already exposes the active row. Reading every
        # sidebar row here made each full snapshot pay for the entire list.
        wrapper = self.visible_selected_wrapper(root)
        if wrapper is not None:
            fields = self.contact_fields(wrapper)
            header_name = self.single_text(root, p['name_class'], 'candidate_name_not_unique')
            header_job = self.conversation_job_title(root)
            if (fields['candidate_name'] == header_name
                    and fields['job_title'] == header_job):
                return wrapper
        rows = self.nodes(self.one(root, p['list_class'], visible=True), p['item_class'])
        header_name = self.single_text(root, p['name_class'], 'candidate_name_not_unique')
        header_job = self.conversation_job_title(root)
        selected = []
        for row in rows:
            try:
                fields = self.contact_fields(row)
            except ValueError:
                continue
            if fields['candidate_name'] == header_name and fields['job_title'] == header_job:
                selected.append(row)
        if len(selected) != 1:
            raise ValueError('selected_contact_not_unique')
        return selected[0]

    def identity(self, node, name=''):
        aid = node.CurrentAutomationId
        if aid:
            return 'automation:' + aid
        b = self.cfg['binding']
        return 'session:' + hash_value([
            b.get('hwnd'), b.get('pid'), b.get('birth'), b.get('chat_title'),
            self.cfg.get('account', ''),
            self.rid(node), name,
        ])[:32]

    def message_role(self, message):
        p = self.cfg['profile']
        direct = []
        child = self.walker.GetFirstChildElement(message)
        while child:
            direct.append(child.CurrentClassName)
            child = self.walker.GetNextSiblingElement(child)
        return classify_message(direct, p['incoming_classes'], p['outgoing_classes'],
                                p.get('system_classes', []))

    def message_body(self, message):
        boxes = self.nodes(message, self.cfg['profile']['message_text_class'])
        if len(boxes) != 1:
            return ''
        return '\n'.join(self.text_values(boxes[0], excluded=_MESSAGE_METADATA)).strip()

    def is_sticker_message(self, message):
        """True for an emoji/sticker bubble; file-like attachments stay human."""
        tokens = set()
        try:
            for node in self.all(message)[:80]:
                tokens.update((node.CurrentClassName or '').lower().split())
        except Exception:
            pass
        sticker_markers = ('emotion', 'sticker', 'emoji', 'face', 'smiley', 'expression')
        file_markers = ('file', 'resume', 'attachment', 'download', 'voice')
        if any(marker in token for token in tokens for marker in sticker_markers):
            return True
        if any(marker in token for token in tokens for marker in file_markers):
            return False
        try:
            values = [value for value in self.text_values(
                message, excluded=_MESSAGE_METADATA) if value.strip()]
        except Exception:
            values = []
        joined = ' '.join(values).strip()
        if not joined:
            return True
        return not re.search(r'[\u4e00-\u9fffA-Za-z0-9]', joined)

    @timed_method('uia.snapshot')
    def snapshot(self, allow_unmapped=False):
        root, p = self.bound(), self.cfg['profile']
        if self.conversation_closed(root):
            raise ValueError('conversation_closed')
        if not allow_unmapped and (not p.get('verified') or not p.get('stable_ids_verified')):
            raise ValueError('native_calibration_required')
        row = self.selected(root)
        fields = self.contact_fields(row)
        name = fields['candidate_name']
        header = self.single_text(root, p['name_class'], 'candidate_header_not_unique')
        if not name or name != header:
            raise ValueError('candidate_header_not_matched')
        title = self.conversation_job_title(root)
        project = self.cfg.get('job_aliases', {}).get(title)
        job_recruiting_active = False
        if project in self.cfg.get('allowed_jobs', []):
            from daily import current_mapping, resolve_job
            mapping = current_mapping(Path(self.cfg['state_dir']), self.cfg['account'])
            mapped_job = resolve_job(mapping, title) if mapping else None
            if not mapped_job or mapped_job['cloud_project'] != project:
                raise ValueError('daily_mapping_expired_or_changed')
            knowledge_position = mapped_job['cloud_position']
            job_recruiting_active = mapped_job.get('status') == 'active' and bool(mapped_job.get('status_evidence'))
            mapping_hash = hash_value(mapping)
        elif allow_unmapped:
            project = 'native-test'
            knowledge_position = ''
            mapping_hash = ''
        else:
            raise ValueError('job_not_mapped')
        scope = self.one(root, p['message_root_class'], visible=True)
        records = [(self.message_role(message), message)
                   for message in self.nodes(scope, p['message_class'])]
        first_system = next((index for index, (role, _) in enumerate(records) if role == 'system'), None)
        # The first native job card marks the start of this conversation. Earlier
        # text is account-operation chrome such as "沟通钥匙" consumption.
        dialogue = records[first_system + 1:] if first_system is not None else records
        messages = []
        non_text_last = False
        non_text_node = None
        non_text_role = ''
        exchange_request = False
        ignored_seen = False
        ignored_node = None
        for role, message in dialogue:
            if role == 'system':
                try:
                    for value in self.text_values(
                            message, excluded=_MESSAGE_METADATA):
                        if is_exchange_request_text(value):
                            exchange_request = True
                            break
                except Exception:
                    pass
                continue
            text = self.message_body(message)
            if text and is_recall_notice_text(text):
                ignored_seen = True
                ignored_node = message
                continue
            if role == 'unknown':
                if message.CurrentIsOffscreen:
                    continue
                if not text:
                    if self.is_sticker_message(message):
                        ignored_seen = True
                        ignored_node = message
                        continue
                    non_text_last = True
                    non_text_node = message
                    non_text_role = 'candidate'
                    continue
                raise ValueError('message_direction_unknown')
            if not text:
                if message.CurrentIsOffscreen:
                    continue
                if self.is_sticker_message(message):
                    ignored_seen = True
                    ignored_node = message
                    continue
                # A visible attachment still counts as the latest event.
                non_text_last = True
                non_text_node = message
                non_text_role = role
                continue
            if role == 'recruiter' and is_platform_notice_text(text):
                role = 'system'
            if role == 'system':
                continue
            record = {'id': self.identity(message, text), 'role': role, 'text': text, 'kind': 'text'}
            card_kind = contact_card_kind(text, role)
            if card_kind:
                record['contact_kind'] = card_kind
                if role == 'recruiter' and re.search(
                        r'复制|的手机号|的手机号码|的微信号|的微信|的简历', text):
                    record['platform'] = True
            messages.append(record)
            non_text_last = False
        if not messages:
            if ignored_seen and ignored_node is not None:
                messages = [{'id': self.identity(ignored_node, '[系统消息]'),
                             'role': 'system', 'text': '[系统消息]', 'kind': 'text'}]
            elif non_text_last and non_text_node is not None:
                messages = [{'id': self.identity(non_text_node, '[附件]'),
                             'role': non_text_role if non_text_role in
                             ('candidate', 'recruiter') else 'candidate',
                             'text': '[图片/附件]', 'kind': 'text'}]
            else:
                raise ValueError('no_readable_dialogue')
        contact_received = {}
        if messages and messages[-1].get('contact_kind'):
            last = messages[-1]
            contact_received = {'kind': last['contact_kind'],
                                'message_id': last['id'], 'text': last['text']}
        return {'conversation_id': self.contact_id(fields, row=row), 'candidate_name': name, 'job_id': project,
                'candidate_gender': self.candidate_gender(root),
                'job_recruiting_active': job_recruiting_active,
                'knowledge_position': knowledge_position, 'mapping_hash': mapping_hash,
                'job_title': title, 'messages': messages,
                'non_text_last': non_text_last,
                'exchange_request': exchange_request,
                'contact_received': contact_received,
                'draft': self.editor_text(self.one(root, p['editor_class'], visible=True)),
                'identity_verified': True, 'identity_scope': 'logical_name_job_and_runtime_messages',
                'complete': True}

    def candidate_gender(self, root):
        try:
            name = self.one(root, self.cfg['profile']['name_class'], visible=True)
            header = self.walker.GetParentElement(name)
            labels = {'男': 'male', '男性': 'male', '性别：男': 'male',
                      '女': 'female', '女性': 'female', '性别：女': 'female'}
            values = {labels[node.CurrentName.strip()] for node in self.all(header)
                      if not node.CurrentIsOffscreen and node.CurrentName.strip() in labels}
            return next(iter(values)) if len(values) == 1 else ''
        except Exception:
            return ''

    def contact_has_unread(self, row, fields):
        token = self.cfg['profile'].get('unread_class')
        return bool(fields['unread'] or (token and self.nodes(row, token)))

    def listing_records(self, visible_only=False):
        p = self.cfg['profile']
        last_error = None
        listing = None
        for _ in range(4):
            try:
                listing = self.one(self.bound(), p['list_class'], visible=True)
                break
            except ValueError as exc:
                last_error = exc
                if ('not_unique' not in str(exc)
                        and 'NULL COM' not in str(exc)):
                    raise
                time.sleep(.3)
        if listing is None:
            raise last_error
        records = []
        for row in self.nodes(listing, p['item_class'], visible=visible_only):
            try:
                fields = self.contact_fields(row)
            except ValueError:
                raise ValueError('inbox_row_not_readable')
            records.append({'fields': fields, 'unread': self.contact_has_unread(row, fields),
                            'runtime': self.rid(row),
                            'visible': not row.CurrentIsOffscreen})
        return records

    def inbox_counts(self):
        records = self.listing_records(visible_only=True)
        return {'visible_conversation_count': len(records),
                'visible_unread_conversation_count': sum(record['unread'] for record in records),
                'menu_unread_count': self.menu_unread_count()}

    def scan(self, deep=False, recover_unread=True):
        root, p = self.bound(), self.cfg['profile']
        if not p.get('verified'):
            raise ValueError('native_calibration_required')
        editors = self.nodes(root, p['editor_class'], visible=True)
        if recover_unread and len(editors) == 1 and self.editor_text(editors[0]):
            raise ValueError('human_draft_present')
        records = self.listing_records(visible_only=not recover_unread)
        ids, unread = [], []
        for record in records:
            fields = record['fields']
            cid = self.contact_id(fields, runtime=record['runtime'])
            ids.append(cid)
            if record['unread']:
                unread.append(cid)
        if recover_unread and not unread:
            badge = self.menu_unread_count(root)
            if badge:
                # The list may be scrolled below the red dots. Reset it to the
                # top, then filter to unread conversations if still unseen.
                try:
                    self.click_list_tab('全部')
                    time.sleep(.7)
                    records = self.listing_records()
                    ids, unread = [], []
                    for record in records:
                        fields = record['fields']
                        cid = self.contact_id(fields, runtime=record['runtime'])
                        ids.append(cid)
                        if record['unread']:
                            unread.append(cid)
                    if not unread:
                        self.click_list_tab('未读')
                        time.sleep(1.2)
                        try:
                            switched = self.listing_records()
                        except Exception:
                            switched = None
                        if switched:
                            records = switched
                            ids, unread = [], []
                            for record in records:
                                fields = record['fields']
                                cid = self.contact_id(fields, runtime=record['runtime'])
                                ids.append(cid)
                                unread.append(cid)
                        else:
                            self.click_list_tab('全部')
                            time.sleep(.8)
                except Exception:
                    pass
        if len(ids) != len(set(ids)):
            raise ValueError('contact_identity_collision')
        unread_set = set(unread)
        contacts = {
            cid: {key: record['fields'][key] for key in ('candidate_name', 'job_title')}
            for cid, record in zip(ids, records) if cid in unread_set
        }
        return {'complete': True, 'scan_scope': 'loaded_sidebar_window',
                'conversation_ids': ids, 'unread_ids': unread, 'unread_contacts': contacts,
                'loaded_conversation_count': len(ids),
                'visible_conversation_count': sum(record['visible'] for record in records),
                'visible_unread_conversation_count': sum(
                    record['visible'] and record['unread'] for record in records)}

    def menu_unread_count(self, root=None):
        root = root or self.bound()
        try:
            condition = self.uia.CreatePropertyCondition(30003, 50005)
            found = root.FindAll(4, condition)
            for index in range(found.Length):
                node = found.GetElement(index)
                if node.CurrentIsOffscreen:
                    continue
                match = re.fullmatch(
                    r'消息\s*(\d+)\+?', (node.CurrentName or '').strip())
                if match:
                    return int(match.group(1))
        except Exception:
            pass
        return 0

    def click_list_tab(self, label):
        root = self.bound()
        found = [n for n in self.all(root)
                 if not n.CurrentIsOffscreen
                 and (n.CurrentName or '').strip() == label]
        if not found:
            raise ValueError('list_tab_not_found:' + label)
        # The list sub-tabs sit below the top inbox tabs; pick the lowest.
        found.sort(key=lambda n: n.CurrentBoundingRectangle.top, reverse=True)
        return self.click_node_center(found[0])

    def read(self, cid, candidate_name=None, job_title=None, restore_all=False):
        root, p = self.bound(), self.cfg['profile']
        editors = self.nodes(root, p['editor_class'], visible=True)
        if len(editors) > 1:
            raise ValueError('editor_not_unique')
        if len(editors) == 1 and self.editor_text(editors[0]):
            raise ValueError('human_draft_present')
        if restore_all and any(self.text_values(node)[:1] == ['未读'] for node in
                               self.nodes(root, 'chat-label-item selected', visible=True)):
            self.click_list_tab('全部')
            time.sleep(.7)
            root = self.bound()
            editors = self.nodes(root, p['editor_class'], visible=True)
            if len(editors) > 1 or (editors and self.editor_text(editors[0])):
                raise ValueError('editor_not_unique' if len(editors) > 1 else 'human_draft_present')
        rows = self.nodes(self.one(root, p['list_class'], visible=True), p['item_class'])
        matches = []
        for row in rows:
            fields = self.contact_fields(row)
            if (self.contact_id(fields, row=row) == cid
                    or (candidate_name and job_title
                        and fields['candidate_name'] == candidate_name
                        and fields['job_title'] == job_title)):
                matches.append(row)
        if len(matches) != 1:
            raise ValueError('conversation_not_uniquely_available')
        selected = None
        if editors:
            try:
                selected = self.selected(root)
            except ValueError:
                selected = None
        if selected is None or self.rid(selected) != self.rid(matches[0]):
            self.invoke(matches[0])
            deadline = time.monotonic() + 5
            last_error = None
            while True:
                try:
                    result = self.snapshot()
                    if (result['conversation_id'] == cid
                            or (candidate_name and job_title
                                and result.get('candidate_name') == candidate_name
                                and result.get('job_title') == job_title)):
                        return result
                except ValueError as exc:
                    last_error = exc
                    if 'job_not_mapped' in str(exc) or 'conversation_closed' in str(exc):
                        raise
                if time.monotonic() >= deadline:
                    break
                time.sleep(.2)
            if last_error:
                raise ValueError('conversation_snapshot_failed:' + str(last_error))
            raise ValueError('conversation_not_opened')
        result = self.snapshot()
        if (result['conversation_id'] != cid
                and not (candidate_name and job_title
                         and result.get('candidate_name') == candidate_name
                         and result.get('job_title') == job_title)):
            raise ValueError('conversation_not_opened')
        return result

    def exact_class_elements(self, root, token):
        return root.FindAll(4, self.uia.CreatePropertyCondition(30012, token))

    def visible_selected_wrapper(self, root):
        wrappers = self.exact_class_elements(root, self.cfg['profile']['item_class'])
        selected = []
        for i in range(wrappers.Length):
            row = wrappers.GetElement(i)
            if row.CurrentIsOffscreen:
                continue
            child = self.walker.GetFirstChildElement(row)
            if child and {'geek-item', 'selected'}.issubset(child.CurrentClassName.split()):
                selected.append(row)
        return selected[0] if len(selected) == 1 else None

    @timed_method('uia.watch_current')
    def watch_current(self):
        root = self.bound()
        p = self.cfg['profile']
        row = self.visible_selected_wrapper(root)
        headers = self.exact_class_elements(root, p['name_class'])
        editors = self.exact_class_elements(root, p['editor_class'])
        messages = self.exact_class_elements(root, p['message_class'])
        if row is None or headers.Length != 1 or editors.Length != 1 or not messages.Length:
            return {'state': 'unavailable'}
        header, editor = headers.GetElement(0), editors.GetElement(0)
        if header.CurrentIsOffscreen or editor.CurrentIsOffscreen:
            return {'state': 'unavailable'}
        fields = self.contact_fields(row)
        if ''.join(self.text_values(header)) != fields['candidate_name']:
            return {'state': 'unavailable'}
        cid = self.contact_id(fields, row=row)
        last = messages.GetElement(messages.Length - 1)
        pane = self.walker.GetParentElement(last)
        if (not pane or 'conversation-message' not in pane.CurrentClassName.split()
                or self.rid(self.walker.GetLastChildElement(pane)) != self.rid(last)):
            return {'state': 'unavailable'}
        pane_id = self.rid(pane)
        tail = []
        for i in range(max(0, messages.Length - 4), messages.Length):
            message = messages.GetElement(i)
            if self.rid(self.walker.GetParentElement(message)) != pane_id:
                return {'state': 'unavailable'}
            # Include visible file/card/status text as well as normal message bodies.
            body = self.message_body(message) or ' '.join(self.text_values(message))
            tail.append((self.rid(message), self.message_role(message), body))
        fingerprint = hash_value((cid, pane_id, messages.Length, tail, self.editor_text(editor)))
        return {'state': 'watch', 'conversation_id': cid, 'fingerprint': fingerprint}

    @timed_method('uia.receipt_preview')
    def receipt_preview(self, before, text):
        """Return a receipt only for an exact, unambiguous tail append."""
        if not before['messages'] or before.get('non_text_last'):
            return None
        root = self.bound()
        p = self.cfg['profile']
        row = self.visible_selected_wrapper(root)
        if row is None:
            return None
        fields = self.contact_fields(row)
        if (self.contact_id(fields, row=row) != before['conversation_id']
                or fields['candidate_name'] != before.get('candidate_name')
                or fields['job_title'] != before.get('job_title')):
            return None
        headers = self.exact_class_elements(root, p['name_class'])
        editors = self.exact_class_elements(root, p['editor_class'])
        if headers.Length != 1 or editors.Length != 1:
            return None
        header, editor = headers.GetElement(0), editors.GetElement(0)
        if (header.CurrentIsOffscreen or editor.CurrentIsOffscreen
                or ''.join(self.text_values(header)) != before.get('candidate_name')
                or self.editor_text(editor).strip()):
            return None
        known_tail = before['messages'][-2:]
        nodes = self.exact_class_elements(root, p['message_class'])
        length = len(known_tail) + 1
        if nodes.Length < length:
            return None
        sample = [nodes.GetElement(i) for i in range(nodes.Length - length, nodes.Length)]
        pane = self.walker.GetParentElement(sample[-1])
        if (not pane or 'conversation-message' not in pane.CurrentClassName.split()
                or self.rid(self.walker.GetLastChildElement(pane)) != self.rid(sample[-1])):
            return None
        for node, expected in zip(sample, [*known_tail, {'role': 'recruiter', 'text': text}]):
            if self.rid(self.walker.GetParentElement(node)) != self.rid(pane):
                return None
            role, body = self.message_role(node), self.message_body(node)
            if (role != expected['role'] or not body
                    or not reply_text_matches(body, expected['text'])):
                return None
            message_id = self.identity(node, body)
            if 'id' in expected and expected['id'] != message_id:
                return None
        if sample[-1].CurrentIsOffscreen or any(m['id'] == message_id for m in before['messages']):
            return None
        return {'id': message_id, 'role': 'recruiter', 'text': body, 'kind': 'text'}

    def await_send_receipt(self, before, text):
        with timed_phase(getattr(self, 'cfg', {}), 'uia.verify_receipt') as event:
            return self._await_send_receipt(before, text, event)

    def _await_send_receipt(self, before, text, event):
        for _ in range(2):
            time.sleep(.25)
            try:
                sent = self.receipt_preview(before, text)
            except Exception:
                break
            if sent:
                event['route'] = 'tail'
                return sent, dict(before, messages=[*before['messages'], sent], draft='')
        event['route'] = 'full_snapshot'
        old_ids = {message['id'] for message in before['messages']}
        last_error = None
        for _ in range(8):
            time.sleep(.25)
            try:
                current = self.snapshot()
            except Exception as exc:
                last_error = exc
                continue
            if current['conversation_id'] != before['conversation_id'] and any(
                    current.get(key) != before.get(key) for key in ('candidate_name', 'job_title', 'job_id')):
                raise ValueError('conversation_changed_after_send')
            sent = [m for m in current['messages'] if m['id'] not in old_ids
                    and m['role'] == 'recruiter' and reply_text_matches(m['text'], text)]
            if len(sent) == 1 and not current['draft'].strip():
                return sent[0], current
        if last_error is not None:
            raise last_error
        raise ValueError('send_result_unknown')

    def quote_preview(self):
        root = self.bound()
        matches = self.exact_class_elements(root, 'quote-message-text')
        visible = []
        for i in range(matches.Length):
            node = matches.GetElement(i)
            if node.CurrentIsOffscreen:
                continue
            # Quoted message bubbles in the transcript use the same
            # quote-message-text class, but only a quote inside the editor is a
            # pending quote. Scoping to conversation-editor avoids treating a
            # visible quoted message as a human draft.
            parent = self.walker.GetParentElement(node)
            while parent is not None:
                classes = (parent.CurrentClassName or '').split()
                if 'conversation-editor' in classes:
                    visible.append(node)
                    break
                if 'conversation-message' in classes:
                    break
                parent = self.walker.GetParentElement(parent)
        if not visible:
            return None
        if len(visible) != 1:
            raise ValueError('human_quote_present')
        return ' '.join(self.text_values(visible[0])).strip()

    def clear_verified_quote(self, expected_text):
        if self.quote_preview() != expected_text:
            return
        controls = self.exact_class_elements(self.bound(), 'iboss-close quote-message-close')
        if controls.Length == 1 and not controls.GetElement(0).CurrentIsOffscreen:
            self.click_node_center(controls.GetElement(0))

    @timed_method('uia.quote')
    def prepare_quote(self, snapshot, message_id):
        if self.quote_preview() is not None:
            raise ValueError('human_quote_present')
        target = next((m for m in snapshot['messages']
                       if m['id'] == message_id and m['role'] == 'candidate'), None)
        if target is None or foreground_hwnd() != int(self.cfg['binding']['hwnd']):
            return None
        p = self.cfg['profile']
        messages = self.exact_class_elements(self.bound(), p['message_class'])
        matches = []
        for i in range(messages.Length):
            node = messages.GetElement(i)
            if node.CurrentIsOffscreen or self.identity(node, target['text']) != message_id:
                continue
            if self.message_role(node) == 'candidate' and self.message_body(node) == target['text']:
                matches.append(node)
        if len(matches) != 1:
            return None
        boxes = self.exact_class_elements(matches[0], p['message_text_class'])
        if boxes.Length != 1:
            return None
        rect = boxes.GetElement(0).CurrentBoundingRectangle
        if rect.right <= rect.left or rect.bottom <= rect.top:
            return None
        if foreground_hwnd() != int(self.cfg['binding']['hwnd']):
            return None
        click_screen_point((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2, right=True)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            time.sleep(.1)
            labels = []
            for item in self.all(self.bound()):
                if item.CurrentIsOffscreen or (item.CurrentName or '').strip() != '引用':
                    continue
                parent = self.walker.GetParentElement(item)
                menu = self.walker.GetParentElement(parent) if parent else None
                if parent and 'panel-list' in parent.CurrentClassName.split() and menu and (
                        'context-menu' in menu.CurrentClassName.split()):
                    labels.append(item)
            if len(labels) == 1:
                self.click_node_center(labels[0])
                break
        else:
            _send_keyboard_records([_keyboard_record(0x1B), _keyboard_record(0x1B, flags=2)])
            if self.quote_preview() is not None:
                raise ValueError('quote_preview_unverified')
            return None
        expected = ' '.join(target['text'].split())
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            time.sleep(.1)
            preview = self.quote_preview()
            if preview is not None:
                if ' '.join(preview.split()) != expected:
                    raise ValueError('quote_preview_unverified')
                return preview
        raise ValueError('quote_preview_unverified')

    def send(self, expected, text):
        from engine import Store
        p = self.cfg['profile']
        if not p.get('send_verified') and not p.get('first_send_verification_required'):
            raise ValueError('native_send_not_verified')
        before = self.snapshot()
        if Store.version(before) != Store.version(expected) or before['draft'].strip():
            raise ValueError('pre_send_context_changed')
        if self.quote_preview() is not None:
            raise ValueError('human_quote_present')
        self.type_editor_text(text)
        fresh = self.snapshot()
        comparison = dict(fresh, draft='')
        if (Store.version(comparison) != Store.version(expected) or fresh['draft'] != text
                or self.quote_preview() is not None):
            self.abort_before_submit(fresh, expected, text, prior_submit=False)
        send_token = p.get('send_class') or p.get('send_name') or ''
        send_nodes = self.nodes(self.bound(), send_token, visible=True)
        if len(send_nodes) != 1 or not send_nodes[0].CurrentIsEnabled:
            raise ValueError('send_control_not_unique')
        with timed_phase(self.cfg, 'uia.submit'):
            self.invoke(send_nodes[0])
        sent, _ = self.await_send_receipt(fresh, text)
        return {'state': 'sent', 'conversation_id': expected['conversation_id'],
                'job_id': expected['job_id'], 'message_id': sent['id'], 'text': text,
                'selection_cleared': False, 'selection_kept': True}

    def clear_selection(self):
        try:
            root = self.bound()
            selected = []
            for node in self.all(root):
                if 'chat-label-item' not in node.CurrentClassName.split():
                    continue
                if 'selected' not in node.CurrentClassName.split() or node.CurrentIsOffscreen:
                    continue
                values = self.text_values(node)
                if values and values[0] == '全部':
                    selected.append(node)
            if not selected:
                return {'state': 'already_cleared'}
            if len(selected) != 1:
                return {'state': 'selection_tab_not_unique'}
            self.invoke(selected[0])
        except Exception as exc:
            # A confirmed sent message must not become "unknown" only because
            # the list refresh invalidated a UIA object during cleanup.
            return {'state': 'selection_clear_unconfirmed',
                    'error': str(exc) or type(exc).__name__}
        time.sleep(.8)
        try:
            editors = self.nodes(self.bound(), self.cfg['profile']['editor_class'], visible=True)
            return {'state': 'cleared' if not editors else 'selection_clear_unconfirmed'}
        except Exception as exc:
            return {'state': 'selection_clear_unconfirmed',
                    'error': str(exc) or type(exc).__name__}

    def send_segments(self, expected, segments, quote_id=None):
        from engine import Store
        p = self.cfg['profile']
        if not p.get('send_verified') and not p.get('first_send_verification_required'):
            raise ValueError('send_not_calibrated')
        if (not isinstance(segments, list) or not 1 <= len(segments) <= 3
                or any(not isinstance(x, str) or not x.strip() for x in segments)):
            raise ValueError('reply_segments_invalid')
        segments = [x.strip().rstrip('。').strip() for x in segments]
        if any(not x or len(x) > 300 for x in segments):
            raise ValueError('reply_segments_invalid')
        before = self.snapshot()
        if Store.version(before) != Store.version(expected) or before['draft'].strip():
            raise ValueError('pre_send_context_changed')
        current = expected
        message_ids = []
        texts = []
        for index, text in enumerate(segments):
            quote = self.prepare_quote(current, quote_id) if index == 0 and quote_id else None
            if quote is None and self.quote_preview() is not None:
                if message_ids:
                    raise ValueError('context_changed_between_reply_segments')
                raise ValueError('human_quote_present')
            self.type_editor_text(text)
            typed = self.snapshot()
            comparison = dict(typed, draft='')
            same_thread = (
                comparison.get('candidate_name') == current.get('candidate_name')
                and comparison.get('job_title') == current.get('job_title')
                and comparison.get('job_id') == current.get('job_id'))
            if (not same_thread or Store.version(dict(comparison, conversation_id=current['conversation_id'])) != Store.version(current)
                    or typed['draft'] != text or self.quote_preview() != quote):
                if same_thread and typed['conversation_id'] == current['conversation_id'] and quote is not None:
                    self.clear_verified_quote(quote)
                self.abort_before_submit(typed, current, text, prior_submit=bool(message_ids))
            send_token = p.get('send_class') or p.get('send_name') or ''
            send_nodes = self.nodes(self.bound(), send_token, visible=True)
            if len(send_nodes) != 1 or not send_nodes[0].CurrentIsEnabled:
                raise ValueError('send_control_not_unique')
            with timed_phase(self.cfg, 'uia.submit', segment=index + 1):
                self.invoke_submit(send_nodes[0])
            sent, last_snapshot = self.await_send_receipt(typed, text)
            message_ids.append(sent['id'])
            texts.append(text)
            if index + 1 < len(segments):
                self.verify_batch_continuation(current, last_snapshot, [sent['id']])
            current = dict(last_snapshot, draft='')
            time.sleep(random.uniform(.35, .8))
        return {
            'state': 'sent',
            'conversation_id': expected['conversation_id'],
            'job_id': expected['job_id'],
            'message_id': message_ids[0],
            'message_ids': message_ids,
            'texts': texts,
            'text': ' '.join(texts),
            'selection_cleared': False,
            'selection_kept': True,
        }

    def test_send(self, expected_name, text):
        from engine import Store
        if not self.cfg['profile'].get('draft_verified'):
            raise ValueError('native_draft_not_verified')
        before = self.snapshot(allow_unmapped=True)
        if before['candidate_name'] != expected_name:
            raise ValueError('test_conversation_not_matched')
        if before['draft']:
            raise ValueError('human_draft_present')
        time.sleep(random.uniform(.8, 1.5))
        self.type_editor_text(text)
        time.sleep(random.uniform(.8, 1.6))
        fresh = self.snapshot(allow_unmapped=True)
        comparison = dict(fresh, draft='')
        if Store.version(comparison) != Store.version(before) or fresh['draft'] != text:
            raise ValueError('context_changed_before_test_send')
        send_nodes = self.nodes(self.bound(), self.cfg['profile']['send_class'], visible=True)
        if len(send_nodes) != 1 or not send_nodes[0].CurrentIsEnabled:
            raise ValueError('send_control_not_unique')
        self.invoke(send_nodes[0])
        old_ids = {message['id'] for message in before['messages']}
        for _ in range(20):
            time.sleep(.25)
            current = self.snapshot(allow_unmapped=True)
            sent = [message for message in current['messages']
                    if message['id'] not in old_ids and message['role'] == 'recruiter'
                    and message['text'] == text]
            if len(sent) == 1 and not current['draft']:
                return {'state': 'test_sent', 'conversation_id': current['conversation_id'],
                        'message_id': sent[0]['id'], 'text': text,
                        'selection_cleared': False, 'selection_kept': True}
        raise ValueError('send_result_unknown')

    def open_read_calibration_chat(self):
        p = self.cfg['profile']
        root = self.bound()
        editors = self.nodes(root, p['editor_class'], visible=True)
        if len(editors) > 1:
            raise ValueError('editor_not_unique')
        if editors and self.editor_text(editors[0]):
            raise ValueError('human_draft_present')
        listing = self.one(root, p['list_class'], visible=True)
        for row in self.nodes(listing, p['item_class'], visible=True):
            try:
                fields = self.contact_fields(row)
            except ValueError:
                continue
            if self.contact_has_unread(row, fields) or is_closed_conversation_text(fields['preview']):
                continue
            conversation_id = self.contact_id(fields, row=row)
            self.invoke(row)
            return conversation_id
        raise ValueError('draft_test_no_read_conversation')

    def draft_test(self, text, clear=True):
        conversation_id = self.open_read_calibration_chat()

        def verify_target(editor=None):
            root = self.bound()
            row = self.selected(root)
            fields = self.contact_fields(row)
            if (self.contact_id(fields, row=row) != conversation_id
                    or self.contact_has_unread(row, fields) or self.conversation_closed(root)):
                raise ValueError('draft_test_conversation_changed')
            if editor is not None:
                current = self.one(root, self.cfg['profile']['editor_class'], visible=True)
                if self.rid(editor) != self.rid(current):
                    raise ValueError('draft_test_editor_changed')

        deadline = time.monotonic() + 8
        while True:
            try:
                self.wait_messages_ready(timeout=.5)
                verify_target()
                break
            except ValueError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.15)
        editor = self.type_editor_text(text, before_write=verify_target)
        if self.editor_text(editor) != text:
            raise ValueError('draft_result_not_verified')
        result = {'state': 'draft_verified', 'length': len(text), 'cleared': False}
        if clear:
            self.clear_editor(text, before_clear=verify_target)
            result.update(state='draft_verified_and_cleared', cleared=True)
        return result

    def draft_text(self):
        """Read the editor without treating its content as a takeover latch."""
        return {'state': 'draft', 'text': self.editor_text()}

    def abort_before_submit(self, fresh, expected, text, prior_submit):
        same_thread = all(fresh.get(key) == expected.get(key) for key in
                          ('conversation_id', 'candidate_name', 'job_title', 'job_id'))
        if same_thread and fresh.get('draft') == text:
            try:
                self.clear_draft(text)
            except Exception:
                pass
        # Before the first invocation the platform cannot have sent this batch.
        reason = 'context_changed_during_typing' if prior_submit else 'pre_send_context_changed'
        raise ValueError(reason)

    def send_many(self, expected, groups, quote_ids=None):
        """Send several reply groups to the same conversation in order."""
        if (not isinstance(groups, list) or not groups
                or any(not isinstance(group, list) or not 1 <= len(group) <= 3 for group in groups)
                or (quote_ids is not None and (not isinstance(quote_ids, list)
                                               or len(quote_ids) != len(groups)))):
            raise ValueError('reply_groups_invalid')
        current = expected
        message_ids = []
        texts = []
        for index, group in enumerate(groups):
            try:
                if quote_ids and quote_ids[index]:
                    receipt = self.send_segments(current, group, quote_id=quote_ids[index])
                else:
                    receipt = self.send_segments(current, group)
            except ValueError as exc:
                if index and str(exc) in ('pre_send_context_changed', 'human_quote_present', 'quote_preview_unverified'):
                    raise ValueError('context_changed_between_reply_segments') from exc
                raise
            message_ids.extend(receipt.get('message_ids') or [])
            texts.extend(receipt.get('texts') or [])
            if index + 1 < len(groups):
                latest = self.snapshot()
                self.verify_batch_continuation(current, latest, receipt['message_ids'])
                current = latest
        return {
            'state': 'sent',
            'conversation_id': expected['conversation_id'],
            'job_id': expected['job_id'],
            'message_ids': message_ids,
            'texts': texts,
            'message_id': message_ids[0] if message_ids else '',
            'text': ' '.join(texts),
        }

    @staticmethod
    def verify_batch_continuation(before, after, receipt_ids):
        from engine import Store
        receipts = set(receipt_ids)
        original = [message for message in after['messages'] if message['id'] not in receipts]
        same_thread = all(after.get(key) == before.get(key) for key in ('candidate_name', 'job_title', 'job_id'))
        if (not same_thread or len(after['messages']) - len(original) != len(receipts)
                or Store.version(dict(after, messages=original, conversation_id=before['conversation_id'])) != Store.version(before)):
            raise ValueError('context_changed_between_reply_segments')

    def click_exchange(self, kind):
        labels = {'wechat': '换微信', 'phone': '换电话', 'resume': '求简历'}
        label = labels.get(kind)
        if not label:
            raise ValueError('exchange_kind_invalid')
        return self.click_toolbar(label)

    def exchange_target(self, kind):
        labels = {'wechat': '换微信', 'phone': '换电话', 'resume': '求简历'}
        label = labels.get(kind)
        if not label:
            raise ValueError('exchange_kind_invalid')
        node = self.find_toolbar(label)
        rect = node.CurrentBoundingRectangle
        return {
            'state': 'target', 'label': label,
            'enabled': bool(node.CurrentIsEnabled),
            'rect': [rect.left, rect.top, rect.right, rect.bottom],
            'foreground': foreground_hwnd() == int(self.cfg['binding']['hwnd']),
        }

    def accept_exchange_request(self):
        """Accept a candidate-initiated WeChat/phone/resume exchange."""
        root = self.bound()
        if self.conversation_closed(root):
            return {'state': 'closed'}
        def collect(root):
            bars = {}
            for node in self.all(root):
                try:
                    if node.CurrentIsOffscreen:
                        continue
                    name = (node.CurrentName or '').strip()
                    control = node.CurrentControlType
                    label = control == 50020 and is_exchange_request_text(name)
                    button = (control in (50000, 50005)
                              and name in ('同意', '接受', '同意交换', '确认交换'))
                    if not (label or button):
                        continue
                    parent = node
                    for _ in range(4):
                        parent = self.walker.GetParentElement(parent)
                        if not parent:
                            break
                        if 'notice-list' in parent.CurrentClassName.split():
                            labels, buttons = bars.setdefault(self.rid(parent), ([], []))
                            if label:
                                labels.append(name)
                            else:
                                buttons.append(node)
                            break
                except Exception:
                    continue
            return [(labels[0], buttons[0] if len(buttons) == 1 else None)
                    for labels, buttons in bars.values() if labels]

        requests = collect(root)
        if not requests:
            return {'state': 'none'}
        target_name, node = requests[0]
        if node is None:
            return {'state': 'request_without_button'}
        same_request_count = sum(name == target_name for name, _ in requests)
        kind = next((label for label, token in (
            ('换微信', '微信'), ('换电话', '电话'), ('换电话', '手机'),
            ('求简历', '简历')) if token in target_name), None)
        invoke = self.pattern(node, 10000, U.IUIAutomationInvokePattern)
        if invoke:
            invoke.Invoke()
            route = 'uia_invoke'
        else:
            route = self.invoke_with_parents(node)
        confirm_route = self.confirm_exchange_dialog(kind) if kind else None
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            time.sleep(.15)
            requests = collect(self.bound())
            if sum(name == target_name for name, _ in requests) < same_request_count:
                state = 'accepted_more_pending' if requests else 'accepted'
                return {'state': state, 'route': route, 'confirm_route': confirm_route}
        return {'state': 'unconfirmed', 'route': route, 'confirm_route': confirm_route}

    def conversation_closed(self, root):
        return any(
            node.CurrentControlType == 50020 and not node.CurrentIsOffscreen
            and is_closed_conversation_text(node.CurrentName)
            for node in self.all(root))

    def clear_draft(self, expected):
        """Clear only the exact text that the caller already verified."""
        text = self.editor_text()
        if text != expected:
            raise ValueError('draft_changed_refusing_to_clear')
        if text:
            self.clear_editor(text)
        return {'state': 'cleared', 'text': expected}


def main(request):
    bridge = Bridge(request['config'])
    action = request['action']
    if action == 'bind':
        return bridge.bind(request['window'], request['chat_title'])
    if action == 'auto_bind':
        return bridge.auto_bind()
    if action == 'open_boss':
        return bridge.open_boss()
    if action in ('inspect', 'probe'):
        return bridge.inspect(request.get('filter') or 'chat|message|editor|job|select|position|name')
    if action == 'prepare_messages':
        root = bridge.bound()
        target = 'https://www.zhipin.com/web/chat/index'
        if bridge.url(root).split('?')[0].rstrip('/') != target:
            menu = bridge.one(root, 'menu-chat')
            candidates = [n for n in bridge.all(menu) if n.CurrentControlType == 50005 and
                          not n.CurrentIsOffscreen]
            if len(candidates) != 1:
                raise ValueError('message_page_entry_not_unique')
            bridge.invoke(candidates[0])
            time.sleep(.7)
        bridge.wait_url('/web/chat/index')
        bridge.one(bridge.bound(), bridge.cfg['profile']['list_class'], visible=True)
        return {'state': 'messages_ready'}
    if action == 'watch_current':
        return bridge.watch_current()
    if action == 'read_current':
        try:
            return {'state': 'snapshot', 'snapshot': bridge.snapshot()}
        except ValueError as exc:
            message = str(exc)
            if message == 'conversation_closed':
                root = bridge.bound()
                try:
                    row = bridge.selected(root)
                    fields = bridge.contact_fields(row)
                    return {'state': 'closed',
                            'conversation_id': bridge.contact_id(fields, row=row)}
                except ValueError:
                    return {'state': 'closed'}
            if 'job_not_mapped' in message:
                return {'state': 'unmapped'}
            if message in (
                    'selected_contact_not_unique', 'candidate_name_not_unique',
                    'job_title_not_unique', 'candidate_header_not_matched',
                    'candidate_header_not_unique', 'job_header_not_unique',
                    'message_root_not_unique', 'no_readable_dialogue') or (
                    message.startswith('native_control_not_unique:')):
                return {'state': 'none'}
            raise
    if action == 'scan':
        return bridge.scan(bool(request.get('deep')), recover_unread=request.get('recover_unread', True))
    if action == 'inbox_counts':
        return bridge.inbox_counts()
    if action == 'inventory':
        return bridge.inventory()
    if action == 'read':
        return {'snapshot': bridge.read(
            request['conversation_id'],
            candidate_name=request.get('candidate_name'),
            job_title=request.get('job_title'),
            restore_all=bool(request.get('restore_all')))}
    if action == 'send':
        return bridge.send(request['expected'], request['text'])
    if action == 'send_segments':
        return bridge.send_segments(request['expected'], request['segments'])
    if action == 'send_many':
        return bridge.send_many(request['expected'], request['groups'], request.get('quote_ids'))
    if action == 'click_exchange':
        return bridge.click_exchange(request['kind'])
    if action == 'exchange_target':
        return bridge.exchange_target(request['kind'])
    if action == 'accept_exchange_request':
        return bridge.accept_exchange_request()
    if action == 'test_send':
        return bridge.test_send(request['expected_name'], request['text'])
    if action == 'clear_selection':
        return bridge.clear_selection()
    if action == 'draft_test':
        return bridge.draft_test(request['text'], request.get('clear', True))
    if action == 'draft_text':
        return bridge.draft_text()
    if action == 'clear_draft':
        return bridge.clear_draft(request.get('text') or '')
    raise ValueError('unknown_native_action')


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    try:
        request = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8-sig'))
        request_context.set(request.get('trace_request_id') or '')
        print(json.dumps(main(request), ensure_ascii=False))
    except Exception as exc:
        error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(json.dumps({'error': error}, ensure_ascii=False))
        sys.exit(1)
