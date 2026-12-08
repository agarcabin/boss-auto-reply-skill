"""Shared fallback catalog and account-specific selections."""
import json
import os
from pathlib import Path
import re
import tempfile


def fallback_key(text):
    return re.sub(r'[\s，,。！!？?；;～~]+', '', str(text or ''))


def unique_lines(lines):
    if not isinstance(lines, (list, tuple)):
        return []
    seen = set()
    result = []
    for raw in lines:
        if not isinstance(raw, str):
            continue
        line = raw.strip()
        key = fallback_key(line)
        if key and key not in seen and len(line) <= 120 and not re.search(r'[\r\n\0]', line):
            seen.add(key)
            result.append(line)
    return result


def local_lines(config, shared, defaults):
    lines = config.get('fallback_local_replies')
    if lines is None:
        lines = unique_lines(config.get('fallback_replies'))
        if lines == list(defaults):
            return []
    shared_keys = {fallback_key(text) for text in shared}
    return [text for text in unique_lines(lines) if fallback_key(text) not in shared_keys]


def parse_shared(data):
    replies = data.get('replies') if isinstance(data, dict) else None
    clean = unique_lines(replies)
    if not isinstance(replies, list) or len(replies) > 100 or clean != replies:
        raise ValueError('cloud_fallback_catalog_invalid')
    return clean


def read_cache(path):
    if not path:
        return None
    try:
        return parse_shared(json.loads(path.read_text(encoding='utf-8')))
    except (OSError, ValueError):
        return None


def write_cache(path, replies):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
        json.dump({'replies': replies}, file, ensure_ascii=False)
        temporary = Path(file.name)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
