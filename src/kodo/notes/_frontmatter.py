"""Write and read the frontmatter of a note file (doc/NOTES.md §4.1).

Kōdo writes every value as a JSON string, which is also valid YAML, so a colon,
a ``#`` or a quote in a value means the same to Kōdo, to a person's editor and
to other tools. The reader also accepts what a person would type by hand:
unquoted values, single quotes, and a keyword list on one line.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

__all__ = [
    "HEADER_MAX_BYTES",
    "body_after_frontmatter",
    "is_valid_key",
    "parse_frontmatter",
    "render_frontmatter",
]

#: How much of a file is read when looking for the closing ``---``.
HEADER_MAX_BYTES = 8 * 1024

_BOM = b"\xef\xbb\xbf"
_FENCE = b"---"

_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)[ \t]*:(.*)$")
_ITEM_RE = re.compile(r"^[ \t]*-(?:[ \t]+(.*))?$")
_SINGLE_QUOTED_RE = re.compile(r"'((?:[^']|'')*)'[ \t]*(?:#.*)?")
# One entry of a list written on one line, quoted either way or bare.
_FLOW_ITEM_RE = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:[^']|'')*'|[^,]+")

_JSON = json.JSONDecoder(strict=False)


def is_valid_key(key: str) -> bool:
    """Whether *key* can be written as a frontmatter key and read back."""
    return re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key) is not None


def render_frontmatter(fields: Mapping[str, str | Sequence[str]]) -> str:
    """Render *fields* as a frontmatter block, both ``---`` lines included.

    Args:
        fields: Key to value, in the order to write them. A sequence is written
            as a list, one entry per line.

    Returns:
        str: The block, ending in a newline.
    """
    lines = ["---"]
    for key, value in fields.items():
        if isinstance(value, str):
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
        else:
            lines.append(f"{key}:")
            lines += [f"  - {json.dumps(item, ensure_ascii=False)}" for item in value]
    lines.append("---")
    return "\n".join(lines) + "\n"


def parse_frontmatter(data: bytes) -> dict[str, str | list[str]] | None:
    """Parse the frontmatter at the start of a note file.

    Args:
        data: The first :data:`HEADER_MAX_BYTES` bytes of the file, or all of a
            shorter one.

    Returns:
        dict[str, str | list[str]] | None: Key to value, the first one winning
        when a key is repeated. ``None`` when the file has no complete
        frontmatter in *data* or the frontmatter is not UTF-8.
    """
    lines = data.removeprefix(_BOM).split(b"\n")
    if len(data) >= HEADER_MAX_BYTES:
        # The cut can fall inside a line, and half a line must not be taken for
        # the closing fence.
        lines.pop()
    if not lines or lines[0].rstrip() != _FENCE:
        return None
    end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() == _FENCE), None)
    if end is None:
        return None
    try:
        header = [line.decode("utf-8").removesuffix("\r") for line in lines[1:end]]
    except UnicodeDecodeError:
        return None

    fields: dict[str, str | list[str]] = {}
    index = 0
    while index < len(header):
        match = _KEY_RE.match(header[index])
        index += 1
        if match is None:
            continue
        key, rest = match.group(1), match.group(2).strip()
        value: str | list[str]
        if rest.startswith("[") and rest.endswith("]"):
            value = [_scalar(item) for item in _FLOW_ITEM_RE.findall(rest[1:-1]) if item.strip()]
        elif rest:
            value = _scalar(rest)
        else:
            items: list[str] = []
            while index < len(header) and (item := _ITEM_RE.match(header[index])):
                items.append(_scalar(item.group(1) or ""))
                index += 1
            value = items or ""
        fields.setdefault(key, value)
    return fields


def body_after_frontmatter(data: bytes) -> str:
    """The text of a note file after its frontmatter.

    Args:
        data: The file, from its first byte.

    Returns:
        str: The text without blank lines around it; empty when *data* has no
        complete frontmatter.
    """
    lines = data.removeprefix(_BOM).split(b"\n")
    if lines[0].rstrip() != _FENCE:
        return ""
    end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() == _FENCE), None)
    if end is None:
        return ""
    body = b"\n".join(lines[end + 1 :]).decode("utf-8", "replace").replace("\r\n", "\n")
    return body.strip("\n").rstrip()


def _scalar(text: str) -> str:
    """One value, unquoted when it is quoted and taken as it stands otherwise."""
    text = text.strip()
    if text.startswith('"'):
        try:
            value, end = _JSON.raw_decode(text)
        except ValueError:
            return text[1:-1] if len(text) > 1 and text.endswith('"') else text
        rest = text[end:].strip()
        if isinstance(value, str) and (not rest or rest.startswith("#")):
            return value
        return text
    if (match := _SINGLE_QUOTED_RE.fullmatch(text)) is not None:
        return match.group(1).replace("''", "'")
    return text
