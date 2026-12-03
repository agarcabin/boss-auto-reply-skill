"""Opt-in, metadata-only timings for one bound Codex chat."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
from pathlib import Path
import hashlib
import math
import statistics
import json
import os
import time

request_context = ContextVar('performance_request_context', default='')
SCOPE_KEYS = ('hwnd', 'pid', 'birth', 'chat_title')
MAX_BYTES = 20 * 1024 * 1024


def binding_scope(binding):
    if not isinstance(binding, dict) or not all(binding.get(key) for key in SCOPE_KEYS):
        return {}
    return {key: binding[key] for key in SCOPE_KEYS}


def log_path(cfg):
    if not isinstance(cfg, dict):
        return None
    scope = binding_scope(cfg.get('binding') or {})
    if not scope or cfg.get('performance_log_scope') != scope or not cfg.get('state_dir'):
        return None
    digest = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()[:16]
    return Path(cfg['state_dir']) / 'performance' / f'{digest}.jsonl'


def emit(cfg, phase, started=None, **fields):
    path = log_path(cfg)
    if path is None:
        return
    event = dict(time=datetime.now().astimezone().isoformat(timespec='milliseconds'),
                 phase=phase, pid=os.getpid(), **fields)
    request_id = request_context.get()
    if request_id:
        event['request_id'] = request_id
    if started is not None:
        event['duration_ms'] = round((time.perf_counter() - started) * 1000, 2)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size >= MAX_BYTES:
            return
        line = (json.dumps(event, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_BINARY', 0), 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass


@contextmanager
def timed_phase(cfg, phase, **fields):
    if log_path(cfg) is None:
        yield fields
        return
    started = time.perf_counter()
    try:
        yield fields
    except Exception as exc:
        emit(cfg, phase, started, outcome='error', error_type=type(exc).__name__, **fields)
        raise
    else:
        emit(cfg, phase, started, outcome='ok', **fields)


def timed_method(phase):
    def wrap(method):
        @wraps(method)
        def call(self, *args, **kwargs):
            with timed_phase(getattr(self, 'cfg', {}), phase) as event:
                result = method(self, *args, **kwargs)
                if isinstance(result, dict) and result.get('state') in ('sent', 'snapshot', 'none', 'accepted'):
                    event['result'] = result['state']
                return result
        return call
    return wrap


def summarize(cfg, limit=250):
    path = log_path(cfg)
    summary = {'enabled': path is not None, 'sampled_events': 0, 'phases': []}
    if path is None or not path.is_file():
        return summary
    limit = max(1, min(int(limit), 1000))
    try:
        with path.open('rb') as f:
            size = f.seek(0, os.SEEK_END)
            start = max(0, size - 512 * 1024)
            f.seek(start)
            if start:
                f.readline()
            lines = f.read(512 * 1024).splitlines()[-limit:]
    except OSError:
        return summary
    groups = {}
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict):
            continue
        duration = event.get('duration_ms')
        if type(duration) not in (int, float) or not math.isfinite(duration):
            continue
        phase = ':'.join(str(event[key]) for key in ('phase', 'action', 'route') if event.get(key))
        entry = groups.setdefault(phase, {'durations': [], 'errors': 0})
        entry['durations'].append(duration)
        entry['errors'] += int(event.get('outcome') == 'error')
        entry['latest_at'] = event.get('time')
        summary['sampled_events'] += 1
    for phase, entry in sorted(groups.items()):
        values = sorted(entry['durations'])
        summary['phases'].append(dict(phase=phase, count=len(values), errors=entry['errors'],
                                      p50_ms=round(statistics.median(values), 2),
                                      p95_ms=values[math.ceil(.95 * len(values)) - 1],
                                      latest_at=entry['latest_at']))
    return summary
