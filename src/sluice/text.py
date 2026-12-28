"""Text matching: did a trusted source name exactly this destination?"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import unquote, urlsplit

# A value vouched for by a longer text must stand alone in it. Without this check,
# a task that mentions "https://good.example/page" would also vouch for "example/page".
_WORD = r"[\w@/\\:%+\-]"
_MIN_VOUCH = 3


def leaves(value: Any) -> Iterator[str]:
    """Every scalar inside a JSON value, as text. Object keys count too."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from leaves(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from leaves(item)
    elif value is not None and not isinstance(value, bool):
        yield str(value)


def normalise(text: str) -> str:
    return " ".join(text.casefold().split())


def mentions(haystack: str, value: str) -> bool:
    """True if `value` appears in `haystack` as a whole item. Both must be normalised."""
    if len(value) < _MIN_VOUCH or value not in haystack:  # the second one is only for speed
        return False
    # A dot may end a sentence after the value, but "a.com" must not match in "a.com.evil.io".
    pattern = rf"(?<!{_WORD})(?<!\w\.){re.escape(value)}(?!{_WORD})(?!\.\w)"
    return re.search(pattern, haystack) is not None


def target_allowed(value: str, pattern: str) -> bool:
    """Match a destination against one allow-list entry.

    `*` never crosses a separator, so "*@corp.example" cannot match a list of
    addresses, and URL entries compare scheme and host before looking at the path.
    """
    value, pattern = value.strip().casefold(), pattern.casefold()
    if "://" in pattern:
        return _url_allowed(value, pattern)
    regex = re.escape(pattern).replace(r"\*", r"[^\s,;<>@/\\]*")
    return re.fullmatch(regex, value) is not None


def _url_allowed(value: str, pattern: str) -> bool:
    # Browsers and URL parsers disagree about these characters, so refuse them outright.
    if "\\" in value or re.search(r"\s", value):
        return False
    try:
        url, allowed = urlsplit(value), urlsplit(pattern)
        if url.scheme != allowed.scheme or "@" in url.netloc or url.port != allowed.port:
            return False
    except ValueError:
        return False
    host, wanted = url.hostname or "", allowed.hostname or ""
    if wanted.startswith("*."):
        if not host.endswith(wanted[1:]):
            return False
    elif host != wanted:
        return False
    path = url.path or "/"
    if ".." in unquote(path):
        return False
    if allowed.path in ("", "/"):
        return path == "/" and not url.query
    if allowed.path.endswith("*"):
        return path.startswith(allowed.path[:-1])
    return path == allowed.path and not url.query


def printable(text: str) -> str:
    """An attacker may have written this. Control codes could redraw what a person sees."""
    return "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in text)
