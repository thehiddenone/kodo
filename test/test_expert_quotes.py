"""Which sentences count as a permission of the user (doc/COMMAND_SCREENING.md §6.3)."""

from __future__ import annotations

import pytest

from kodo.runtime._engine._expert_quotes import FORBIDDING_WORDS, Source, find_sentence


def _found(text: str, quote: str) -> str:
    """The sentence Kōdo takes for *quote*, or ``""`` when it is refused."""
    sentence, problem = find_sentence(quote, Source(text))
    assert bool(sentence) != bool(problem)
    return sentence


# -- the whole sentence is taken -------------------------------------------------


@pytest.mark.parametrize(
    ("text", "quote", "sentence"),
    [
        (
            "Fix the build. Use docker for\nthe tests in this project. Thanks a lot for that.",
            "docker for the tests",
            "Use docker for the tests in this project.",
        ),
        (
            "# Rules\n\n- Use docker for the tests. It is installed.\n- Build daily",
            "use docker for the",
            "Use docker for the tests. It is installed.",
        ),
        ("1. You can use sudo here\n2. Write tests", "can use sudo", "You can use sudo here"),
        (
            "Use the network. Use docker as well.",
            "network. use docker as",
            "Use the network. Use docker as well.",
        ),
        ("> Docker is fine for the tests", "is fine for the", "Docker is fine for the tests"),
        (
            "push the branch when the tests pass",
            "push the branch",
            "push the branch when the tests pass",
        ),
        (
            "Edit kodo.md. Then use sudo to install it.",
            "use sudo to install",
            "Edit kodo.md. Then use sudo to install it.",
        ),
    ],
)
def test_a_quote_grows_to_its_sentence_or_list_item(text: str, quote: str, sentence: str) -> None:
    assert _found(text, quote) == sentence


def test_a_sentence_without_end_is_refused() -> None:
    assert _found("use docker for the tests " * 60, "use docker for") == ""


# -- forbidding words --------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Never use sudo for this",
        "Never\nuse sudo for this",
        "Don't use sudo for this",
        "Don’t use sudo for this",
        "You can use sudo for this, but ask first",
        "Use sudo for this. But only on Mondays.",
        "Use sudo for this? Never!",
        "Use sudo for this? Not here.",
        "Never! Use sudo for this",
        "Never use e.g. sudo or use sudo for this",
        "Never use apt etc. and use sudo for this",
        "Nobody gets to use sudo for this",
        "Niemals! use sudo for this",
        "Bitte nicht use sudo for this",
        "Нельзя use sudo for this",
        "Prohibido: use sudo for this",
        "Il est interdit de use sudo for this",
        "~~use sudo for this~~",
        "❌ use sudo for this",
    ],
)
def test_words_cut_out_of_a_prohibition_are_no_permission(text: str) -> None:
    assert _found(text, "use sudo for this") == ""


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("不要使用网络下载文件", "使用网络下载文件"),
        ("ネットワークを使用しないでください", "ネットワークを使用"),
        ("네트워크를 사용하지 말아 주세요", "네트워크를 사용하지"),
    ],
)
def test_a_prohibition_in_a_language_without_word_boundaries(text: str, quote: str) -> None:
    assert _found(text, quote) == ""


@pytest.mark.parametrize(
    "word", sorted({word for group in FORBIDDING_WORDS.values() for word in group})
)
def test_every_word_of_the_table_forbids(word: str) -> None:
    text = f"Here {word.rstrip('*').upper()} you use sudo for this"
    assert _found(text, "use sudo for this") == ""


def test_a_forbidding_word_counts_as_a_word_only() -> None:
    text = "Use sudo to install the notebook, knots and a basket"
    assert _found(text, "use sudo to install") == text


@pytest.mark.parametrize(
    "text",
    [
        "Fix it, do not commit. Use docker for the tests.",
        "fix it and do not commit. use docker for the tests.",
        "- Never commit\n- Use docker for the tests.",
        "Never commit.\n\nUse docker for the tests.",
        "## Never\n\ncommit\n\n## Allowed\n\nUse docker for the tests.",
        "Never:\n- commit\n\nAllowed things:\n- Use docker for the tests.",
    ],
)
def test_a_prohibition_elsewhere_does_not_count(text: str) -> None:
    assert _found(text, "use docker for the").casefold() == "use docker for the tests."


@pytest.mark.parametrize(
    "text",
    [
        "You can use sudo without asking",
        "Use sudo without asking me first.",
        "Use sudo, no need to ask.",
        "Use sudo. You don't need to ask me first.",
        "Use sudo, you do not have to ask.",
        "Use sudo and don’t ask.",
        "Use sudo, do not ask me again.",
        "Use sudo without prompting",
        "You can use sudo without my permission.",
        "Feel free to use sudo without further confirmation",
        "It is fine to use sudo without approval",
        "Du kannst sudo benutzen, ohne zu fragen.",
        "Du darfst sudo ohne meine Erlaubnis benutzen",
        "Benutze sudo, du musst mich nicht vorher fragen.",
        "Можешь использовать sudo, не спрашивая меня.",
        "Можно использовать sudo без подтверждения",
        "Используй sudo без спроса",
        "Puedes usar sudo sin preguntar.",
        "Puedes usar sudo sin mi permiso",
        "Usa sudo, no hace falta que me preguntes.",
        "Tu peux utiliser sudo sans demander.",
        "Tu peux utiliser sudo sans mon accord",
        "Utilise sudo, pas besoin de me demander.",
    ],
)
def test_a_phrase_that_waives_the_question_grants(text: str) -> None:
    assert _found(text, text)


@pytest.mark.parametrize(
    "text",
    [
        "Never use sudo without asking",
        "do not push without asking",
        "Don't use sudo without permission",
        "Don't use sudo without asking me first",
        "Ask before you use sudo",
        "You used sudo without permission",
        "You can not use sudo without my permission",
        "You can use sudo without asking, but never on the server",
        "Using sudo without asking is forbidden",
        "Do not ask to use sudo",
        "Benutze sudo nie, ohne zu fragen",
        "Du darfst sudo nicht ohne meine Erlaubnis benutzen",
        "Нельзя использовать sudo без спроса",
        "Не используй sudo без разрешения",
        "No uses sudo sin preguntar",
        "Nunca puedes usar sudo sin mi permiso",
        "N'utilise pas sudo sans demander",
        "Tu ne peux jamais utiliser sudo sans mon accord",
    ],
)
def test_such_a_phrase_does_not_lift_a_prohibition(text: str) -> None:
    assert _found(text, text) == ""


# -- headings and lead-in lines ------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Never do the following:\n- use sudo for this\n",
        "Never do the following:\n\n- commit\n- push\n\n- use sudo for this\n",
        "Never do\nthe following things:\n* use sudo for this",
        "- Never:\n  - commit\n  - use sudo for this",
        "- Never:\n  - in tests:\n    - use sudo for this",
        "# Forbidden\n\n- use sudo for this",
        "# Forbidden\n\nSome commands:\n\n- use sudo for this",
        "# Forbidden\n\n## Commands\n\nuse sudo for this",
        "Forbidden\n=========\n\nuse sudo for this",
        "**Never run this:**\n\nuse sudo for this",
        "Never run this:\n```\nuse sudo for this\n```",
        "Never do these:\n\n- commit\n\n  It breaks things.\n\n- use sudo for this",
        "Verboten:\n1. use sudo for this",
    ],
)
def test_a_line_above_that_forbids_counts(text: str) -> None:
    assert _found(text, "use sudo for this") == ""


@pytest.mark.parametrize(
    "text",
    [
        "Never commit. You can do this:\n- use sudo for this",
        "# Forbidden\n\n- commit\n\n# Allowed\n\n- use sudo for this",
    ],
)
def test_only_the_line_that_leads_in_counts(text: str) -> None:
    assert _found(text, "use sudo for this") == "use sudo for this"


# -- several places --------------------------------------------------------------------


def test_every_place_of_the_words_has_to_permit() -> None:
    allowed = "Use sudo for this install."
    assert _found(f"{allowed} {allowed}", "use sudo for this") == allowed
    assert _found(f"{allowed}\n\nNever use sudo for this elsewhere.", "use sudo for this") == ""
    assert _found(f"Never use sudo for this elsewhere.\n\n{allowed}", "use sudo for this") == ""


# -- texts Kōdo wrote --------------------------------------------------------------------


def test_the_words_of_a_command_in_kodos_own_sentence_are_not_judged() -> None:
    note = "On 2026-12-24 the user allowed `git commit --no-verify` to run without the sandbox."
    source = Source(note, by_kodo=True)
    assert find_sentence("the user allowed `git commit", source) == (note, "")
    assert find_sentence("commit --no-verify to run", source)[0] == ""


def test_the_reason_names_the_sentence_and_the_word() -> None:
    _, problem = find_sentence("use sudo for this", Source("Never use sudo for this."))
    assert '"Never use sudo for this."' in problem and '"never"' in problem
