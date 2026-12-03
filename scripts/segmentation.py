from __future__ import annotations

import re


MAX_REPLY_SEGMENTS = 3


def _split_at_second_comma(sentence):
    parts = []
    start = 0
    comma_count = 0
    for match in re.finditer(r'[，,]', sentence):
        comma_count += 1
        if comma_count != 2:
            continue
        part = sentence[start:match.start()].strip().strip('，, ')
        if part:
            parts.append(part)
        start = match.end()
        comma_count = 0
    tail = sentence[start:].strip().strip('，, ')
    if tail:
        parts.append(tail)
    return parts


def _pack(parts, limit):
    parts = list(parts)
    while len(parts) > limit:
        index = min(
            range(len(parts) - 1),
            key=lambda position: len(parts[position]) + len(parts[position + 1]))
        parts[index:index + 2] = [parts[index] + '，' + parts[index + 1]]
    return parts


def split_reply_text(text, limit=MAX_REPLY_SEGMENTS):
    """Split replies without retaining sentence punctuation.

    Periods, question marks and line breaks separate messages. Semicolons are
    rendered as commas, and the second comma inside a sentence starts a new
    message. The delimiter itself is not sent.
    """
    normalized = re.sub(r'[；;]', '，', str(text or ''))
    normalized = re.sub(r'[，,]', '，', normalized)
    parts = []
    for sentence in re.split(r'[。？！?!\r\n]+', normalized):
        sentence = sentence.strip()
        if sentence:
            parts.extend(_split_at_second_comma(sentence))
    cleaned = []
    for part in parts:
        part = part.strip().strip('，, ').rstrip('。？！?!；;，, ')
        if part:
            cleaned.append(part)
    if not cleaned:
        return []
    return _pack(cleaned, max(1, int(limit)))
