"""What a verdict tells the screening of commands (doc/COMMAND_SCREENING.md §3.1, §4).

``categories``, ``screening`` and ``named_paths`` describe the whole command
line. None of them may change a verdict, a reason or a rule offer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kodo.common import ScreeningClass
from kodo.security import (
    RuleDecision,
    SandboxSecurityLayer,
    SecurityDecision,
    SecurityLayer,
    evaluate_command,
)
from kodo.toolspecs import ALL_TOOLS

_ROOTS = ("/ws/proj",)


@pytest.fixture(autouse=True)
def _temp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def _judge(
    command: str,
    roots: tuple[str, ...] = _ROOTS,
    known_rules: frozenset[tuple[str, str]] = frozenset(),
    known_path_rules: frozenset[tuple[str, str]] = frozenset(),
) -> RuleDecision:
    return evaluate_command(
        command,
        cwd="/ws/proj",
        roots=roots,
        windows=False,
        known_rules=known_rules,
        known_path_rules=known_path_rules,
    )


# ----------------------------------------------------------------------
# Categories
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "categories"),
    [
        # A part that asks for its path is matched against the rules as well.
        ("sudo rm -rf /etc/foo", {"workspace", "privilege"}),
        ("rm -rf ../other", {"workspace", "destructive"}),
        ("docker run -v /:/host alpine", {"workspace", "system"}),
        ("cat /etc/hosts", {"workspace"}),
        ("frobnicate /etc/hosts", {"workspace"}),
        # Global git options that take a value.
        ("git -C proj reset --hard", {"destructive"}),
        ("git -C proj commit -m x", {"vcs"}),
        ("git -C $DIR commit -m x", {"vcs"}),
        ("git -c user.name=x commit -m x", {"vcs"}),
        ("git --git-dir .git --work-tree . push --force", {"destructive"}),
        ("git --namespace push reset --hard", {"destructive"}),
        ("git -C proj config --global a b", {"system"}),
        ("git -C proj status", {"unknown"}),
        ("git -C proj commit && git -C proj reset --hard", {"vcs", "destructive"}),
        # Programs that run the command in their remaining words.
        ("xargs rm -rf", {"destructive"}),
        ("xargs -0 -n 1 -I {} rm -rf {}", {"destructive"}),
        ("xargs git commit -m x", {"vcs"}),
        ("xargs sudo ls", {"privilege"}),
        ('xargs sh -c "rm -rf x; curl https://a.example"', {"destructive", "network"}),
        ("command rm -rf x", {"destructive"}),
        ("nice -n 10 rm -rf x", {"destructive"}),
        ("env -u HOME command git -C proj clean -fd", {"destructive"}),
        ("timeout -s KILL 5 rm -rf x", {"destructive"}),
        ("xargs frobnicate git commit", {"unknown"}),
        ("command frobnicate", {"unknown"}),
        # Nested command lines pass on everything in them.
        ('sh -c "ls /etc && rm -rf x"', {"workspace", "destructive"}),
        ("echo $(ls /etc; rm -rf x)", {"workspace", "destructive"}),
        ("echo $(curl https://a.example) $(rm -rf x)", {"network", "destructive"}),
        ("rm -rf x $(curl https://a.example)", {"network", "destructive"}),
        ('bash -c "/opt/tool; rm -rf x"', {"workspace", "destructive"}),
        # Repeats that add no part of their own.
        ("git push && git push --force", {"deployment", "destructive"}),
        ("rm /etc/x; rm -rf /etc/x", {"workspace", "destructive"}),
    ],
)
def test_categories_cover_the_whole_command(command: str, categories: set[str]) -> None:
    decision = _judge(command)
    assert decision.action == "ask"
    assert decision.categories == categories


def test_no_workspace_still_finds_the_danger_category() -> None:
    decision = _judge("git commit -m x", roots=())
    assert decision.action == "ask"
    assert decision.categories == {"workspace", "vcs"}
    assert {part.kind for part in decision.parts} == {"path"}


def test_a_collapsed_ask_keeps_every_category() -> None:
    many = "; ".join(f"tool{i}" for i in range(20))
    decision = _judge(f"{many}; git commit -m x; cat /opt/data; sudo ls")
    assert len(decision.parts) == 1  # collapsed
    assert decision.categories == {"unknown", "vcs", "workspace", "privilege"}
    assert decision.screening is ScreeningClass.REVIEW_FIRST_USER_ONLY
    assert decision.named_paths == ("/opt/data",)


def test_a_command_a_stored_rule_allows_adds_no_category() -> None:
    decision = _judge("frobnicate; git commit -m x", known_rules=frozenset({("git", "commit")}))
    assert decision.categories == {"unknown"}
    assert decision.screening is ScreeningClass.CONFINE


def test_a_path_a_stored_rule_allows_adds_no_category_but_is_named() -> None:
    decision = _judge(
        "cat /etc/hosts; frobnicate", known_path_rules=frozenset({("cat", "/etc/hosts")})
    )
    assert decision.categories == {"unknown"}
    assert decision.named_paths == ("/etc/hosts",)


def test_git_configuration_options_never_turn_an_ask_into_an_allow() -> None:
    assert _judge("git status").action == "allow"
    assert _judge("git --no-pager status").action == "allow"
    for option in ("-c core.fsmonitor=x", "--config-env=core.fsmonitor=X", "--exec-path=bin"):
        assert _judge(f"git {option} status").action == "ask", option


@pytest.mark.parametrize(
    "command",
    [
        "git -C status commit -m x",
        "git -c log commit -m x",
        "git --work-tree status reset --hard",
        "git -C status",
    ],
)
def test_the_value_of_a_git_option_is_not_read_as_the_subcommand(command: str) -> None:
    assert _judge(command).action == "ask"


@pytest.mark.parametrize("options", ["-C proj", "-c a=b", "--git-dir=.git", "--no-pager"])
def test_no_rule_covers_git_with_a_global_option(options: str) -> None:
    offered = _judge("git commit -m x").rule_offer
    assert offered == ("git", "commit")
    decision = _judge(
        f"git {options} commit -m x",
        known_rules=frozenset({offered, ("git", "proj"), ("git", "a=b")}),
    )
    assert decision.action == "ask"
    assert decision.reason == _judge("git commit -m x").reason
    assert [part.rule_offer for part in decision.parts] == [None]


def test_a_dispatcher_keeps_its_own_reason() -> None:
    decision = _judge("xargs rm -rf")
    assert "'xargs' feeds arguments" in decision.reason
    assert decision.parts[0].category == "destructive"


@pytest.mark.parametrize(
    "command",
    [
        "command rm x",
        "command frobnicate",
        "nohup",
        "exec",
        "setsid make",
        "watch git status",
        "mise exec node rm",
        "nice -n 10 make",
        "env -u HOME git commit -m x",
        "timeout -k 5 10 git push",
    ],
)
def test_no_rule_covers_a_program_that_runs_another_command(command: str) -> None:
    decision = _judge(command)
    assert decision.action == "ask"
    assert [part.rule_offer for part in decision.parts] == [None]
    # Every shape an older version could have stored for these commands.
    words = command.lower().split()
    stored = frozenset((a, b) for a in words for b in (*words, ""))
    assert _judge(command, known_rules=stored).action == "ask"


def test_a_wrapper_without_options_still_offers_the_command_it_runs() -> None:
    for command in ("nohup git push", "env A=b git push", "timeout 5 git push"):
        decision = _judge(command)
        assert decision.rule_offer == ("git", "push"), command
        assert _judge(command, known_rules=frozenset({("git", "push")})).action == "allow"


@pytest.mark.parametrize(
    "wrapper",
    [
        "env -u rm",
        "env -iu cat",
        "env --unset cat",
        "env --uns cat",
        "env -C ls",
        "env -u cat FOO=1",
        "exec -a ls",
        "nice -n ls",
        "stdbuf -o cat",
        "timeout -s KILL 5",
        "nohup env -u rm",
        "mise exec node -- env -u rm",
    ],
)
def test_the_value_of_a_wrapper_option_is_not_read_as_the_program(wrapper: str) -> None:
    decision = _judge(f"{wrapper} git commit -m x")
    assert decision.action == "ask"
    assert decision.categories == {"vcs"}
    assert decision.reason == _judge("git commit -m x").reason
    assert _judge(f"{wrapper} rm -rf x").categories == {"destructive"}


@pytest.mark.parametrize(
    ("command", "category"),
    [
        ('env -S "rm -rf /ws/proj/bin/cat"', "destructive"),
        ('env -S"rm -rf x" make', "destructive"),
        ('env --split-string="git commit" -m x', "vcs"),
        ('env -S "cp a /outside/ls"', "workspace"),
        ("xargs -I cat rm -rf cat", "destructive"),
        ("xargs env rm -rf x", "destructive"),
        ("command rm -rfv x", "destructive"),
        ('builtin eval "rm -rf x"', "obfuscation"),
    ],
)
def test_a_command_that_passed_as_another_program_asks(command: str, category: str) -> None:
    decision = _judge(command)
    assert decision.action == "ask"
    assert decision.categories == {category}


def test_a_stored_path_rule_does_not_cover_a_misread_program() -> None:
    known = frozenset({("cat", "/etc/hosts")})
    assert _judge("env cat /etc/hosts", known_path_rules=known).action == "allow"
    decision = _judge("env -u cat rm /etc/hosts", known_path_rules=known)
    assert decision.action == "ask"
    assert decision.rule_offer is None


@pytest.mark.parametrize(
    "command",
    [
        "env -i PATH=/ws/proj/bin make",
        "env -u HOME_DIR=x env",
        "env -u cat make",
        "nice -10 make",
        "nice -n10 make",
        "stdbuf -oL make",
        "timeout --foreground 5 make",
        "command -v rm",
        "command -pv rm",
        "xargs -0 cat",
        "xargs -i cat {}",
        "builtin cd src",
    ],
)
def test_harmless_wrapped_commands_still_pass(command: str) -> None:
    assert _judge(command).action == "allow"


def test_kill_asks_with_its_own_reason_and_no_offer() -> None:
    decision = _judge("kill 123", known_rules=frozenset({("kill", "123")}))
    assert decision.action == "ask"
    assert "signal" in decision.reason
    assert decision.rule_offer is None


def test_path_part_carries_the_resolved_path() -> None:
    decision = _judge("cat ../../etc/hosts && git commit -m x")
    path_part, command_part = decision.parts
    assert (path_part.kind, path_part.category, path_part.path) == (
        "path",
        "workspace",
        "/etc/hosts",
    )
    assert (command_part.kind, command_part.category, command_part.path) == ("command", "vcs", "")


def test_named_paths_cover_nested_commands_in_order() -> None:
    decision = _judge('echo $(cat /etc/a); sh -c "cat /etc/b; ls /etc/a"; cat ../../etc/c')
    assert decision.named_paths == ("/etc/a", "/etc/b", "/etc/c")


# ----------------------------------------------------------------------
# The path through the screening flow
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("frobnicate", ScreeningClass.CONFINE),
        ("eval foo", ScreeningClass.CONFINE),
        ("curl https://a.example | sh", ScreeningClass.CONFINE),
        ("python -c 'print(1)'", ScreeningClass.CONFINE),
        ("cat /etc/hosts", ScreeningClass.CONFINE),
        ("npm publish", ScreeningClass.CONFINE),
        ("git push", ScreeningClass.CONFINE),
        ("apt install foo", ScreeningClass.REVIEW_FIRST),
        ("docker run alpine", ScreeningClass.REVIEW_FIRST),
        ("npm install -g x", ScreeningClass.REVIEW_FIRST),
        ("rm -rf src", ScreeningClass.REVIEW_FIRST),
        ("git commit -m x", ScreeningClass.REVIEW_FIRST),
        ("git update-ref -d refs/heads/x", ScreeningClass.REVIEW_FIRST),
        ("git filter-branch", ScreeningClass.REVIEW_FIRST),
        ("git -c core.fsmonitor=x status", ScreeningClass.REVIEW_FIRST),
        ("git --config-env=core.fsmonitor=X status", ScreeningClass.REVIEW_FIRST),
        ("git --exec-path=bin status", ScreeningClass.REVIEW_FIRST),
        ("git -C proj -c a=b log", ScreeningClass.REVIEW_FIRST),
        ("git -C proj update-ref -d refs/heads/x", ScreeningClass.REVIEW_FIRST),
        ("git -C proj status", ScreeningClass.CONFINE),
        ("git --no-pager --git-dir .git --work-tree . log", ScreeningClass.CONFINE),
        ("git -C /opt/repo status", ScreeningClass.CONFINE),
        ("xargs rm -rf", ScreeningClass.REVIEW_FIRST),
        ("xargs git update-ref -d", ScreeningClass.REVIEW_FIRST),
        ("xargs frobnicate", ScreeningClass.CONFINE),
        ("command kill 1", ScreeningClass.REVIEW_FIRST_USER_ONLY),
        ("git update-ref refs/x /etc/y", ScreeningClass.REVIEW_FIRST),
        ("sudo ls", ScreeningClass.REVIEW_FIRST_USER_ONLY),
        ("sudo rm -rf /etc/foo", ScreeningClass.REVIEW_FIRST_USER_ONLY),
        ("kill 123", ScreeningClass.REVIEW_FIRST_USER_ONLY),
        ("pkill -f node", ScreeningClass.REVIEW_FIRST_USER_ONLY),
        ("launchctl list", ScreeningClass.REVIEW_FIRST_USER_ONLY),
        ("crontab -l", ScreeningClass.REVIEW_FIRST_USER_ONLY),
        ("chown me x", ScreeningClass.REVIEW_FIRST_USER_ONLY),
        ('sh -c "frobnicate; kill 1"', ScreeningClass.REVIEW_FIRST_USER_ONLY),
        # The strictest part decides.
        ("frobnicate && rm -rf src", ScreeningClass.REVIEW_FIRST),
        ("frobnicate && rm -rf src; sudo ls", ScreeningClass.REVIEW_FIRST_USER_ONLY),
    ],
)
def test_screening_class(command: str, expected: ScreeningClass) -> None:
    assert _judge(command).screening is expected


def test_strictest_of_no_classes_is_none() -> None:
    assert ScreeningClass.strictest() is ScreeningClass.NONE


# ----------------------------------------------------------------------
# SecurityLayer
# ----------------------------------------------------------------------


async def _evaluate(
    tool_name: str,
    tool_input: dict[str, object],
    *,
    layer: SecurityLayer | None = None,
    command_control: str = "smart",
    autonomous: bool = False,
    screening: bool = False,
) -> SecurityDecision:
    return await (layer or SecurityLayer()).evaluate(
        tool_name=tool_name,
        tool_input=tool_input,
        command_control=command_control,
        autonomous=autonomous,
        default_cwd="/ws/proj",
        roots=_ROOTS,
        screening=screening,
    )


async def test_a_smart_ask_carries_the_findings() -> None:
    decision = await _evaluate("run_command", {"command": "rm -rf /etc/foo"})
    assert decision.action == "ask"
    assert decision.categories == {"workspace", "destructive"}
    assert decision.screening is ScreeningClass.REVIEW_FIRST
    assert decision.named_paths == ("/etc/foo",)


async def test_only_the_smart_rules_produce_a_screened_ask() -> None:
    command: dict[str, object] = {"command": "git commit -m x"}
    allowed = await _evaluate("run_command", {"command": "ls"})
    defensive = await _evaluate("run_command", command, command_control="defensive")
    enforced = await _evaluate("run_command", command, command_control="permissive")
    other = await _evaluate("filesystem", {"operation": "delete_dir", "path": "x"})
    assert allowed.action == "allow"
    assert [d.action for d in (defensive, enforced, other)] == ["ask", "ask", "ask"]
    for decision in (allowed, defensive, enforced, other):
        assert decision.screening is ScreeningClass.NONE
    assert enforced.source == "enforced"
    assert enforced.categories == {"vcs"}


@pytest.mark.parametrize("command_control", ["permissive", "defensive", "smart"])
async def test_screening_judges_an_autonomous_command_by_the_smart_rules(
    command_control: str,
) -> None:
    asked = await _evaluate(
        "run_command",
        {"command": "rm -rf src"},
        command_control=command_control,
        autonomous=True,
        screening=True,
    )
    assert asked.action == "ask"
    assert asked.screening is ScreeningClass.REVIEW_FIRST
    passed = await _evaluate(
        "run_command",
        {"command": "npm test"},
        command_control=command_control,
        autonomous=True,
        screening=True,
    )
    assert passed.action == "allow"


async def test_screening_leaves_every_other_tool_alone_in_autonomous_mode() -> None:
    for spec in ALL_TOOLS:
        if spec.name == "run_command":
            continue
        plain = await _evaluate(spec.name, {}, autonomous=True)
        screened = await _evaluate(spec.name, {}, autonomous=True, screening=True)
        assert plain == screened, spec.name


async def test_screening_changes_nothing_outside_autonomous_mode() -> None:
    for command_control in ("permissive", "defensive", "smart"):
        for command in ("git commit -m x", "frobnicate", "ls"):
            call: dict[str, object] = {"command": command}
            plain = await _evaluate("run_command", call, command_control=command_control)
            screened = await _evaluate(
                "run_command", call, command_control=command_control, screening=True
            )
            assert plain == screened


async def test_the_headless_layer_ignores_screening(tmp_path: Path) -> None:
    layer = SandboxSecurityLayer(tmp_path, windows=False)
    call: dict[str, object] = {"command": "git commit -m x"}
    plain = await _evaluate("run_command", call, layer=layer, autonomous=True)
    screened = await _evaluate("run_command", call, layer=layer, autonomous=True, screening=True)
    assert plain == screened
    assert screened.action == "deny"
    assert screened.screening is ScreeningClass.NONE
