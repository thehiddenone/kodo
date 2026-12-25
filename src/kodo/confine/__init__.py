"""Running one command inside an operating-system sandbox (doc/COMMAND_SCREENING.md §5).

A leaf package: it imports nothing from ``kodo``. The server creates one
:class:`CommandConfinement` per process; the tools reach it through a Protocol.
"Sandbox" already names the headless posture in Kōdo
(``kodo.security.SandboxSecurityLayer``), so this package says *confined run*.
"""

from ._address import normalize_host_port
from ._confinement import CommandConfinement, create_confinement
from ._confiner import Confiner, KernelRecord, PreparedRun, ProxyAddress, RunVerdict
from ._grants import GrantCheck, GrantStanding, check_grant
from ._linux import LinuxConfiner, LinuxHost
from ._lists import (
    cache_folder,
    cache_paths,
    clip_target,
    covers_home,
    is_under,
    protected_places,
    resolve_path,
    sensitive_paths,
    startup_paths,
)
from ._macos import MacConfiner
from ._model import (
    Availability,
    BlockedAction,
    BlockedOperation,
    BlockSource,
    ConfinedRequest,
    ConfinedResult,
    ConfinePolicy,
    Grant,
    GrantKind,
)
from ._noise import NOISE, NoiseEntry, drop_noise
from ._oslog import KernelEvent, KernelLog, parse_log_line
from ._output import MAX_OUTPUT_ENTRIES, scan_output
from ._process import MAX_OUTPUT_BYTES, decode_output
from ._proxy import (
    DETAIL_KODO_PORT,
    DETAIL_LOCAL_ADDRESS,
    DETAIL_UNSUPPORTED,
    Connector,
    ProxyLimits,
    Resolver,
    RunProxy,
)
from ._seccomp import seccomp_filter
from ._selfcheck import run_self_check
from ._windows import WindowsConfiner
from ._winhost import HostRun, WindowsHost
from ._winreport import run_windows_experiments

__all__ = [
    "Availability",
    "BlockSource",
    "BlockedAction",
    "BlockedOperation",
    "CommandConfinement",
    "ConfinePolicy",
    "ConfinedRequest",
    "ConfinedResult",
    "Confiner",
    "Connector",
    "DETAIL_KODO_PORT",
    "DETAIL_LOCAL_ADDRESS",
    "DETAIL_UNSUPPORTED",
    "Grant",
    "GrantCheck",
    "GrantKind",
    "GrantStanding",
    "HostRun",
    "KernelEvent",
    "KernelLog",
    "KernelRecord",
    "LinuxConfiner",
    "LinuxHost",
    "MAX_OUTPUT_BYTES",
    "MAX_OUTPUT_ENTRIES",
    "MacConfiner",
    "NOISE",
    "NoiseEntry",
    "PreparedRun",
    "ProxyAddress",
    "ProxyLimits",
    "Resolver",
    "RunProxy",
    "RunVerdict",
    "WindowsConfiner",
    "WindowsHost",
    "cache_folder",
    "cache_paths",
    "check_grant",
    "clip_target",
    "covers_home",
    "create_confinement",
    "decode_output",
    "drop_noise",
    "is_under",
    "normalize_host_port",
    "parse_log_line",
    "protected_places",
    "resolve_path",
    "run_self_check",
    "run_windows_experiments",
    "scan_output",
    "seccomp_filter",
    "sensitive_paths",
    "startup_paths",
]
