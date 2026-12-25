"""Confined runs on Linux: ``bwrap`` and a seccomp filter (doc/COMMAND_SCREENING.md §5.3).

:class:`LinuxConfiner` turns a policy into a ``bwrap`` command line. The whole
file system is read-only inside the sandbox. On top of it come binds for the
writable folders, read-only binds for the protected places inside them, and
unreadable stand-ins for the sensitive paths. ``_inside.py`` runs first in the
sandbox, relays the proxy and starts the command under the filter that
:func:`~kodo.confine.seccomp_filter` builds.

``bwrap`` records nothing about what it blocked. The one thing found out here
is whether a protected place was created, replaced or moved during the run.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import platform
import secrets
import shlex
import shutil
import stat
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from ._confiner import KernelRecord, PreparedRun, ProxyAddress
from ._lists import (
    cache_paths,
    clip_target,
    is_under,
    protected_places,
    resolve_path,
    sensitive_paths,
    startup_paths,
)
from ._model import (
    Availability,
    BlockedAction,
    BlockedOperation,
    BlockSource,
    ConfinedRequest,
    ConfinePolicy,
    GrantKind,
)
from ._seccomp import seccomp_filter

__all__ = ["LinuxConfiner", "LinuxHost"]

_MECHANISM = "bwrap"
_HELPER = str(Path(__file__).with_name("_inside.py"))
_PROXY_URL = "http://127.0.0.1:3128"
_NO_PROXY = "localhost,127.0.0.1,::1"
_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")

_PROBE_SECONDS = 10.0
_PROBE_OK = "kodo-confine-ok"
#: Run folders of a server that died are removed after a day.
_STALE_SECONDS = 24 * 3600


def _read_setting(path: str) -> int | None:
    try:
        return int(Path(path).read_text(encoding="ascii"))
    except (OSError, ValueError):
        return None


def _user_id() -> int:
    # The type checker also looks at this file as Windows would.
    if sys.platform == "win32":
        return 0
    return os.getuid()


@dataclass(frozen=True)
class LinuxHost:
    """What the confiner needs to know about the machine.

    :meth:`detect` fills it in; a test passes its own.

    Attributes:
        bwrap (str): Path of the ``bwrap`` program, or ``""``.
        python (str): The interpreter that runs the helper in the sandbox.
        python_prefix (str): The folder that holds its standard library.
        machine (str): ``platform.machine()``.
        uid (int): The user's id, for ``/run/user/<uid>``.
        path_env (str): The value of ``PATH``.
        max_user_namespaces (int | None): ``user.max_user_namespaces``.
        userns_clone (int | None): Debian's ``kernel.unprivileged_userns_clone``.
        apparmor_restricts_userns (int | None): Ubuntu's
            ``kernel.apparmor_restrict_unprivileged_userns``.
        container (bool): Whether the server runs inside a container.
    """

    bwrap: str
    python: str
    python_prefix: str
    machine: str
    uid: int
    path_env: str = ""
    max_user_namespaces: int | None = None
    userns_clone: int | None = None
    apparmor_restricts_userns: int | None = None
    container: bool = False

    @classmethod
    def detect(cls) -> LinuxHost:
        """Read the facts from this machine.

        Returns:
            LinuxHost: The facts; a setting that is absent is ``None``.
        """
        return cls(
            bwrap=shutil.which("bwrap") or "",
            # The real file: a virtual environment's link may lie in a place
            # the sandbox changes.
            python=resolve_path(sys.executable),
            python_prefix=resolve_path(sys.base_prefix),
            machine=platform.machine(),
            uid=_user_id(),
            path_env=os.environ.get("PATH", ""),
            max_user_namespaces=_read_setting("/proc/sys/user/max_user_namespaces"),
            userns_clone=_read_setting("/proc/sys/kernel/unprivileged_userns_clone"),
            apparmor_restricts_userns=_read_setting(
                "/proc/sys/kernel/apparmor_restrict_unprivileged_userns"
            ),
            container=any(map(os.path.exists, ("/.dockerenv", "/run/.containerenv"))),
        )


class _Access(Enum):
    """What the sandbox shows at one path, until a deeper path says otherwise."""

    WRITE = "write"
    READ = "read"
    HIDDEN = "hidden"
    FRESH = "fresh"


@dataclass(frozen=True)
class _Features:
    """Parts of the command line that not every host can run.

    Attributes:
        disable_userns (bool): ``--disable-userns``, from bwrap 0.8.0. It
            writes a kernel setting, which many containers refuse. The seccomp
            filter covers the case without it.
        fresh_proc (bool): A ``/proc`` of the sandbox's own. Most containers
            refuse to mount one. The host's stays visible then: process names
            and command lines can be read, but not their files or memory,
            because the processes belong to another user namespace.
    """

    disable_userns: bool
    fresh_proc: bool


_Identity = tuple[int, int, int, str]


def _identity(path: str) -> _Identity | None:
    """What *path* is, without following a link; ``None`` when missing."""
    try:
        info = os.lstat(path)
        link = os.readlink(path) if stat.S_ISLNK(info.st_mode) else ""
    except OSError:
        return None
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), link


@dataclass
class _Run:
    """What has to be compared and removed after one run."""

    folder: Path
    watched: dict[str, _Identity | None] = field(default_factory=dict)
    placeholders: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Layout:
    """The file system of one run."""

    access: dict[str, _Access]
    hidden_paths: tuple[str, ...]
    watched: tuple[str, ...]
    placeholders: tuple[str, ...]


def _depth(path: str) -> int:
    return path.count(os.sep) if path != os.sep else 0


def _nearest(access: dict[str, _Access], path: str, itself: bool = False) -> _Access:
    """What applies at *path* because of the entries above it."""
    parent = path if itself and path in access else _parent_entry(access, path)
    return access[parent] if parent else _Access.READ


def _parent_entry(access: dict[str, _Access], path: str) -> str:
    """The deepest entry above *path*, or ``""``."""
    return max((p for p in access if p != path and is_under(path, p)), key=len, default="")


def _is_maskable(path: str) -> bool:
    # A link such as ~/.npmrc -> /dev/null must not take /dev/null away.
    return os.path.isdir(path) or os.path.isfile(path)


class LinuxConfiner:
    """Runs commands under ``bwrap``. Implements :class:`~kodo.confine.Confiner`."""

    __home: Path
    __host: LinuxHost
    __base: Path
    __features: _Features | None
    __runs: dict[str, _Run]

    def __init__(self, home: Path, host: LinuxHost | None = None) -> None:
        """Initialize the confiner. Touches nothing on disk.

        Args:
            home (Path): The user's home folder. The confiner keeps its
                working files in ``.kodo/confine`` below it, which no confined
                command can write to.
            host (LinuxHost | None): The machine; read from it when ``None``.
        """
        self.__home = home
        self.__host = LinuxHost.detect() if host is None else host
        self.__base = home / ".kodo" / "confine"
        self.__features = None
        self.__runs = {}

    def proxy_kind(self) -> str:
        """``"unix"``: the relay in the sandbox connects to a socket file."""
        return "unix"

    # ---------------------------------------------------------------- probe

    async def probe(self) -> Availability:
        """Run a command under the real flags and find out which of them work.

        The command also tries a write outside its workspace and a read of a
        hidden file. Confinement counts as available only if both fail.

        Returns:
            Availability: The answer. ``kernel_source`` is always ``False``.
        """
        self.__features = None
        try:
            reason = await self.__probe()
        except OSError as exc:
            reason = f"Kōdo could not test the sandbox: {exc}."
        if reason:
            return Availability(available=False, reason=reason)
        return Availability(available=True, mechanism=_MECHANISM)

    async def __probe(self) -> str:
        host = self.__host
        if not host.bwrap:
            return (
                "The program bwrap is not installed. Install the package bubblewrap "
                "to run commands in a sandbox."
            )
        if not seccomp_filter(host.machine):
            return f"Kōdo has no sandbox filter for the processor type {host.machine}."
        self.__prepare_base()
        self.__sweep()

        _, help_text, _ = await self.__run_probe((host.bwrap, "--help"))
        old = "--disable-userns" not in help_text or self.__is_setuid(host.bwrap)
        variants = [
            _Features(disable_userns=userns, fresh_proc=proc)
            for proc in (True, False)
            for userns in ((False,) if old else (True, False))
        ]
        error = ""
        for features in variants:
            self.__features = features
            error = await self.__try_features()
            if not error:
                return ""
        self.__features = None
        # The last variant asks for the least, so its error is the real obstacle.
        return self.__explain(error)

    async def __try_features(self) -> str:
        """Run the test command; return the error text, or ``""``."""
        folder = self.__base / f"probe-{secrets.token_hex(8)}"
        root = folder / "root"
        root.mkdir(parents=True)
        outside = folder / "outside"
        outside.write_text("", encoding="ascii")
        script = (
            f"(echo x >{shlex.quote(str(outside))}) 2>/dev/null && echo wrote-outside; "
            f"cat {shlex.quote(str(self.__base / 'empty-file'))} 2>/dev/null && echo read-hidden; "
            f"echo x >inside && echo {_PROBE_OK}"
        )
        request = ConfinedRequest(
            command=script,
            cwd=str(root),
            timeout=_PROBE_SECONDS,
            policy=ConfinePolicy(workspace_roots=(), scratch_dirs=(str(root),)),
        )
        prepared = await self.prepare(request, ProxyAddress())
        try:
            code, stdout, stderr = await self.__run_probe(prepared.argv)
        finally:
            await self.collect(prepared)
            _remove_folder(folder)
        if stdout.split() == [_PROBE_OK]:
            return ""
        return stderr.strip() or stdout.strip() or f"exit code {code}"

    async def __run_probe(self, argv: tuple[str, ...]) -> tuple[int | None, str, str]:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "LC_ALL": "C"},
        )
        try:
            out, err = await asyncio.wait_for(process.communicate(), _PROBE_SECONDS)
        except TimeoutError:
            return None, "", f"no answer within {_PROBE_SECONDS:g} seconds"
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        return process.returncode, out.decode(errors="replace"), err.decode(errors="replace")

    @staticmethod
    def __is_setuid(program: str) -> bool:
        try:
            return bool(os.stat(program).st_mode & stat.S_ISUID)
        except OSError:
            return False

    def __explain(self, error: str) -> str:
        """Turn the failure into a sentence for the user.

        The kernel settings come first: ``bwrap`` words the same cause
        differently in different versions.
        """
        host = self.__host
        detail = clip_target(error.splitlines()[-1] if error else "")
        if host.max_user_namespaces == 0:
            return (
                "This host does not allow user namespaces, which bwrap needs "
                "(user.max_user_namespaces is 0)."
            )
        if host.userns_clone == 0:
            return (
                "This host does not allow user namespaces for ordinary users, which bwrap "
                "needs (kernel.unprivileged_userns_clone is 0)."
            )
        # The program that bwrap was to start can fail with the same words.
        namespace_refused = (
            error.startswith("bwrap:")
            and "execvp" not in error
            and any(text in error.lower() for text in ("permission", "not permitted", "namespace"))
        )
        if namespace_refused and host.apparmor_restricts_userns == 1:
            return (
                "Ubuntu's AppArmor setting for user namespaces stops bwrap "
                "(kernel.apparmor_restrict_unprivileged_userns is 1). An administrator can "
                "install an AppArmor profile for bwrap or set it to 0."
            )
        if namespace_refused and host.container:
            return (
                "Kōdo runs in a container whose security profile does not let bwrap create "
                "the namespaces it needs."
            )
        return f"bwrap does not work on this host (it said: {detail})."

    # -------------------------------------------------------------- prepare

    async def prepare(self, request: ConfinedRequest, proxy: ProxyAddress) -> PreparedRun:
        """Build the ``bwrap`` command line for *request*.

        Creates a missing ``.kodo`` folder in each workspace root, and an empty
        placeholder for a granted path that does not exist: ``bwrap`` can only
        bind what is there.

        Args:
            request (ConfinedRequest): The command and its policy.
            proxy (ProxyAddress): The run's proxy; with an empty
                ``socket_path`` the command has no network at all.

        Returns:
            PreparedRun: What to spawn.

        Raises:
            RuntimeError: If confinement is not available on this host.
        """
        if self.__features is None:
            availability = await self.probe()
            if not availability.available:
                raise RuntimeError(availability.reason)
        features = self.__features
        assert features is not None

        self.__prepare_base()
        token = secrets.token_hex(8)
        run = _Run(folder=self.__base / f"run-{token}")
        run.folder.mkdir()
        self.__runs[token] = run

        policy = request.policy
        open_network = bool(policy.granted(GrantKind.NETWORK))
        socket_path = "" if open_network else proxy.socket_path
        layout = self.__layout(policy, socket_path)
        run.placeholders.extend(layout.placeholders)
        run.watched.update((path, _identity(path)) for path in layout.watched)

        argv = [self.__host.bwrap, "--new-session", "--die-with-parent", "--as-pid-1"]
        argv += ["--unshare-user", "--unshare-pid", "--unshare-ipc"]
        if not open_network:
            argv.append("--unshare-net")
        if features.disable_userns:
            argv.append("--disable-userns")
        argv += ["--cap-drop", "ALL", "--ro-bind", "/", "/", "--dev", "/dev"]
        if features.fresh_proc:
            argv += ["--proc", "/proc"]
        argv += self.__mounts(layout.access, run.folder)
        argv += ["--chdir", request.cwd, "--"]
        argv += [self.__host.python, "-I", "-S", _HELPER]
        argv += [seccomp_filter(self.__host.machine).hex(), socket_path]
        argv += ["/bin/sh", "-c", request.command]

        env: dict[str, str] = {}
        if socket_path:
            for name in _PROXY_VARIABLES:
                env[name] = env[name.lower()] = _PROXY_URL
            env["NO_PROXY"] = env["no_proxy"] = _NO_PROXY
        return PreparedRun(
            argv=tuple(argv),
            env=env,
            cwd=request.cwd,
            token=token,
            hidden_paths=layout.hidden_paths,
        )

    def __prepare_base(self) -> None:
        """Create the working folder and the two stand-ins for hidden paths."""
        self.__base.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = self.__base / "empty-folder"
        folder.mkdir(exist_ok=True)
        folder.chmod(0)
        file = self.__base / "empty-file"
        if not file.exists():
            file.touch()
        file.chmod(0)

    def __layout(self, policy: ConfinePolicy, socket_path: str) -> _Layout:
        """Decide what the sandbox shows at each path that is not plain read-only.

        Every path is resolved first: ``bwrap`` mounts on what a link points
        to, and the link itself stays an ordinary entry of its folder.
        """
        home = self.__home
        sensitive = {path: resolve_path(path) for path in sensitive_paths(home)}
        startup = tuple(map(resolve_path, startup_paths(home, self.__host.path_env)))
        scratch = tuple(map(resolve_path, policy.scratch_dirs))
        listed = tuple(sensitive.values()) + startup
        roots = tuple(
            root
            for root in map(resolve_path, policy.workspace_roots)
            if os.path.isdir(root) and not any(is_under(root, place) for place in listed)
        )
        write_grants, placeholders = self.__write_grants(policy)
        read_grants = tuple(map(resolve_path, policy.granted(GrantKind.READ_PATH)))

        writable = roots + tuple(filter(os.path.isdir, scratch)) + write_grants
        access = dict.fromkeys(writable, _Access.WRITE)
        watched = list(roots)
        for root in roots:
            with contextlib.suppress(OSError):
                os.mkdir(os.path.join(root, ".kodo"))
            git = os.path.join(root, ".git")
            watched += [git, *protected_places(root)]
            # A mount point cannot be renamed, so .git is bound onto itself.
            # As a file it names the real git folder, and so the real config.
            real_git = resolve_path(git)
            if _nearest(access, real_git) is _Access.WRITE:
                access[real_git] = _Access.WRITE if os.path.isdir(git) else _Access.READ
            for place in map(resolve_path, protected_places(root)):
                if _nearest(access, place) is _Access.WRITE:
                    access[place] = _Access.READ
        for place in startup + (self.__host.python_prefix, self.__host.python, _HELPER):
            if _nearest(access, place, itself=True) is _Access.WRITE:
                access[place] = _Access.READ
        watched += [p for p in listed if _nearest(access, p) is _Access.WRITE]

        hidden: list[str] = []
        for listed_path, place in sensitive.items():
            if not _is_maskable(place):
                continue
            if any(is_under(place, grant) for grant in read_grants):
                if _nearest(access, place, itself=True) is _Access.WRITE:
                    access[place] = _Access.READ
                continue
            # Not even a protected place may make an opening here: a cloned
            # repository can bring a .kodo that links to a credentials file.
            for inner in [p for p in access if is_under(p, place)]:
                del access[inner]
            access[place] = _Access.HIDDEN
            hidden.append(listed_path)
        access[f"/run/user/{self.__host.uid}"] = _Access.FRESH

        for place in read_grants + (self.__host.python_prefix, self.__host.python, _HELPER):
            if _nearest(access, place, itself=True) is _Access.HIDDEN:
                access[place] = _Access.READ
        for place in scratch + write_grants:
            if place in write_grants or os.path.isdir(place):
                access[place] = _Access.WRITE
        for place in write_grants:
            # Inside a writable folder a file is better left without a mount of
            # its own: programs replace a file by renaming a new one over it.
            if os.path.isfile(place) and _nearest(access, place) is _Access.WRITE:
                del access[place]
        if socket_path:
            access[resolve_path(socket_path)] = _Access.READ

        return _Layout(
            access={path: kind for path, kind in access.items() if os.path.exists(path)},
            hidden_paths=tuple(
                path for path in hidden if access.get(sensitive[path]) is _Access.HIDDEN
            ),
            watched=tuple(
                path
                for path in dict.fromkeys(watched)
                if not any(is_under(resolve_path(path), grant) for grant in write_grants)
                or path in roots
            ),
            placeholders=placeholders,
        )

    def __write_grants(self, policy: ConfinePolicy) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Resolve the granted paths; create what is missing.

        Whether a missing path is meant as a file or a folder is a guess: below
        the cache folders, and without a file extension, it is a folder.
        """
        caches = tuple(map(resolve_path, cache_paths(self.__home)))
        grants = tuple(map(resolve_path, policy.granted(GrantKind.WRITE_PATH)))
        created: list[str] = []
        for grant in grants:
            if os.path.lexists(grant):
                continue
            is_folder = any(is_under(grant, cache) for cache in caches) or not Path(grant).suffix
            missing = [
                str(parent)
                for parent in (Path(grant), *Path(grant).parents)
                if not os.path.lexists(parent)
            ]
            with contextlib.suppress(OSError):
                for parent in reversed(missing if is_folder else missing[1:]):
                    os.mkdir(parent)
                    created.append(parent)
                if not is_folder:
                    os.close(os.open(grant, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666))
                    created.append(grant)
        return grants, tuple(created)

    def __mounts(self, access: dict[str, _Access], folder: Path) -> list[str]:
        """The mount options, outer paths first: a later mount covers an earlier one."""
        argv: list[str] = []
        ordered = sorted(access, key=lambda path: (_depth(path), path))
        for path in ordered:
            kind = access[path]
            if kind is _Access.WRITE:
                argv += ["--bind", path, path]
            elif kind is _Access.READ:
                argv += ["--ro-bind", path, path]
            elif kind is _Access.FRESH:
                argv += ["--tmpfs", path]
            elif not self.__is_exposed(access, path):
                continue
            elif os.path.isfile(path):
                argv += ["--ro-bind", str(self.__base / "empty-file"), path]
            else:
                openings = [
                    p
                    for p in ordered
                    if access[p] is not _Access.HIDDEN and _parent_entry(access, p) == path
                ]
                argv += ["--ro-bind", self.__stand_in(folder, path, openings), path]
        return argv

    @staticmethod
    def __is_exposed(access: dict[str, _Access], path: str) -> bool:
        """Whether *path* would be visible without a stand-in of its own."""
        return _nearest(access, path) not in (_Access.HIDDEN, _Access.FRESH)

    def __stand_in(self, folder: Path, path: str, openings: list[str]) -> str:
        """The folder that is shown in place of the hidden folder *path*.

        Without openings that is the shared one with mode 0000. With openings
        (the session's scratch folder below ``~/.kodo/sessions``) it is a
        folder that can be passed through but not listed, which holds only the
        places the openings are mounted on.
        """
        if not openings:
            return str(self.__base / "empty-folder")
        top = folder / f"stand-in-{secrets.token_hex(4)}"
        top.mkdir()
        for opening in openings:
            place = top / os.path.relpath(opening, path)
            if os.path.isdir(opening):
                place.mkdir(parents=True, exist_ok=True)
            else:
                place.parent.mkdir(parents=True, exist_ok=True)
                place.touch()
        for parent, _, _ in os.walk(top, topdown=False):
            os.chmod(parent, 0o111)
        return str(top)

    def __sweep(self) -> None:
        """Remove run folders that a server which died left behind."""
        for old in (*self.__base.glob("run-*"), *self.__base.glob("probe-*")):
            with contextlib.suppress(OSError):
                if time.time() - old.stat().st_mtime > _STALE_SECONDS:
                    _remove_folder(old)

    # -------------------------------------------------------------- collect

    async def collect(self, prepared: PreparedRun) -> KernelRecord:
        """Compare the protected places with what they were before the run.

        Args:
            prepared (PreparedRun): What :meth:`prepare` returned.

        Returns:
            KernelRecord: ``read`` is always ``False``: Linux keeps no record
            of blocked actions that an ordinary user can read. ``blocked``
            holds an entry with source ``rules`` for each protected place that
            was created, replaced or removed.
        """
        run = self.__runs.pop(prepared.token, None)
        if run is None:
            return KernelRecord()
        blocked = tuple(
            BlockedAction(
                source=BlockSource.RULES,
                operation=BlockedOperation.FILE_WRITE,
                target=clip_target(path),
                detail=_describe_change(before, after),
            )
            for path, before in run.watched.items()
            if (after := _identity(path)) != before
        )
        _remove_redirects(run)
        self.__clean_up(run)
        return KernelRecord(read=False, blocked=_outermost(blocked))

    async def close(self) -> None:
        """Remove what runs without a :meth:`collect` left behind."""
        for run in list(self.__runs.values()):
            self.__clean_up(run)
        self.__runs.clear()

    @staticmethod
    def __clean_up(run: _Run) -> None:
        for path in reversed(run.placeholders):
            # A placeholder the command did not use goes away again.
            with contextlib.suppress(OSError):
                if os.path.isdir(path):
                    os.rmdir(path)
                elif os.path.getsize(path) == 0:
                    os.unlink(path)
        _remove_folder(run.folder)


def _remove_folder(folder: Path) -> None:
    # A stand-in cannot be listed until its mode is changed back.
    os.chmod(folder, 0o700)
    for parent, folders, _ in os.walk(folder):
        for name in folders:
            os.chmod(os.path.join(parent, name), 0o700)
    shutil.rmtree(folder, ignore_errors=True)


def _remove_redirects(run: _Run) -> None:
    """Take away a ``commondir`` file that appeared in a ``.git`` folder.

    It sends git to the settings of another folder, and git itself writes one
    only below ``.git/worktrees``. The next ``git status`` would follow it.
    """
    for path, before in run.watched.items():
        # When .git itself is new, the repository is the command's own.
        existed = run.watched.get(os.path.dirname(path)) is not None
        if before is None and existed and os.path.basename(path) == "commondir":
            with contextlib.suppress(OSError):
                os.unlink(path)


def _describe_change(before: _Identity | None, after: _Identity | None) -> str:
    if before is None:
        return "created during the run"
    return "removed or renamed during the run" if after is None else "replaced during the run"


def _outermost(blocked: Iterable[BlockedAction]) -> tuple[BlockedAction, ...]:
    """Drop entries inside a folder that is itself in the list."""
    entries = tuple(blocked)
    return tuple(
        entry
        for entry in entries
        if not any(
            other.target != entry.target and is_under(entry.target, other.target)
            for other in entries
        )
    )
