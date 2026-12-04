from __future__ import annotations

import re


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


def split_reply_text(text):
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
    return cleaned
