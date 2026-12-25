"""Normalized per-segment view of a parsed shell command.

Bridges the raw :class:`kodo.shellparser.Segment` tokens to the shape the rule
engine (:mod:`._rules`) matches on: a canonical executable name (wrapper
prefixes peeled, PowerShell aliases resolved), the subcommand, the flag
tokens, and the structural red-flag facts — embedded substitutions, nested
shell command strings, and inline-code arguments that defeat static analysis.

Everything here is lexical; nothing touches the filesystem or evaluates the
command. Classification is deliberately conservative: whenever a token cannot
be confidently normalized (an unrecognized wrapper form, a flag whose value
placement is ambiguous), the segment simply keeps its raw executable and the
rule engine's default-ask does the failing closed.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

from kodo.shellparser import (
    ParsedCommand,
    Redirection,
    Segment,
    opaque_reason,
    redirection_writes_file,
)

__all__ = [
    "CD_EXECUTABLES",
    "GIT_VALUE_OPTIONS",
    "NormalizedSegment",
    "SUB_MARK",
    "is_dispatcher",
    "leaf_name",
    "normalize_segments",
    "peel_prefixes",
]

# Substitutions are masked to this marker BEFORE parsing (see ._analysis);
# any token carrying it is statically unresolvable.
SUB_MARK = "\x00sub\x00"

# Bourne-family shells: `-c` carries a nested command string; bare (no `-c`)
# as a pipe target means "execute whatever stdin says".
_SH_FAMILY = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
# PowerShell hosts: `-Command` nests, `-EncodedCommand` is opaque by design.
_PS_FAMILY = frozenset({"pwsh", "powershell"})
# cmd.exe: `/c` / `/k` nest the remainder of the line.
_CMD_FAMILY = frozenset({"cmd"})
SHELL_EXECUTABLES = _SH_FAMILY | _PS_FAMILY | _CMD_FAMILY

# Interpreters whose `-c`/`-e`/`-E` argument is inline source code in another
# language — statically opaque, never parseable as a shell command.
_INLINE_CODE_FLAGS: dict[str, frozenset[str]] = {
    "python": frozenset({"-c"}),
    "python3": frozenset({"-c"}),
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "ruby": frozenset({"-e"}),
    "perl": frozenset({"-e", "-E"}),
}

# Wrappers that just run their trailing command: peel and classify what's
# underneath. Value = number of *positional* tokens the wrapper consumes
# before the real command starts (after its own flags).
_TRANSPARENT_WRAPPERS: dict[str, int] = {
    "env": 0,  # plus VAR=val assignments, handled separately
    "nohup": 0,
    "time": 0,
    "nice": 0,
    "stdbuf": 0,
    "exec": 0,  # replaces the shell with the command; judge the command
    "timeout": 1,  # the duration
}

# `VAR=value` prefix assignment (POSIX). The value may carry SUB_MARK.
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# PowerShell alias / cmd builtin → canonical cmdlet, lowercased keys. Only
# aliases whose canonical form the default ruleset actually keys on; unknown
# names stay raw and fall to the default-ask.
_PS_ALIASES: dict[str, str] = {
    "rm": "remove-item",
    "del": "remove-item",
    "ri": "remove-item",
    "erase": "remove-item",
    "rd": "remove-item",
    "rmdir": "remove-item",
    "cp": "copy-item",
    "copy": "copy-item",
    "cpi": "copy-item",
    "mv": "move-item",
    "move": "move-item",
    "mi": "move-item",
    "ren": "rename-item",
    "rni": "rename-item",
    "ls": "get-childitem",
    "dir": "get-childitem",
    "gci": "get-childitem",
    "cat": "get-content",
    "type": "get-content",
    "gc": "get-content",
    "echo": "write-output",
    "write": "write-output",
    "pwd": "get-location",
    "gl": "get-location",
    "cd": "set-location",
    "chdir": "set-location",
    "sl": "set-location",
    "iwr": "invoke-webrequest",
    "curl": "invoke-webrequest",
    "wget": "invoke-webrequest",
    "irm": "invoke-restmethod",
    "iex": "invoke-expression",
    "start": "start-process",
    "saps": "start-process",
    "kill": "stop-process",
    "spps": "stop-process",
    "ps": "get-process",
    "gps": "get-process",
}

# Multi-word executables that dispatch a wrapped command after `--`
# (``mise exec node -- npm run build``).
_DASHDASH_RUNNERS = frozenset({("mise", "exec"), ("mise", "x")})

# Global git options whose value is the next word. Case matters: `-C` is a
# directory, `-c` a configuration setting.
GIT_VALUE_OPTIONS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source"}
)


@dataclass(frozen=True)
class _Dispatcher:
    """A program that runs the command in its remaining words.

    Attributes:
        value_letters: Short options that take a value, attached or as the
            next word.
        value_options: Long options that take a value.
        attached_letters: Short options whose value can only be attached.
        positionals: Words the program consumes before the command.
    """

    value_letters: str = ""
    value_options: tuple[str, ...] = ()
    attached_letters: str = ""
    positionals: int = 0


# `peel_prefixes` knows no option values: it reads `env -u rm git commit` as
# `rm`. It has to stay that way, because the same reading keeps `nice -n 10
# make` an ask. This table gives the exact reading, which the rules use to turn
# an allow into an ask and to find danger categories, never to allow.
_DISPATCHERS: dict[str, _Dispatcher] = {
    # Peeled by `peel_prefixes` as well.
    "env": _Dispatcher("uCPSaLU", ("--unset", "--chdir", "--split-string", "--argv0")),
    "nohup": _Dispatcher(),
    "time": _Dispatcher("of", ("--output", "--format")),
    "nice": _Dispatcher("n", ("--adjustment",)),
    "stdbuf": _Dispatcher("ioe", ("--input", "--output", "--error")),
    "exec": _Dispatcher("a"),
    "timeout": _Dispatcher("sk", ("--signal", "--kill-after"), positionals=1),
    # Judged under their own name.
    "command": _Dispatcher(),
    "builtin": _Dispatcher(),
    "xargs": _Dispatcher(
        "adEIJLnPRsS",
        (
            "--arg-file",
            "--delimiter",
            "--max-args",
            "--max-procs",
            "--max-chars",
            "--process-slot-var",
        ),
        attached_letters="iel",
    ),
    "setsid": _Dispatcher(),
    "ionice": _Dispatcher("cnpPu", ("--class", "--classdata", "--pid", "--pgid", "--uid")),
    "caffeinate": _Dispatcher("tw"),
    "watch": _Dispatcher("nq", ("--interval", "--equexit")),
}

# `cd`/PowerShell `Set-Location` (POSIX `chdir`/`sl` and the PowerShell
# aliases `chdir`/`sl` all normalize to `set-location` via `_PS_ALIASES`
# above before a segment ever reaches a caller — no dialect branching needed
# there). Shared by `._rules` (the workspace-escape "always allow" offer for
# read-only/`cd` commands) and `._analysis` (tracking an inline `cd`'s effect
# on the cwd of later segments in the same `&&`/`;`/`||` chain).
CD_EXECUTABLES = frozenset({"cd", "set-location"})


@dataclass(frozen=True)
class NormalizedSegment:
    """One pipeline segment, normalized for rule matching.

    Attributes:
        executable: Canonical executable name — wrapper prefixes peeled, path
            and ``.exe``-style suffix stripped, PowerShell aliases resolved to
            their cmdlet, lowercased. ``""`` for an empty segment.
        subcommand: First positional token after the executable (lowercased),
            or ``""`` — ``git push`` → ``"push"``.
        flags: Every flag token (``-x`` / ``--long[=v]`` / windows ``/s``),
            lowercased, in order.
        args: Every positional token after the executable (subcommand
            included), verbatim.
        has_substitution: Any token carries a masked substitution
            (``$VAR``, ``$(...)``, ``%VAR%`` …) — targets are unresolvable.
        nested_command: The inner command string of a ``sh -c`` / ``cmd /c`` /
            ``pwsh -Command`` segment, for recursive evaluation; ``None``
            otherwise.
        nested_opaque: The segment carries inline non-shell code
            (``python -c``, ``-EncodedCommand``) that cannot be analyzed.
        opaque_reason: Non-empty when this "segment" is not a command at
            all but a construct the flattener could not reduce to one (a
            self-recursive shell function, nesting past its depth cap —
            :func:`kodo.shellparser.opaque_reason`). The string says which.
            Such a segment has no executable, subcommand or shape; callers
            must judge it on this field alone and must never skip it for
            having an empty ``executable``, which is exactly the silent-allow
            shape the flattener exists to prevent.
        piped_input: The segment's stdin is the previous segment's pipe.
        writes_file: A redirection writes to a file (not a stream merge) —
            keeps a writer out of the *whole-command* ``CommandAnalysis.read_only``
            fast path; a read-only executable's write is still judged (and,
            for a workspace-confined and statically-resolvable target,
            allowed) per segment in ``._rules._judge_segment``. A plain,
            workspace-confined redirection no longer disqualifies the Phase 2
            "always allow" offer on its own either (doc/SECURITY_RULES_PLAN.md §2.6).
        git_options: For ``git`` only, the global options before the
            subcommand, verbatim and without separate values (``git -C dir
            commit`` → ``("-C",)``).
        git_option_values: How many leading entries of ``args`` are values of
            these options, so the real subcommand is
            ``args[git_option_values]``. ``args`` and ``subcommand`` keep the
            values: the Smart rules look past them
            (``._rules._judge_segment``), the check under Permissive does not.
        dispatched: The command that a program such as ``xargs`` or
            ``command`` runs in its remaining words, or the real command when
            the segment is ``misread``; ``None`` otherwise. Read only to turn
            an allow into an ask and to find danger categories.
        misread: The other fields took the value of a wrapper option for the
            program (``env -u rm git commit`` → ``rm``). The real command is
            in ``dispatched``.
    """

    executable: str
    subcommand: str = ""
    flags: tuple[str, ...] = ()
    args: tuple[str, ...] = ()
    has_substitution: bool = False
    nested_command: str | None = None
    nested_opaque: bool = False
    opaque_reason: str = ""
    piped_input: bool = False
    writes_file: bool = False
    git_options: tuple[str, ...] = ()
    git_option_values: int = 0
    dispatched: NormalizedSegment | None = None
    misread: bool = False


def leaf_name(executable: str) -> str:
    """``/usr/bin/rm`` → ``rm``; ``C:\\Tools\\fd.EXE`` → ``fd``."""
    name = executable.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1", ".com"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def normalize_segments(parsed: ParsedCommand, *, windows: bool) -> tuple[NormalizedSegment, ...]:
    """Normalize every segment of *parsed* (which must be substitution-masked).

    Args:
        parsed: The structural parse of a masked command line.
        windows: PowerShell/cmd dialect (aliases + ``/x`` switches) vs POSIX.

    Returns:
        tuple[NormalizedSegment, ...]: One entry per parsed segment, in order.
    """
    out: list[NormalizedSegment] = []
    for i, segment in enumerate(parsed.segments):
        piped = i > 0 and parsed.operators[i - 1] in ("|", "|&")
        out.append(_normalize(segment, windows=windows, piped_input=piped))
    return tuple(out)


def _normalize(segment: Segment, *, windows: bool, piped_input: bool) -> NormalizedSegment:
    unreducible = opaque_reason(segment.executable) if segment.executable else None
    if unreducible is not None:
        # The flattener's marker rides in the executable slot; it is not a
        # program name and must not be matched, normalized or path-checked.
        return NormalizedSegment(executable="", opaque_reason=unreducible, piped_input=piped_input)
    tokens = [segment.executable, *segment.args] if segment.executable else list(segment.args)
    has_sub = any(SUB_MARK in t for t in tokens)
    writes = any(redirection_writes_file(r) for r in segment.redirections)
    if any(SUB_MARK in r.target for r in segment.redirections):
        has_sub = True

    exact = _peel_exactly(tokens, windows=windows)
    tokens = peel_prefixes(tokens, windows=windows)
    misread = bool(exact) and exact != tokens
    child = exact if misread else _dispatched_tokens(exact) if exact else []
    dispatched = (
        _normalize(
            Segment(
                executable=child[0],
                args=tuple(child[1:]),
                redirections=segment.redirections if misread else (),
            ),
            windows=windows,
            piped_input=piped_input and misread,
        )
        if child
        else None
    )
    if not tokens:
        return NormalizedSegment(
            executable="",
            has_substitution=has_sub,
            piped_input=piped_input,
            writes_file=writes,
        )

    exe = leaf_name(tokens[0])
    rest = tokens[1:]
    git_options: tuple[str, ...] = ()
    git_option_values = 0
    if exe == "git":
        git_options, git_option_values = _split_git_options(rest, windows)

    # `python -m module …` runs *module* as the program: classify it as such
    # (`python -m pip install --user x` must hit the pip rules).
    if exe in ("python", "python3") and len(rest) >= 2 and rest[0] == "-m":
        exe = rest[1].lower()
        rest = rest[2:]

    if windows:
        exe = _PS_ALIASES.get(exe, exe)

    flags = tuple(t.lower() for t in rest if _is_flag(t, windows))
    positionals = tuple(t for t in rest if not _is_flag(t, windows))
    subcommand = positionals[0].lower() if positionals and SUB_MARK not in positionals[0] else ""

    nested, opaque = _nested_command(exe, rest, windows)
    if nested is None and not opaque:
        nested, opaque = _heredoc_nested_command(exe, positionals, segment.redirections)

    return NormalizedSegment(
        executable=exe,
        subcommand=subcommand,
        flags=flags,
        args=positionals,
        has_substitution=has_sub,
        nested_command=nested,
        nested_opaque=opaque,
        piped_input=piped_input,
        writes_file=writes,
        git_options=git_options,
        git_option_values=git_option_values,
        dispatched=dispatched,
        misread=misread,
    )


def _split_git_options(rest: list[str], windows: bool) -> tuple[tuple[str, ...], int]:
    """The global options in git's words, and how many positionals are values
    of theirs."""
    options: list[str] = []
    values = 0
    index = 0
    while index < len(rest) and rest[index].startswith("-"):
        options.append(rest[index])
        if rest[index] in GIT_VALUE_OPTIONS:
            index += 1
            if index < len(rest) and not _is_flag(rest[index], windows):
                values += 1
        index += 1
    return tuple(options), values


def _dispatched_tokens(tokens: list[str]) -> list[str]:
    """The words of the command that a :data:`_DISPATCHERS` program runs, with
    its options read exactly; ``[]`` when there is none.

    The string of ``env -S`` is a command line of its own, so it comes back as
    ``sh -c "<string> <rest>"`` and is analyzed like one.
    """
    name = leaf_name(tokens[0])
    dispatcher = _DISPATCHERS.get(name)
    if dispatcher is None:
        return []
    rest = tokens[1:]
    while rest and rest[0].startswith("-"):
        token, rest = rest[0], rest[1:]
        if token == "--":
            break
        option, value = _value_option(token, dispatcher)
        if name == "command" and not option and set(token[1:]) & {"v", "V"}:
            return []  # `command -v foo` only prints where `foo` is.
        if option and value is None:
            value, rest = (rest[0], rest[1:]) if rest else ("", [])
        if name == "env" and option in ("S", "--split-string"):
            return ["sh", "-c", " ".join([value or "", shlex.join(rest)]).strip()]
    if name == "env":
        while rest and _ENV_ASSIGN_RE.match(rest[0]):
            rest = rest[1:]
    return rest[dispatcher.positionals :]


def _value_option(token: str, dispatcher: _Dispatcher) -> tuple[str, str | None]:
    """The value-taking option in *token*, and its value if it is attached.

    Args:
        token: One option word: a long option or a cluster of short ones.
        dispatcher: The program it belongs to.

    Returns:
        tuple[str, str | None]: ``("", None)`` when no option in *token* takes
        a value; the value is ``None`` when it is the next word.
    """
    if token.startswith("--"):
        name, attached, value = token.partition("=")
        # Any unique beginning of a long option names it (`env --uns X`).
        full = next((o for o in dispatcher.value_options if o.startswith(name)), "")
        return full, value if full and attached else None
    for index, letter in enumerate(token[1:], start=1):
        if letter in dispatcher.attached_letters:
            break
        if letter in dispatcher.value_letters:
            return letter, token[index + 1 :] or None
    return "", None


def _peel_exactly(tokens: list[str], *, windows: bool) -> list[str]:
    """:func:`peel_prefixes` with the option values of the wrappers known."""
    while tokens:
        if not windows and _ENV_ASSIGN_RE.match(tokens[0]):
            tokens = tokens[1:]
        elif leaf_name(tokens[0]) in _TRANSPARENT_WRAPPERS:
            tokens = _dispatched_tokens(tokens)
        elif _is_dashdash_runner(leaf_name(tokens[0]), *tokens[1:2]) and "--" in tokens:
            tokens = tokens[tokens.index("--") + 1 :]
        else:
            break
    return tokens


def is_dispatcher(segment: NormalizedSegment) -> bool:
    """Whether the segment's executable only runs another command, so that a
    stored rule for it would not say what it allows.

    Args:
        segment: The segment to test.

    Returns:
        bool: ``True`` for ``command``, ``xargs``, a bare ``env``,
        ``mise exec`` and the like.
    """
    return segment.executable in _DISPATCHERS or _is_dashdash_runner(
        segment.executable, segment.subcommand
    )


def _is_dashdash_runner(executable: str, subcommand: str = "") -> bool:
    """Whether the words start a runner such as ``mise exec``."""
    return (executable, subcommand.lower()) in _DASHDASH_RUNNERS


def peel_prefixes(tokens: list[str], *, windows: bool) -> list[str]:
    """Strip env assignments and transparent-wrapper prefixes, iteratively.

    Args:
        tokens: A segment's raw words, executable first.
        windows: PowerShell/cmd dialect vs POSIX.

    Returns:
        list[str]: The words of the command the wrappers actually run.
    """
    while tokens:
        # POSIX `VAR=value cmd` prefix assignments.
        if not windows and _ENV_ASSIGN_RE.match(tokens[0]):
            tokens = tokens[1:]
            continue
        exe = leaf_name(tokens[0])
        if exe in _TRANSPARENT_WRAPPERS:
            rest = tokens[1:]
            # The wrapper's own flags (and, for env, VAR=val assignments).
            while rest and (
                rest[0].startswith("-") or (exe == "env" and _ENV_ASSIGN_RE.match(rest[0]))
            ):
                rest = rest[1:]
            rest = rest[_TRANSPARENT_WRAPPERS[exe] :]
            if not rest:
                return tokens  # Wrapper with nothing underneath: keep as-is.
            tokens = rest
            continue
        if len(tokens) >= 2 and (exe, tokens[1].lower()) in _DASHDASH_RUNNERS:
            if "--" in tokens:
                tokens = tokens[tokens.index("--") + 1 :]
                continue
            return tokens  # `mise exec …` without `--`: match as mise itself.
        return tokens
    return tokens


def _is_flag(token: str, windows: bool) -> bool:
    if token.startswith("-"):
        return True
    # Windows `/s`-style switches: a short, single-slash token.
    return windows and token.startswith("/") and token.count("/") == 1 and len(token) <= 4


def _heredoc_nested_command(
    exe: str, positionals: tuple[str, ...], redirections: tuple[Redirection, ...]
) -> tuple[str | None, bool]:
    """A bare shell/interpreter fed a here-document *or here-string* reads it
    as its program — same trust boundary as ``-c``/``-e``
    (:func:`_nested_command`), just supplied over stdin instead of a flag.

    Only applies when there's no other positional (``bash script.sh <<EOF``
    feeds the heredoc to *script.sh*'s stdin as data, not to bash-as-code —
    the same "runs a workspace script" trust the flagless form already gets).
    A `-` placeholder positional (`python - <<EOF`, meaning "read the program
    from stdin") is caught too: `_is_flag` already treats a bare `-` as a
    flag, so it never reaches `positionals`.

    A here-string (``bash <<< 'rm -rf src'``) is the same construct in
    single-line form — its whole *target* is the program text, where a
    here-document's is the body between the operator and its terminator —
    so both are resolved to the same ``nested_command``. Before this, a bare
    shell fed a here-string produced no positionals and no nested command at
    all, so it fell through to the generic "starts a bare interactive shell"
    ask: the right verdict by luck, with a reason that named neither the code
    being run nor its actual danger category.
    """
    if positionals:
        return None, False
    body = next(
        (r.heredoc_body for r in redirections if r.operator == "<<" and r.heredoc_body is not None),
        None,
    )
    if body is None:
        body = next((r.target for r in redirections if r.operator == "<<<" and r.target), None)
    if body is None:
        return None, False
    if exe in _SH_FAMILY:
        return body, False
    if exe in _INLINE_CODE_FLAGS:
        return None, True
    return None, False


def _nested_command(exe: str, rest: list[str], windows: bool) -> tuple[str | None, bool]:
    """Extract a nested command string / inline-code marker from *rest*."""
    inline = _INLINE_CODE_FLAGS.get(exe)
    if inline is not None and any(t in inline for t in rest):
        return None, True

    if exe in _SH_FAMILY:
        for i, tok in enumerate(rest):
            # `-c`, possibly clustered with login/interactive letters (`-lc`).
            if re.fullmatch(r"-[a-z]*c[a-z]*", tok):
                for nxt in rest[i + 1 :]:
                    if not nxt.startswith("-"):
                        return nxt, False
                return None, True  # `-c` with no script: opaque.
        return None, False

    if exe in _PS_FAMILY:
        lowered = [t.lower() for t in rest]
        if any(t in ("-encodedcommand", "-enc", "-ec", "-e") for t in lowered):
            return None, True
        for i, tok in enumerate(lowered):
            if tok in ("-command", "-c"):
                remainder = [t for t in rest[i + 1 :] if not t.startswith("-")]
                return (" ".join(remainder), False) if remainder else (None, True)
        return None, False

    if exe in _CMD_FAMILY:
        for i, tok in enumerate(rest):
            if tok.lower() in ("/c", "/k"):
                remainder = rest[i + 1 :]
                return (" ".join(remainder), False) if remainder else (None, True)
        return None, False

    return None, False
