"""Who may give which grant: :func:`kodo.confine.check_grant`."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from kodo.confine import (
    DETAIL_KODO_PORT,
    DETAIL_LOCAL_ADDRESS,
    DETAIL_UNSUPPORTED,
    BlockedAction,
    BlockedOperation,
    BlockSource,
    Grant,
    GrantCheck,
    GrantKind,
    GrantStanding,
    cache_folder,
    cache_paths,
    check_grant,
    protected_places,
    sensitive_paths,
    startup_paths,
)

_WRITE = BlockedOperation.FILE_WRITE
_READ = BlockedOperation.FILE_READ
_NET = BlockedOperation.NETWORK


@pytest.fixture
def home(tmp_path: Path) -> Path:
    folder = tmp_path / "home"
    (folder / "ws" / ".git").mkdir(parents=True)
    return folder.resolve()


def _blocked(
    target: str | Path,
    operation: BlockedOperation = _WRITE,
    source: BlockSource = BlockSource.KERNEL,
    detail: str = "",
) -> BlockedAction:
    return BlockedAction(source, operation, str(target), detail=detail)


def _refused(target: str, detail: str = "CONNECT") -> BlockedAction:
    return _blocked(target, _NET, BlockSource.PROXY, detail)


def _check(
    home: Path,
    kind: GrantKind,
    target: str | Path = "",
    *blocked: BlockedAction,
    path_env: str = "",
    platform: str = "darwin",
) -> GrantCheck:
    return check_grant(
        Grant(kind, str(target)),
        blocked,
        home=home,
        workspace_roots=[str(home / "ws")],
        scratch_dirs=[str(home / ".kodo" / "sessions" / "s1" / "scratch")],
        path_env=path_env,
        platform=platform,
    )


# -- hosts --------------------------------------------------------------------


def test_a_recorded_public_host_is_for_the_expert(home: Path) -> None:
    result = _check(home, GrantKind.HOST, "Example.COM.:443", _refused("example.com:443"))
    assert result.standing is GrantStanding.EXPERT
    assert result.expert_may and result.possible
    assert result.grant == Grant(GrantKind.HOST, "example.com:443")


@pytest.mark.parametrize(
    "target, entry",
    [
        ("example.com:443", _refused("example.com:80")),
        ("example.com:443", _refused("www.example.com:443")),
        ("example.com", _refused("example.com:443")),
        ("example.com:443", _blocked("example.com:443", _NET, BlockSource.OUTPUT)),
        ("example.com:443", _blocked("port 443", _NET, BlockSource.KERNEL)),
        ("example.com:21", _refused("example.com:21", DETAIL_UNSUPPORTED)),
    ],
)
def test_a_host_the_proxy_did_not_record_is_for_nobody(
    home: Path, target: str, entry: BlockedAction
) -> None:
    result = _check(home, GrantKind.HOST, target, entry)
    assert result.standing is GrantStanding.UNLISTED
    assert not result.possible


@pytest.mark.parametrize("kind", [GrantKind.HOST, GrantKind.LOCAL_HOST])
@pytest.mark.parametrize(
    "target",
    [
        "localhost:3000",
        "app.localhost:3000",
        "127.0.0.1:3000",
        "127.1:3000",
        "2130706433:3000",
        "0x7f000001:3000",
        "[::1]:3000",
        "[::ffff:10.0.0.1]:80",
        "192.168.1.4:80",
        "169.254.169.254:80",
        "metadata.google.internal:80",
        "nas.local:80",
        "intranet:80",
    ],
)
def test_a_local_target_becomes_a_local_host_grant_for_the_user(
    home: Path, kind: GrantKind, target: str
) -> None:
    result = _check(home, kind, target, _refused(target))
    assert result.standing is GrantStanding.USER
    assert result.grant.kind is GrantKind.LOCAL_HOST


def test_a_public_name_that_led_to_a_local_address_is_for_the_user(home: Path) -> None:
    entry = _refused("git.example.com:443", DETAIL_LOCAL_ADDRESS)
    result = _check(home, GrantKind.HOST, "git.example.com:443", entry)
    assert result.standing is GrantStanding.USER
    assert result.grant == Grant(GrantKind.LOCAL_HOST, "git.example.com:443")


def test_local_host_for_a_public_host_becomes_host(home: Path) -> None:
    result = _check(home, GrantKind.LOCAL_HOST, "example.com:443", _refused("example.com:443"))
    assert result.grant.kind is GrantKind.HOST


def test_a_port_of_kodo_is_never_opened(home: Path) -> None:
    entry = _refused("localhost:8042", DETAIL_KODO_PORT)
    result = _check(home, GrantKind.LOCAL_HOST, "localhost:8042", entry)
    assert result.standing is GrantStanding.NEVER


# -- paths --------------------------------------------------------------------


def _cache_names(home: Path) -> list[str]:
    return [os.path.relpath(path, home) for path in cache_paths(home)]


@pytest.mark.parametrize("name", _cache_names(Path("/h")))
def test_the_expert_may_open_a_cache_file_its_folder_or_the_cache(home: Path, name: str) -> None:
    file = home / name / "a" / "b" / "c.lock"
    entry = _blocked(file)
    cache = cache_folder(str(file), home)
    for target in (file, file.parent, Path(cache)):
        assert _check(home, GrantKind.WRITE_PATH, target, entry).expert_may, target
    above = _check(home, GrantKind.WRITE_PATH, Path(cache).parent, entry)
    assert not above.possible
    read = _blocked(file, _READ)
    assert not _check(home, GrantKind.READ_PATH, cache, read).possible


def test_a_shared_cache_folder_is_not_opened_as_a_whole(home: Path) -> None:
    for shared in (home / ".cache", home / "Library" / "Caches"):
        assert cache_folder(str(shared / "tool" / "a" / "b"), home) == str(shared / "tool")
        assert cache_folder(str(shared), home) == ""
    assert cache_folder(str(home / "Documents" / "x"), home) == ""


def test_an_output_entry_supports_a_path_grant(home: Path) -> None:
    file = home / ".cache" / "x"
    entry = _blocked(file, _READ, BlockSource.OUTPUT)
    assert _check(home, GrantKind.WRITE_PATH, file, entry).expert_may
    kernel_read = _blocked(file, _READ)
    assert not _check(home, GrantKind.WRITE_PATH, file, kernel_read).possible


def test_a_path_outside_the_cache_list_is_for_the_user(home: Path) -> None:
    file = home / "Documents" / "x.txt"
    result = _check(home, GrantKind.WRITE_PATH, file, _blocked(file))
    assert result.standing is GrantStanding.USER


def test_unlisted_and_relative_paths_are_for_nobody(home: Path) -> None:
    entry = _blocked(home / ".cache" / "a")
    for target in (home / ".cache" / "b", ".cache/a"):
        result = _check(home, GrantKind.WRITE_PATH, target, entry)
        assert result.standing is GrantStanding.UNLISTED


@pytest.mark.parametrize("kind", [GrantKind.WRITE_PATH, GrantKind.READ_PATH, GrantKind.SOCKET])
def test_nothing_opens_the_kodo_folder(home: Path, kind: GrantKind) -> None:
    kodo = home / ".kodo"
    for target in (kodo, kodo / "etc" / "settings.json", kodo / "kodo.md", home, home.parent):
        entries = (_blocked(target, _WRITE), _blocked(target, _READ), _blocked(target, _NET))
        assert _check(home, kind, target, *entries).standing is GrantStanding.NEVER, target


def test_the_scratch_folder_is_no_kodo_file(home: Path) -> None:
    file = home / ".kodo" / "sessions" / "s1" / "scratch" / "x"
    assert _check(home, GrantKind.WRITE_PATH, file, _blocked(file)).possible
    sibling = home / ".kodo" / "sessions" / "s1" / "rules.json"
    result = _check(home, GrantKind.WRITE_PATH, sibling, _blocked(sibling))
    assert result.standing is GrantStanding.NEVER


def test_only_git_config_of_the_protected_places_is_for_the_expert(home: Path) -> None:
    config = home / "ws" / ".git" / "config"
    for place in protected_places(str(home / "ws")):
        result = _check(home, GrantKind.WRITE_PATH, place, _blocked(place))
        expected = GrantStanding.EXPERT if place == str(config) else GrantStanding.USER_PROMPT
        assert result.standing is expected, place
    # The folder that directly contains it holds the hooks as well.
    folder = _check(home, GrantKind.WRITE_PATH, config.parent, _blocked(config))
    assert folder.standing is GrantStanding.USER_PROMPT


def test_a_symlink_is_judged_by_where_it_leads(home: Path) -> None:
    (home / ".cache").mkdir()
    (home / ".zshrc").write_text("")
    link = home / ".cache" / "link"
    config = home / "ws" / ".git" / "config"
    for place in (link, config):
        try:
            place.symlink_to(home / ".zshrc")
        except OSError:
            pytest.skip("symlinks are not permitted here")
        result = _check(home, GrantKind.WRITE_PATH, place, _blocked(place))
        assert not result.expert_may, place
        assert result.grant.target == str(home / ".zshrc")


def test_a_moved_cache_folder_is_still_a_cache(home: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "big-disk"
    elsewhere.mkdir()
    try:
        (home / ".cache").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted here")
    file = home / ".cache" / "x"
    result = _check(home, GrantKind.WRITE_PATH, file, _blocked(file))
    assert result.expert_may
    assert result.grant.target == str(elsewhere.resolve() / "x")


def test_start_up_sensitive_and_path_folders_are_not_for_the_expert(home: Path) -> None:
    on_path = home / ".cache" / "tool" / "bin"
    places = [*startup_paths(home), *sensitive_paths(home), str(on_path)]
    for place in places:
        for target in (place, os.path.join(place, "x")):
            result = _check(
                home, GrantKind.WRITE_PATH, target, _blocked(target), path_env=str(on_path)
            )
            assert not result.expert_may, target


def test_a_sensitive_read_is_for_the_user(home: Path) -> None:
    key = home / ".ssh" / "id_rsa"
    entry = _blocked(key, _READ, BlockSource.RULES)
    for target in (key, key.parent):
        result = _check(home, GrantKind.READ_PATH, target, entry)
        assert result.standing is GrantStanding.USER


# -- the rest -----------------------------------------------------------------


def test_a_socket_is_for_the_user_and_only_on_macos(home: Path) -> None:
    entry = _blocked("/var/run/docker.sock", _NET)
    result = _check(home, GrantKind.SOCKET, "/var/run/docker.sock", entry)
    assert result.standing is GrantStanding.USER
    assert not _check(home, GrantKind.SOCKET, "/var/run/other.sock", entry).possible
    linux = _check(home, GrantKind.SOCKET, "/var/run/docker.sock", entry, platform="linux")
    assert linux.standing is GrantStanding.UNLISTED


@pytest.mark.parametrize("kind", [GrantKind.NETWORK, GrantKind.UNCONFINED])
def test_the_widest_grants_are_for_the_user(home: Path, kind: GrantKind) -> None:
    result = _check(home, kind, "ignored")
    assert result.standing is GrantStanding.USER
    assert result.grant == Grant(kind)
