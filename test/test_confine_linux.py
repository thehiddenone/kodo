"""The bwrap command line, the seccomp program and the start-up test of ``LinuxConfiner``.

Nothing here needs Linux: ``bwrap`` is a shell script the tests write, and the
facts about the machine are passed in. Real confined runs are in
``test_confine_linux_run.py``.
"""

from __future__ import annotations

import dataclasses
import os
import platform
import stat
import struct
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import pytest

from kodo.confine import (
    BlockedAction,
    BlockSource,
    ConfinedRequest,
    ConfinePolicy,
    Grant,
    GrantKind,
    LinuxConfiner,
    LinuxHost,
    PreparedRun,
    ProxyAddress,
    seccomp_filter,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="bwrap takes POSIX paths")

_ALL_OPTIONS = "--disable-userns --perms --as-pid-1"
_MACHINE = "x86_64"


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Path]:
    folder = Path(os.path.realpath(tmp_path)) / "home"
    folder.mkdir()
    yield folder
    # pytest cannot remove a folder it may not list.
    for parent, names, _ in os.walk(folder / ".kodo/confine"):
        for name in names:
            os.chmod(os.path.join(parent, name), 0o700)


@pytest.fixture
def root(home: Path) -> Path:
    folder = home / "project"
    (folder / ".git" / "hooks").mkdir(parents=True)
    (folder / ".git" / "config").write_text("[core]\n")
    return folder


MakeHost = Callable[..., LinuxHost]


@pytest.fixture
def make_host(tmp_path: Path) -> MakeHost:
    """Builds a host whose ``bwrap`` fails with the given text for some options.

    The script answers a run it accepts with the last word of the command,
    which is what the start-up test's command prints when all is well.
    """

    def make(
        options: str = _ALL_OPTIONS, refused: dict[str, str] | None = None, **facts: object
    ) -> LinuxHost:
        refusals = "\n".join(
            f"    {option}) cat <<'EOF' >&2\n{text}\nEOF\n    exit 1;;"
            for option, text in (refused or {}).items()
        )
        program = tmp_path / "bin" / "bwrap"
        program.parent.mkdir(exist_ok=True)
        program.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = --help ]; then echo "{options}"; exit 0; fi\n'
            'for word in "$@"; do\n  case "$word" in\n'
            f"{refusals}\n    -) ;;\n  esac\ndone\n"
            'echo "${word##* }"\n'
        )
        program.chmod(0o755)
        host = LinuxHost(
            bwrap=str(program),
            python="/usr/bin/python3",
            python_prefix="/usr",
            machine=_MACHINE,
            uid=1000,
        )
        return dataclasses.replace(host, **facts)  # type: ignore[arg-type]

    return make


@pytest.fixture
async def confiner(home: Path, make_host: MakeHost) -> AsyncIterator[LinuxConfiner]:
    built = LinuxConfiner(home, make_host())
    assert (await built.probe()).available
    yield built
    await built.close()


def _request(root: Path, *grants: Grant, scratch: tuple[Path, ...] = ()) -> ConfinedRequest:
    policy = ConfinePolicy((str(root),), tuple(map(str, scratch)), grants)
    return ConfinedRequest("make test", str(root), 5, policy)


def _mounts(prepared: PreparedRun) -> list[tuple[str, str, str]]:
    """Every mount as (option, source, path), in order; the source is "" for a tmpfs."""
    words = list(prepared.argv[: prepared.argv.index("--")])
    found = []
    while words:
        word = words.pop(0)
        if word in ("--bind", "--ro-bind"):
            found.append((word, words.pop(0), words.pop(0)))
        elif word in ("--tmpfs", "--dev", "--proc"):
            found.append((word, "", words.pop(0)))
    return found


def _final(prepared: PreparedRun, path: Path | str) -> tuple[str, str]:
    """The mount that decides what the command sees at *path*: the last one above it."""
    text = str(path)
    option, source, _ = [
        m for m in _mounts(prepared) if m[2] == "/" or text == m[2] or text.startswith(m[2] + "/")
    ][-1]
    return option, source


def _is_writable(prepared: PreparedRun, path: Path | str) -> bool:
    return _final(prepared, path)[0] == "--bind"


def _is_hidden(prepared: PreparedRun, path: Path) -> bool:
    """Whether *path* shows a stand-in with no read permission."""
    option, source = _final(prepared, path)
    return (
        option == "--ro-bind"
        and source not in ("/", str(path))
        and not stat.S_IMODE(os.stat(source).st_mode) & 0o444
    )


async def test_command_line_isolates_and_runs_the_helper(
    confiner: LinuxConfiner, root: Path
) -> None:
    prepared = await confiner.prepare(_request(root), ProxyAddress(socket_path="/tmp/p.sock"))

    options = prepared.argv[: prepared.argv.index("--")]
    for flag in (
        "--new-session",
        "--die-with-parent",
        "--as-pid-1",
        "--unshare-user",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-net",
        "--disable-userns",
    ):
        assert flag in options
    assert options[options.index("--cap-drop") + 1] == "ALL"
    assert options[options.index("--chdir") + 1] == str(root)
    assert _mounts(prepared)[0] == ("--ro-bind", "/", "/")

    inner = prepared.argv[prepared.argv.index("--") + 1 :]
    assert inner[:3] == ("/usr/bin/python3", "-I", "-S")
    assert Path(inner[3]).is_file()
    assert bytes.fromhex(inner[4]) == seccomp_filter(_MACHINE)
    assert inner[5:] == ("/tmp/p.sock", "/bin/sh", "-c", "make test")
    assert prepared.cwd == str(root)


async def test_only_roots_and_scratch_folders_are_writable(
    confiner: LinuxConfiner, home: Path, root: Path
) -> None:
    scratch = home / "tmp"
    scratch.mkdir()
    prepared = await confiner.prepare(_request(root, scratch=(scratch,)), ProxyAddress())

    assert _is_writable(prepared, root / "src/x")
    assert _is_writable(prepared, root / ".git/index")
    assert _is_writable(prepared, scratch / "x")
    assert not _is_writable(prepared, home / "x")
    assert not _is_writable(prepared, "/etc/x")


async def test_protected_places_are_read_only(confiner: LinuxConfiner, root: Path) -> None:
    prepared = await confiner.prepare(_request(root), ProxyAddress())

    assert (root / ".kodo").is_dir(), "a missing .kodo is created, so that it can be bound"
    for place in (".kodo/kodo.md", ".git/hooks/pre-commit", ".git/config"):
        assert not _is_writable(prepared, root / place), place
    # A mount point cannot be renamed.
    assert ("--bind", str(root / ".git"), str(root / ".git")) in _mounts(prepared)


async def test_git_file_of_a_worktree_is_read_only(confiner: LinuxConfiner, home: Path) -> None:
    tree = home / "tree"
    tree.mkdir()
    (tree / ".git").write_text("gitdir: elsewhere\n")

    prepared = await confiner.prepare(_request(tree), ProxyAddress())

    assert not _is_writable(prepared, tree / ".git")


async def test_git_link_does_not_open_its_target(confiner: LinuxConfiner, home: Path) -> None:
    project, real = home / "linked", home / "real.git"
    project.mkdir()
    (real / "hooks").mkdir(parents=True)
    (project / ".git").symlink_to(real)

    prepared = await confiner.prepare(_request(project), ProxyAddress())

    assert not _is_writable(prepared, real / "index")


async def test_sensitive_paths_are_hidden(confiner: LinuxConfiner, home: Path, root: Path) -> None:
    (home / ".ssh").mkdir()
    (home / ".netrc").write_text("secret")

    prepared = await confiner.prepare(_request(root), ProxyAddress())

    assert _is_hidden(prepared, home / ".ssh")
    assert _is_hidden(prepared, home / ".netrc")
    assert set(prepared.hidden_paths) == {str(home / ".ssh"), str(home / ".netrc")}


async def test_sensitive_link_hides_what_it_points_to(
    confiner: LinuxConfiner, home: Path, root: Path
) -> None:
    (home / "dotfiles/aws").mkdir(parents=True)
    (home / ".aws").symlink_to(home / "dotfiles/aws")
    (home / ".npmrc").symlink_to("/dev/null")

    prepared = await confiner.prepare(_request(root), ProxyAddress())

    assert _is_hidden(prepared, home / "dotfiles/aws")
    assert prepared.hidden_paths == (str(home / ".aws"),)
    assert not any(path == "/dev/null" for _, _, path in _mounts(prepared))


async def test_scratch_folder_below_a_hidden_one_stays_writable(
    confiner: LinuxConfiner, home: Path, root: Path
) -> None:
    sessions = home / ".kodo/sessions"
    scratch = sessions / "one/scratch"
    scratch.mkdir(parents=True)
    (sessions / "two").mkdir()

    prepared = await confiner.prepare(_request(root, scratch=(scratch,)), ProxyAddress())

    assert _is_writable(prepared, scratch / "x")
    assert _is_hidden(prepared, sessions / "two")
    _, stand_in = _final(prepared, sessions / "two")
    # bwrap needs the mount point to exist, and nothing else may show.
    assert (Path(stand_in) / "one/scratch").is_dir()
    assert not (Path(stand_in) / "two").exists()


async def test_start_up_files_inside_a_root_are_read_only(home: Path, make_host: MakeHost) -> None:
    config = home / ".config"
    (config / "fish").mkdir(parents=True)
    tools = config / "tools/bin"
    tools.mkdir(parents=True)
    confiner = LinuxConfiner(home, make_host(path_env=f"/usr/bin:{tools}"))

    prepared = await confiner.prepare(_request(config), ProxyAddress())

    assert _is_writable(prepared, config / "x")
    assert not _is_writable(prepared, config / "fish/config.fish")
    assert not _is_writable(prepared, tools / "x")


@pytest.mark.parametrize("place", [".kodo/agents", ".ssh/keys"])
async def test_root_inside_a_listed_place_is_not_writable(
    confiner: LinuxConfiner, home: Path, place: str
) -> None:
    (home / place).mkdir(parents=True)

    prepared = await confiner.prepare(_request(home / place), ProxyAddress())

    assert not _is_writable(prepared, home / place / "x")


async def test_protected_place_that_links_to_a_secret_does_not_open_it(
    confiner: LinuxConfiner, home: Path
) -> None:
    config = home / ".config"
    (config / "gh").mkdir(parents=True)
    (config / "gh/hosts.yml").write_text("token")
    (config / ".kodo").symlink_to(config / "gh/hosts.yml")

    prepared = await confiner.prepare(_request(config), ProxyAddress())

    assert _is_hidden(prepared, config / "gh/hosts.yml") or _is_hidden(prepared, config / "gh")
    assert _final(prepared, config / "gh/hosts.yml")[1] != str(config / "gh/hosts.yml")


async def test_interpreter_in_a_hidden_place_stays_reachable(
    home: Path, root: Path, make_host: MakeHost
) -> None:
    prefix = home / ".kodo/dev/python"
    (prefix / "bin").mkdir(parents=True)
    python = prefix / "bin/python3"
    python.touch()
    confiner = LinuxConfiner(home, make_host(python=str(python), python_prefix=str(prefix)))

    prepared = await confiner.prepare(_request(root), ProxyAddress())

    assert _final(prepared, python) == ("--ro-bind", str(prefix))
    assert _is_hidden(prepared, home / ".kodo/dev/secret")


async def test_interpreter_in_a_writable_place_is_read_only(
    home: Path, root: Path, make_host: MakeHost
) -> None:
    prefix = home / ".local/share/uv/python/3.12"
    prefix.mkdir(parents=True)
    confiner = LinuxConfiner(home, make_host(python_prefix=str(prefix)))
    grant = Grant(GrantKind.WRITE_PATH, str(home / ".local/share/uv"))

    prepared = await confiner.prepare(_request(root, grant), ProxyAddress())

    assert _is_writable(prepared, home / ".local/share/uv/x")
    assert not _is_writable(prepared, prefix / "lib/os.py")


async def test_write_grant_opens_exactly_the_path(
    confiner: LinuxConfiner, home: Path, root: Path
) -> None:
    cache = home / ".cache/pip"
    cache.mkdir(parents=True)

    prepared = await confiner.prepare(
        _request(root, Grant(GrantKind.WRITE_PATH, str(cache))), ProxyAddress()
    )

    assert _is_writable(prepared, cache / "x")
    assert not _is_writable(prepared, home / ".cache/x")


async def test_granted_git_config_has_no_mount_of_its_own(
    confiner: LinuxConfiner, root: Path
) -> None:
    config = root / ".git/config"

    prepared = await confiner.prepare(
        _request(root, Grant(GrantKind.WRITE_PATH, str(config))), ProxyAddress()
    )

    # git replaces the file by renaming a new one over it, which a mount
    # point refuses.
    assert _is_writable(prepared, config)
    assert all(path != str(config) for _, _, path in _mounts(prepared))
    assert not _is_writable(prepared, root / ".git/hooks/x")

    replacement = root / ".git/config.lock"
    replacement.write_text("new")
    replacement.replace(config)
    assert (await confiner.collect(prepared)).blocked == ()


async def test_unused_placeholder_of_a_missing_grant_is_removed(
    confiner: LinuxConfiner, home: Path, root: Path
) -> None:
    cache, note = home / ".npm/_cacache", home / "notes/today.md"
    grants = [Grant(GrantKind.WRITE_PATH, str(path)) for path in (cache, note)]

    prepared = await confiner.prepare(_request(root, *grants), ProxyAddress())

    assert _is_writable(prepared, cache) and cache.is_dir()
    assert _is_writable(prepared, note) and note.is_file()
    (cache / "entry").write_text("x")
    await confiner.collect(prepared)
    assert (cache / "entry").exists()
    assert not note.parent.exists()


async def test_read_grant_uncovers_one_path(
    confiner: LinuxConfiner, home: Path, root: Path
) -> None:
    (home / ".ssh").mkdir()
    (home / ".ssh/config").write_text("Host x")
    (home / ".aws").mkdir()

    file_grant = await confiner.prepare(
        _request(root, Grant(GrantKind.READ_PATH, str(home / ".ssh/config"))), ProxyAddress()
    )
    folder_grant = await confiner.prepare(
        _request(root, Grant(GrantKind.READ_PATH, str(home / ".ssh"))), ProxyAddress()
    )

    assert _final(file_grant, home / ".ssh/config")[1] == str(home / ".ssh/config")
    assert _is_hidden(file_grant, home / ".ssh/id_rsa")
    assert set(file_grant.hidden_paths) == {str(home / ".ssh"), str(home / ".aws")}
    assert _final(folder_grant, home / ".ssh/id_rsa") == ("--ro-bind", "/")
    assert folder_grant.hidden_paths == (str(home / ".aws"),)


async def test_proxy_variables_point_at_the_relay(confiner: LinuxConfiner, root: Path) -> None:
    prepared = await confiner.prepare(_request(root), ProxyAddress(socket_path="/tmp/p.sock"))

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        assert prepared.env[name] == prepared.env[name.lower()] == "http://127.0.0.1:3128"
    assert prepared.env["NO_PROXY"] == prepared.env["no_proxy"] == "localhost,127.0.0.1,::1"
    assert confiner.proxy_kind() == "unix"


async def test_network_grant_keeps_the_host_network(confiner: LinuxConfiner, root: Path) -> None:
    prepared = await confiner.prepare(
        _request(root, Grant(GrantKind.NETWORK)), ProxyAddress(socket_path="/tmp/p.sock")
    )

    assert "--unshare-net" not in prepared.argv
    assert "/tmp/p.sock" not in prepared.argv
    assert prepared.env == {}


async def test_collect_reports_a_changed_protected_place(
    confiner: LinuxConfiner, home: Path, root: Path
) -> None:
    fresh = home / "fresh"
    fresh.mkdir()
    policy = ConfinePolicy((str(root), str(fresh)))
    request = ConfinedRequest("true", str(root), 5, policy)

    untouched = await confiner.prepare(request, ProxyAddress())
    (root / ".git/index").write_text("x")
    record = await confiner.collect(untouched)
    assert (record.read, record.blocked) == (False, ())

    changed = await confiner.prepare(request, ProxyAddress())
    (fresh / ".git/hooks").mkdir(parents=True)
    (root / ".git/hooks").rename(root / "old")
    (root / ".git/hooks").mkdir()
    blocked = (await confiner.collect(changed)).blocked

    assert {(entry.target, entry.detail) for entry in blocked} == {
        (str(fresh / ".git"), "created during the run"),
        (str(root / ".git/hooks"), "replaced during the run"),
    }
    assert all(isinstance(e, BlockedAction) and e.source is BlockSource.RULES for e in blocked)


async def test_nothing_is_left_after_a_run(confiner: LinuxConfiner, home: Path, root: Path) -> None:
    scratch = home / ".kodo/sessions/one/scratch"
    scratch.mkdir(parents=True)
    before = sorted((home / ".kodo/confine").iterdir())

    collected = await confiner.prepare(_request(root, scratch=(scratch,)), ProxyAddress())
    await confiner.collect(collected)
    assert sorted((home / ".kodo/confine").iterdir()) == before

    await confiner.prepare(_request(root, scratch=(scratch,)), ProxyAddress())
    await confiner.close()
    assert sorted((home / ".kodo/confine").iterdir()) == before


# ------------------------------------------------------------- start-up test

# Recorded on 2026-12-24 from bwrap 0.6.1 (Ubuntu 22.04), 0.9.0 (Ubuntu 24.04)
# and 0.12.0 (Debian 12, Amazon Linux 2023) in Docker.
_NO_NAMESPACE = (
    "bwrap: No permissions to create a new namespace, likely because the kernel does not "
    "allow non-privileged user namespaces. On e.g. debian this can be enabled with "
    "'sysctl kernel.unprivileged_userns_clone=1'."
)
_NO_NAMESPACE_061 = _NO_NAMESPACE.replace("create a new", "create new")
_NO_PROC = "bwrap: Can't mount proc on /proc: Operation not permitted"
_NO_SYSCTL = "bwrap: cannot open /proc/sys/user/max_user_namespaces: Read-only file system"
_NO_ROOM = (
    "bwrap: Creating new namespace failed: nesting depth or /proc/sys/user/max_*_namespaces "
    "exceeded (ENOSPC)"
)
_NO_ROOM_061 = "bwrap: Creating new namespace failed: No space left on device"
# Both on a stock Ubuntu 24.04 (kernel 6.8), without and with --unshare-net.
_NO_UID_MAP = "bwrap: setting up uid map: Permission denied"
_NO_LOOPBACK = "bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted"


@pytest.mark.parametrize(
    ("error", "facts", "expected"),
    [
        (_NO_NAMESPACE, {"container": True}, "container"),
        (_NO_NAMESPACE_061, {"container": True}, "container"),
        (_NO_UID_MAP, {"apparmor_restricts_userns": 1}, "AppArmor"),
        (_NO_LOOPBACK, {"apparmor_restricts_userns": 1}, "AppArmor"),
        (_NO_ROOM, {"max_user_namespaces": 0}, "user.max_user_namespaces is 0"),
        (_NO_ROOM_061, {"max_user_namespaces": 0}, "user.max_user_namespaces is 0"),
        (_NO_NAMESPACE, {"userns_clone": 0}, "kernel.unprivileged_userns_clone is 0"),
        ("bwrap: something new", {}, "bwrap: something new"),
        ("bwrap: execvp /x/python: Permission denied", {"container": True}, "/x/python"),
    ],
)
async def test_probe_explains_the_known_failures(
    home: Path, make_host: MakeHost, error: str, facts: dict[str, object], expected: str
) -> None:
    host = make_host(refused={"--unshare-user": error}, **facts)

    answer = await LinuxConfiner(home, host).probe()

    assert not answer.available
    assert expected in answer.reason
    assert not answer.kernel_source


async def test_probe_without_bwrap_names_the_package(home: Path, make_host: MakeHost) -> None:
    answer = await LinuxConfiner(home, make_host(bwrap="")).probe()

    assert not answer.available
    assert "bubblewrap" in answer.reason


async def test_probe_on_an_unknown_processor(home: Path, make_host: MakeHost) -> None:
    answer = await LinuxConfiner(home, make_host(machine="riscv64")).probe()

    assert not answer.available
    assert "riscv64" in answer.reason


async def test_probe_does_not_trust_a_bwrap_that_confines_nothing(
    home: Path, make_host: MakeHost
) -> None:
    host = make_host()
    Path(host.bwrap).write_text(
        '#!/bin/sh\n[ "$1" = --help ] && exit 0\nfor word in "$@"; do :; done\n'
        'cd "$(mktemp -d)" && eval "$word"\n'
    )

    assert not (await LinuxConfiner(home, host).probe()).available


async def test_prepare_refuses_where_the_probe_failed(
    home: Path, root: Path, make_host: MakeHost
) -> None:
    with pytest.raises(RuntimeError, match="bubblewrap"):
        await LinuxConfiner(home, make_host(bwrap="")).prepare(_request(root), ProxyAddress())


@pytest.mark.parametrize(
    ("options", "refused", "disable_userns", "fresh_proc"),
    [
        (_ALL_OPTIONS, {}, True, True),
        ("--perms", {}, False, True),
        (_ALL_OPTIONS, {"--disable-userns": _NO_SYSCTL}, False, True),
        (_ALL_OPTIONS, {"--proc": _NO_PROC}, True, False),
        (_ALL_OPTIONS, {"--proc": _NO_PROC, "--disable-userns": _NO_SYSCTL}, False, False),
    ],
)
async def test_options_the_host_refuses_are_left_out(
    home: Path,
    root: Path,
    make_host: MakeHost,
    options: str,
    refused: dict[str, str],
    disable_userns: bool,
    fresh_proc: bool,
) -> None:
    confiner = LinuxConfiner(home, make_host(options, refused))
    assert (await confiner.probe()).available

    prepared = await confiner.prepare(_request(root), ProxyAddress())

    assert ("--disable-userns" in prepared.argv) is disable_userns
    assert ("--proc" in prepared.argv) is fresh_proc


def test_detect_describes_this_machine() -> None:
    host = LinuxHost.detect()

    assert Path(host.python).is_file()
    assert Path(host.python_prefix).is_dir()
    assert host.machine == platform.machine()


# ----------------------------------------------------------- seccomp program

_ALLOW = 0x7FFF0000
_KILL = 0x80000000
_EPERM = 0x00050001
_ENOSYS = 0x00050026
_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}
#: Numbers from the kernel's syscall_64.tbl and asm-generic/unistd.h.
_NUMBERS: dict[str, dict[str, int]] = {
    "x86_64": {
        "read": 0,
        "openat": 257,
        "execve": 59,
        "connect": 42,
        "clone": 56,
        "socket": 41,
        "socketpair": 53,
        "unshare": 272,
        "setns": 308,
        "mount": 165,
        "umount2": 166,
        "pivot_root": 155,
        "ptrace": 101,
        "process_vm_writev": 311,
    },
    "aarch64": {
        "read": 63,
        "openat": 56,
        "execve": 221,
        "connect": 203,
        "clone": 220,
        "socket": 198,
        "socketpair": 199,
        "unshare": 97,
        "setns": 268,
        "mount": 40,
        "umount2": 39,
        "pivot_root": 41,
        "ptrace": 117,
        "process_vm_writev": 271,
    },
}
_COMMON = {
    "io_uring_setup": 425,
    "io_uring_enter": 426,
    "io_uring_register": 427,
    "open_tree": 428,
    "move_mount": 429,
    "fsopen": 430,
    "fsconfig": 431,
    "fsmount": 432,
    "fspick": 433,
    "clone3": 435,
    "mount_setattr": 442,
}


def _judge(program: bytes, arch: int, number: int, *args: int) -> int:
    """Run *program* the way the kernel does and return its answer."""
    padded = [*args, *([0] * (6 - len(args)))]
    data = struct.pack("<IIQ6Q", number, arch, 0, *padded)
    code = [struct.unpack("=HBBI", program[i : i + 8]) for i in range(0, len(program), 8)]
    position, value = 0, 0
    while True:
        operation, if_true, if_false, constant = code[position]
        position += 1
        if operation == 0x20:
            value = struct.unpack_from("<I", data, constant)[0]
        elif operation == 0x54:
            value &= constant
        elif operation == 0x06:
            return int(constant)
        else:
            taken = {
                0x15: value == constant,
                0x35: value >= constant,
                0x45: bool(value & constant),
            }[operation]
            position += if_true if taken else if_false


@pytest.fixture(params=sorted(_ARCH))
def call(request: pytest.FixtureRequest) -> Callable[..., int]:
    """Judges a system call by name on one architecture."""
    machine: str = request.param
    program = seccomp_filter(machine)
    assert program and len(program) % 8 == 0
    numbers = _NUMBERS[machine] | _COMMON
    return lambda name, *args: _judge(program, _ARCH[machine], numbers[name], *args)


@pytest.mark.parametrize(
    "name",
    [
        *("unshare", "setns", "mount", "umount2", "pivot_root", "ptrace", "process_vm_writev"),
        *(name for name in _COMMON if name != "clone3"),
    ],
)
def test_filter_refuses(call: Callable[..., int], name: str) -> None:
    assert call(name) == _EPERM


def test_filter_leaves_ordinary_calls_alone(call: Callable[..., int]) -> None:
    for name in ("read", "openat", "execve", "connect"):
        assert call(name) == _ALLOW


def test_filter_refuses_only_namespace_flags_of_clone(call: Callable[..., int]) -> None:
    fork, thread = 0x01200011, 0x003D0F00
    assert call("clone", fork) == _ALLOW
    assert call("clone", thread) == _ALLOW
    # NEWNS, NEWCGROUP, NEWUTS, NEWIPC, NEWUSER, NEWPID, NEWNET
    for flag in (0x20000, 0x2000000, 0x4000000, 0x8000000, 0x10000000, 0x20000000, 0x40000000):
        assert call("clone", fork | flag) == _EPERM
    assert call("clone3") == _ENOSYS


def test_filter_refuses_unix_sockets_but_not_stream_pairs(call: Callable[..., int]) -> None:
    unix, inet, inet6, vsock = 1, 2, 10, 40
    stream, datagram, raw, seqpacket, cloexec = 1, 2, 3, 5, 0o2000000
    assert call("socket", unix, stream) == _EPERM
    assert call("socket", vsock, stream) == _EPERM
    assert call("socket", inet, stream) == call("socket", inet6, datagram) == _ALLOW
    # The kernel looks only at the low half of the argument.
    assert call("socket", unix | 1 << 32, stream) == _EPERM

    assert call("socketpair", unix, stream | cloexec) == _ALLOW
    assert call("socketpair", unix, seqpacket) == _ALLOW
    assert call("socketpair", unix, datagram | cloexec) == _EPERM
    assert call("socketpair", unix, raw) == _EPERM


def test_filter_refuses_other_architectures() -> None:
    i386, arm = 0x40000003, 0x40000028
    assert _judge(seccomp_filter("x86_64"), i386, 0) == _KILL
    assert _judge(seccomp_filter("aarch64"), arm, 0) == _KILL
    # x32 shares the architecture value of x86_64 and sets a bit in the number.
    assert _judge(seccomp_filter("x86_64"), _ARCH["x86_64"], 0x40000000 | 41, 1) == _ENOSYS


def test_no_filter_for_an_unknown_machine() -> None:
    assert seccomp_filter("riscv64") == b""
