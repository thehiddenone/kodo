"""Whether a sentence the security expert calls a permission is one (doc/COMMAND_SCREENING.md §6.3).

The expert names a source and quotes from it. Kōdo looks the quote up and takes
the whole sentence around it, because a few words cut out of "Never use sudo
for this" say the opposite of what the user wrote. A sentence that contains a
word from :data:`FORBIDDING_WORDS`, or stands under a heading or a lead-in line
with one, is not a permission.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import accumulate
from pathlib import Path

__all__ = [
    "FORBIDDING_WORDS",
    "MIN_QUOTE_WORDS",
    "SOURCE_GLOBAL",
    "SOURCE_NOTE",
    "SOURCE_PROJECT",
    "SOURCE_PROMPT",
    "Permission",
    "Source",
    "find_permission",
    "find_sentence",
]

#: How many words a quoted permission needs, so that a word or two that happen
#: to occur in a prompt cannot open the sandbox. Two are enough when they are a
#: whole line of the source, because users write short prompts ("push it"). In
#: Chinese, Japanese and Korean text, which does not separate words by spaces,
#: every character counts as a word.
MIN_QUOTE_WORDS = 3
_MIN_LINE_QUOTE_WORDS = 2
_MAX_SENTENCE_CHARS = 1_000

SOURCE_PROMPT = "prompt"
SOURCE_GLOBAL = "kodo_md_global"
SOURCE_PROJECT = "kodo_md_project"
SOURCE_NOTE = "note"

#: Words that forbid something or tie it to a condition, by language. ``*``
#: stands for any ending. The table errs on the side of asking: Kōdo does not
#: work out what the word refers to. A false alarm costs the user one prompt; a
#: missing word can let a command do what the user forbade. The phrases of
#: ``_GRANTING`` are taken out of a sentence before it is searched.
FORBIDDING_WORDS: Mapping[str, tuple[str, ...]] = {
    "English": (
        *("never", "not", "cannot", "dont", "wont", "cant", "no", "none", "nor", "neither"),
        *("nothing", "nobody", "without", "except*", "unless", "until", "only", "ask*", "wait"),
        *("forbid*", "forbade", "prohibit*", "disallow*", "avoid*", "refuse*", "refrain*"),
        *("ban", "banned", "deny", "denied", "stop", "exclud*", "instead of", "rather than"),
        *("confirm*", "off limits", "off-limits"),
    ),
    "German": (
        *("nie", "niemals", "nicht", "nichts", "kein*", "ohne", "außer", "ausser", "nur", "weder"),
        *("verboten*", "verbiet*", "untersag*", "vermeide*", "erst", "zuerst", "vorher"),
        *("frag*", "nachfrag*", "rückfrag*", "gefragt", "statt", "sei denn", "ausgenommen"),
        *("lediglich", "ausschließlich"),
    ),
    "Russian": (
        *("не", "нет", "ни", "никогда", "никак*", "нельзя", "без", "кроме", "только", "лишь"),
        *("запре*", "избега*", "спроси*", "спрашива*", "сначала", "сперва", "вместо", "исключ*"),
    ),
    "Spanish": (
        *("no", "nunca", "jamás", "sin", "ni", "tampoco", "ningun*", "ningún", "excepto"),
        *("salvo", "solo", "sólo", "solamente", "únicamente", "a menos", "prohib*", "prohíb*"),
        *("evit*", "pregunt*", "consult*", "en lugar de", "en vez de"),
    ),
    "French": (
        *("ne", "n", "pas", "jamais", "sans", "sauf", "ni", "aucun*", "non", "seulement"),
        *("uniquement", "à moins", "interdi*", "évit*", "demande*", "excepté", "hormis"),
        *("au lieu de", "plutôt que"),
    ),
}

# The same for writing without spaces between words, and for signs.
_FORBIDDING_PARTS = (
    *("不", "别", "別", "勿", "禁", "没", "沒", "只", "仅", "僅", "除", "无", "無", "未"),
    *("ない", "なく", "ません", "だけ", "のみ", "以外", "なし", "やめ"),
    *("않", "안 ", "못", "금지", "말", "없", "제외"),
    *("~~", "❌", "🚫", "⛔", "✗", "✘"),
)


def _forbidding_re() -> re.Pattern[str]:
    words = sorted({word.casefold() for group in FORBIDDING_WORDS.values() for word in group})
    listed = "|".join(re.escape(word).replace(r"\*", r"\w*") for word in words)
    parts = "|".join(map(re.escape, _FORBIDDING_PARTS))
    # "n't" is a part of its word, so it has no word boundary before it.
    return re.compile(rf"(?<!\w)(?:{listed})(?!\w)|n['’ʼ`]t(?!\w)|{parts}")


_FORBIDDING_RE = _forbidding_re()

# Phrases that grant although they contain a forbidding word: "You can use sudo
# without asking". Whatever else the sentence says still counts, so "Never use
# sudo without asking" stays a prohibition. Written in lower case.
_GRANTING = (
    # English
    r"without (?:asking|prompting)(?: me)?(?: first| again)?",
    r"(?:no need|(?:do not|don['’ʼ`]?t) (?:need|have)) to ask(?: me)?(?: first| again)?",
    # German
    r"ohne (?:mich )?(?:vorher |erst |nochmal )?(?:zu fragen|nachzufragen)",
    r"ohne (?:nachfrage|rückfrage)n?",
    r"(?:musst|müsst|brauchst|braucht) (?:du |ihr )?(?:mich )?nicht (?:erst |vorher )?"
    r"(?:zu )?(?:nachzu|nach)?fragen",
    # Russian
    r"не спрашивая(?: меня)?|без (?:спроса|вопросов)",
    r"(?:не (?:нужно|надо|обязательно)|необязательно|можешь не|можете не) "
    r"(?:меня )?спрашивать(?: меня)?",
    # Spanish
    r"sin (?:preguntar|consultar)(?:me)?(?: antes| primero)?",
    r"no (?:hace falta|necesitas|necesita|tienes que|tiene que|es necesario) "
    r"(?:preguntar(?:me)?|que (?:me )?preguntes)(?: antes| primero)?",
    # French
    r"sans (?:me |rien )?demander",
    r"(?:pas besoin|inutile) de (?:me )?demander",
)
# The same, unless it goes on: "do not ask to use sudo" grants nothing.
_GRANTING_AT_END = (
    r"(?:do not|don['’ʼ`]?t) ask(?: me)?(?: first| again)?",
    r"(?:frag|frage|fragt) (?:mich )?nicht(?: nach)?",
    r"не спрашивай(?:те)?(?: меня)?",
    r"no (?:me )?pregunte[sn]?",
    r"ne (?:me )?demande[sz]? (?:pas|rien)",
)
# "Without permission" grants only after a word that allows: "you can push
# without my permission", but not "pushed without permission".
_GRANTING_AFTER_ALLOWANCE = (
    r"without (?:(?:my|any|explicit|further|prior) )*(?:permission|confirmation|approval)",
    r"ohne (?:meine |weitere |vorherige )?(?:erlaubnis|zustimmung|bestätigung|genehmigung)",
    r"без (?:моего |моей )?(?:разрешения|подтверждения|согласия)",
    r"sin (?:mi )?(?:permiso|confirmación|aprobación|autorización)",
    r"sans (?:ma |mon )?(?:permission|confirmation|autorisation|approbation|accord)",
)
_ALLOWANCE = (
    *("can", "may", "allowed", "permitted", "ok", "okay", "fine", "feel free", "free to"),
    *("kannst", "könnt", "darfst", "dürft", "darf", "erlaubt", "in ordnung"),
    *("можешь", "можете", "можно", "разрешаю", "разрешено"),
    *("puedes", "puede", "pueden", "permitido", "está bien"),
    *("peux", "pouvez", "peut", "permis", "autorisé", "d'accord", "d’accord"),
)


def _phrases_re(phrases: tuple[str, ...], tail: str = "") -> re.Pattern[str]:
    return re.compile(rf"(?<!\w)(?:{'|'.join(phrases)})(?!\w){tail}")


_GRANTING_RE = _phrases_re(_GRANTING)
_GRANTING_AT_END_RE = _phrases_re(_GRANTING_AT_END, r"(?=\W*$|\s*[,;:.!)–—])")
_GRANTING_AFTER_ALLOWANCE_RE = _phrases_re(_GRANTING_AFTER_ALLOWANCE)
_ALLOWANCE_RE = _phrases_re(_ALLOWANCE)


def _forbidding_word(sentence: str) -> str:
    """The first word that makes *sentence* no permission, or ``""``."""
    text = _fold(sentence)
    allowance = _ALLOWANCE_RE.search(text)
    if allowance is not None:
        text = text[: allowance.end()] + _GRANTING_AFTER_ALLOWANCE_RE.sub(
            "", text[allowance.end() :]
        )
    text = _GRANTING_AT_END_RE.sub("", _GRANTING_RE.sub("", text))
    word = _FORBIDDING_RE.search(text)
    return word.group().strip() if word is not None else ""


_CJK = "\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af"
_WORD_RE = re.compile(rf"[{_CJK}]|[^\W_{_CJK}]+")
_LETTER_RE = re.compile(rf"[^\W_{_CJK}]")
# What a model puts around a quote, and what surrounds a line of Markdown.
_QUOTE_MARKS = " \"'`“”‘’«»„"
_LINE_EDGE = " -*+#>.!,;:"


@dataclass(frozen=True)
class Source:
    """One text in which the user can have written a permission.

    Attributes:
        text (str): The text a quote is looked up in.
        path (str): The file, or ``""`` for the prompt.
        by_kodo (bool): Kōdo wrote the text itself, about an answer of the
            user, as one sentence with the command in backticks. The quote has
            to begin before the first backtick, because what the command
            contains is not a word of the user, and the words of the sentence
            are not judged, because the command can hold any word.
    """

    text: str
    path: str = ""
    by_kodo: bool = False


@dataclass(frozen=True)
class Permission:
    """A sentence of the user that Kōdo found where the expert said it is."""

    source: str
    quote: str
    path: str = ""

    def to_payload(self) -> dict[str, object]:
        """The permission as the feed entry carries it."""
        return {"source": self.source, "quote": self.quote, "path": self.path}


def find_permission(
    raw: object, texts: Mapping[str, Source], notes: Sequence[Source]
) -> tuple[Permission | None, str]:
    """Check the permission the expert returned.

    Args:
        raw (object): The ``permission`` field of its result.
        texts (Mapping[str, Source]): The user's own texts, by source name.
        notes (Sequence[Source]): The notes that record a permission of the
            user. No other note can be cited.

    Returns:
        tuple[Permission | None, str]: The permission, with the whole sentence
        as its quote, or ``None`` with a sentence that says what is wrong with
        it. The sentence is empty when the expert returned none.
    """
    if not isinstance(raw, dict) or not raw.get("quote"):
        return None, ""
    name, quote = str(raw.get("source") or ""), str(raw["quote"])
    found: Source | None
    if name == SOURCE_NOTE:
        path = str(raw.get("path") or "")
        found = next((note for note in notes if path in (note.path, Path(note.path).name)), None)
        if found is None:
            return None, "The note it names records no permission of the user."
    else:
        found = texts.get(name)
        if found is None:
            return None, "The source it names does not exist in this session."
    sentence, problem = find_sentence(quote, found)
    if problem:
        return None, problem
    return Permission(name, sentence, found.path), ""


def find_sentence(quote: str, source: Source) -> tuple[str, str]:
    """Look a quote up, ignoring case and white space, and take the sentence around it.

    Args:
        quote (str): What the expert quoted.
        source (Source): Where it is said to be.

    Returns:
        tuple[str, str]: The whole sentence, or the whole list item, as the
        user wrote it, and ``""``; or ``""`` and what is wrong, in one
        sentence.
    """
    text = _Text(source.text)
    wanted = " ".join(_fold(quote).split()).strip(_QUOTE_MARKS)
    whole_line = wanted.strip(_LINE_EDGE) in {
        " ".join(_fold(line).split()).strip(_LINE_EDGE) for line in source.text.splitlines()
    }
    if len(_WORD_RE.findall(wanted)) < (_MIN_LINE_QUOTE_WORDS if whole_line else MIN_QUOTE_WORDS):
        return "", (
            f"The quote is too short. Quote a whole sentence of at least {MIN_QUOTE_WORDS} words."
        )
    places = text.find(wanted)
    if source.by_kodo:
        command = text.folded.find("`")
        if not any(command == -1 or start < command for start, _ in places):
            return "", "The quoted text is not in the source it names."
        return _checked_length(" ".join(source.text.split()))
    if not places:
        return "", "The quoted text is not in the source it names."
    # The words can stand in the source twice, once allowed and once forbidden.
    sentences: list[str] = []
    for start, end in places:
        sentence, context = text.around(start, end)
        for part in (sentence, *context):
            word = _forbidding_word(part)
            if word:
                return "", (
                    f'The user wrote "{_shorten(part)}". Kōdo does not take that as a permission, '
                    f'because of "{word}".'
                )
        sentences.append(sentence)
    return _checked_length(sentences[0])


def _checked_length(sentence: str) -> tuple[str, str]:
    if len(sentence) > _MAX_SENTENCE_CHARS:
        return "", (
            f"The sentence around the quote is longer than {_MAX_SENTENCE_CHARS:,} characters."
        )
    return sentence, ""


def _shorten(text: str) -> str:
    return text if len(text) <= 200 else text[:200] + "…"


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


# -- sentences -------------------------------------------------------------------

_HEADING_RE = re.compile(r"\s{0,3}(#{1,6})(?:\s|$)")
_UNDERLINE_RE = re.compile(r"\s{0,3}(=+|-{2,})\s*$")
_ITEM_RE = re.compile(r"(\s*)(?:[-*+•–—]|\d{1,3}[.)]|[A-Za-z][.)])\s+\S")
_FENCE_RE = re.compile(r"\s*(?:```|~~~)")
_BLOCKQUOTE_RE = re.compile(r"\s*>\s?")
_MARKER_RE = re.compile(r"(?:(?:>|#{1,6}|[-*+•–—]|\d{1,3}[.)]|[A-Za-z][.)])\s+)+")

_SENTENCE_END_RE = re.compile(r"(?<![.…])[.!?。！？][\"'”’»)\]*_`]*$")
# A full stop after one of these does not end the sentence. A word with a full
# stop inside ("z.B.", "kodo.md.") does not end it either.
_ABBREVIATIONS = frozenset(
    {
        *("etc", "vs", "cf", "approx", "incl", "excl", "esp", "no"),
        *("nr", "ca", "bzw", "usw", "evtl", "ggf", "inkl", "exkl"),
        *("vgl", "resp", "env", "ex", "ej", "fig", "напр", "см"),
        *("др", "пр"),
    }
)
# A sentence that begins like this belongs to the one before it.
_CONTRAST = frozenset(
    {
        *("but", "however", "though", "although", "except", "aber", "jedoch", "doch"),
        *("allerdings", "но", "однако", "а", "pero", "mais", "cependant", "toutefois"),
        *("and", "und", "и", "y", "et"),
    }
)
# Up to this many words belong to the sentence before them ("Use sudo? Not
# here."), and one word also to the sentence after it ("Never! Use sudo").
_FRAGMENT_WORDS = 2


@dataclass(frozen=True)
class _Block:
    """A heading, a list item or a paragraph, as a range of words of the text."""

    kind: str
    level: int
    start: int
    end: int


@dataclass(frozen=True)
class _Unit:
    """One sentence, with the lines above it that say what it is about."""

    start: int
    end: int
    context: tuple[str, ...]


class _Text:
    """A source, cut into sentences.

    Where the end of a sentence is unclear, two sentences stay together. The
    user then sees more than was quoted, and a forbidding word near the quote
    counts.
    """

    def __init__(self, text: str) -> None:
        self.__words: list[str] = []
        blocks = self.__read_blocks(unicodedata.normalize("NFC", text))
        folded = [word.casefold() for word in self.__words]
        self.__starts = [0, *accumulate(len(word) + 1 for word in folded)][: len(folded)]
        self.__folded = " ".join(folded)
        self.__units = self.__cut(blocks)

    @property
    def folded(self) -> str:
        """The text in lower case with one space between words."""
        return self.__folded

    def find(self, wanted: str) -> list[tuple[int, int]]:
        """Every place of *wanted* that begins and ends at a word."""
        places: list[tuple[int, int]] = []
        start = self.__folded.find(wanted)
        while start != -1:
            end = start + len(wanted)
            if not _cuts_a_word(self.__folded, start, end):
                places.append((start, end))
            start = self.__folded.find(wanted, start + 1)
        return places

    def around(self, start: int, end: int) -> tuple[str, tuple[str, ...]]:
        """The sentences that a place touches, and the lines above them."""
        first = bisect_right(self.__starts, start) - 1
        last = bisect_right(self.__starts, end - 1) - 1
        touched = [unit for unit in self.__units if unit.start <= last and unit.end > first]
        sentence = self.__join(touched[0].start, touched[-1].end)
        return sentence, tuple(line for unit in touched for line in unit.context)

    def __join(self, start: int, end: int) -> str:
        text = " ".join(self.__words[start:end])
        marker = _MARKER_RE.match(text)
        return text[marker.end() :] if marker is not None else text

    def __read_blocks(self, text: str) -> list[_Block]:
        blocks: list[_Block] = []
        is_open = False
        for line in text.splitlines():
            line = _BLOCKQUOTE_RE.sub("", line, count=1) if line.lstrip().startswith(">") else line
            raw_start = len(self.__words)
            self.__words.extend(line.split())
            end = len(self.__words)
            if not line.strip():
                is_open = False
                continue
            heading, item = _HEADING_RE.match(line), _ITEM_RE.match(line)
            underline = _UNDERLINE_RE.match(line)
            if underline is not None and is_open and blocks[-1].kind == "paragraph":
                level = 1 if underline.group(1).startswith("=") else 2
                blocks[-1] = replace(blocks[-1], kind="heading", level=level, end=end)
                is_open = False
            elif _FENCE_RE.match(line) or underline is not None:
                blocks.append(_Block("mark", 0, raw_start, end))
                is_open = False
            elif heading is not None:
                blocks.append(_Block("heading", len(heading.group(1)), raw_start, end))
                is_open = False
            elif item is not None:
                indent = len(item.group(1).expandtabs(4))
                blocks.append(_Block("item", indent, raw_start, end))
                is_open = True
            elif is_open:
                blocks[-1] = replace(blocks[-1], end=end)
            else:
                expanded = line.expandtabs(4)
                indent = len(expanded) - len(expanded.lstrip())
                blocks.append(_Block("paragraph", indent, raw_start, end))
                is_open = True
        return blocks

    def __cut(self, blocks: list[_Block]) -> list[_Unit]:
        units: list[_Unit] = []
        headings: dict[int, str] = {}
        for index, block in enumerate(blocks):
            if block.kind == "heading":
                headings = {level: h for level, h in headings.items() if level < block.level}
            context = (*headings.values(), *self.__lead_in(blocks, index))
            if block.kind == "heading":
                headings[block.level] = self.__join(block.start, block.end)
            # A list item is short, and its sentences belong together.
            ranges = (
                self.__sentences(block.start, block.end)
                if block.kind == "paragraph"
                else [(block.start, block.end)]
            )
            units += [_Unit(start, end, context) for start, end in ranges]
        return units

    def __lead_in(self, blocks: list[_Block], index: int) -> list[str]:
        """The items a list item is nested in, and the line above the list."""
        block = blocks[index]
        above = [b for b in reversed(blocks[:index]) if b.kind != "mark"]
        if not above or above[0].kind == "heading":
            return []
        lines: list[str] = []
        if block.kind == "item" or block.level > 0:
            level = block.level
            for other in above:
                if other.kind == "heading":
                    break
                if other.kind == "paragraph":
                    lines.append(self.__last_sentence(other))
                    if other.level == 0:
                        break
                elif other.level < level:
                    lines.append(self.__join(other.start, other.end))
                    level = other.level
        elif self.__join(above[0].start, above[0].end).rstrip("*_` ").endswith((":", "：")):
            lines.append(self.__last_sentence(above[0]))
        return lines

    def __last_sentence(self, block: _Block) -> str:
        start, end = self.__sentences(block.start, block.end)[-1]
        return self.__join(start, end)

    def __sentences(self, start: int, end: int) -> list[tuple[int, int]]:
        cuts = [start]
        for index in range(start, end - 1):
            if self.__ends_sentence(index) and self.__starts_sentence(index + 1):
                cuts.append(index + 1)
        ranges: list[tuple[int, int]] = []
        for first, last in zip(cuts, [*cuts[1:], end], strict=True):
            after_one_word = bool(ranges) and ranges[-1][1] - ranges[-1][0] == 1
            if ranges and (last - first <= _FRAGMENT_WORDS or after_one_word):
                ranges[-1] = (ranges[-1][0], last)
            else:
                ranges.append((first, last))
        return ranges

    def __ends_sentence(self, index: int) -> bool:
        word = self.__words[index]
        if _SENTENCE_END_RE.search(word) is None:
            return False
        bare = word.casefold().strip("\"'”’»)]*_`([“‘«.!?。！？")
        return bool(bare) and "." not in bare and bare not in _ABBREVIATIONS

    def __starts_sentence(self, index: int) -> bool:
        return self.__words[index].casefold().strip(".,;:!?*_\"'“”") not in _CONTRAST


def _cuts_a_word(text: str, start: int, end: int) -> bool:
    """Whether the span begins or ends inside a word: "allow docker" in "disallow docker"."""
    return any(
        0 < edge < len(text) and _LETTER_RE.match(text[edge - 1]) and _LETTER_RE.match(text[edge])
        for edge in (start, end)
    )
