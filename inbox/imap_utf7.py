"""IMAP "modified UTF-7" (RFC 3501, section 5.1.3) used for mailbox names such as "Odeslan&AOE-".

Python's built-in utf-7 codec differs ('&' instead of '+', ',' instead of '/'), so it is implemented here.
"""
import base64
import re

_ENCODED = re.compile(r'&([^-]*)-')


def encode(text):
    result, pending = [], []

    def flush():
        if pending:
            data = base64.b64encode(''.join(pending).encode('utf-16-be')).decode('ascii')
            result.append('&' + data.rstrip('=').replace('/', ',') + '-')
            pending.clear()

    for char in text:
        if 0x20 <= ord(char) <= 0x7e:
            flush()
            result.append('&-' if char == '&' else char)
        else:
            pending.append(char)
    flush()
    return ''.join(result)


def decode(text):
    def replace(match):
        data = match.group(1)
        if not data:
            return '&'
        data = data.replace(',', '/')
        try:
            return base64.b64decode(data + '=' * (-len(data) % 4)).decode('utf-16-be')
        except (ValueError, UnicodeDecodeError):
            return match.group(0)

    return _ENCODED.sub(replace, text)
