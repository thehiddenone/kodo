# Command screening on Windows: research

> Status: **research, 2026-12-24. Nothing here was run on a Windows machine.**
> This is the report behind [COMMAND_SCREENING.md](COMMAND_SCREENING.md) §12.
> Four research passes read public documentation and source code (Microsoft
> MXC, Codex, Anthropic's sandbox runtime, Zed, Gemini CLI, Microsoft Learn),
> and a second pass checked each one against the same sources. Where the check
> contradicted a claim, the check won. Labels: SECONDARY = user issue reports
> only, INFERRED = reasoning, UNVERIFIABLE = no source settles it. Section 5
> lists the experiments that have to be run on real Windows 11 machines before
> the design is fixed.

## 1. Short answer

Build the Windows path on the Process Security Environment API (PSEC, also called MXC ProcessContainer or BaseContainer), driven through Microsoft's `wxc-exec.exe` with a JSON request per command, and use it only where a run-time probe succeeds. It is the only mechanism found that confines writes, reads and network for a whole process tree without administrator rights, sandbox accounts, firewall rules or ACL changes on the workspace, and five products use it (Codex, Copilot CLI, VS Code, Zed, sandbox-runtime). Everywhere else (all of Windows 10, unpatched or not-yet-enabled Windows 11, managed machines that refuse it) the machine has no confinement, and [COMMAND_SCREENING.md](COMMAND_SCREENING.md) §5.7 applies: nothing changes there. Design the blocked-actions list so it still works with only an exit code, the command output and a proxy log, and treat the OS denial list (`captureDenials`) as an optional source that is used when the probe finds it. Confidence in the choice of mechanism is high. Confidence that it is usable for a coding agent today is low to medium: no shipping agent consumes `captureDenials`, network denials are reported missing on released builds, and open issues cover start-up time, a kernel pool leak, `del`, MSYS2, pipes and semaphores. The design cannot be fixed until you have run the tests of section 5 on your two Windows PCs.

## 2. Options compared

"Effort" is my own estimate. "unknown" means no source says.

| Approach | Admin (install / run) | Min Windows, edition | Blocks writes outside allowed dirs | Blocks sensitive reads | Blocks network | Reports blocked file actions | Reports blocked network actions | Start-up overhead | Persistent machine state | Proven in a shipping product | Effort |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **A. PSEC / MXC ProcessContainer** via `wxc-exec.exe` | None / none. Needs an OS feature that rolls out gradually and that IT policy can block (`ERROR_ACCESS_DISABLED_BY_POLICY`). | Windows 11 24H2 `26100.9278`, 25H2 `26200.9278`, 26H2 `26300.9550`, 26H1 `28000.2804`. Copilot and VS Code ask for `26200.9550`. No Windows 10. Home: works in two user reports (SECONDARY). | Yes, in the kernel. Exceptions: directories whose ACL grants `ALL_APPLICATION_PACKAGES` write; open bypass by renaming an ancestor of a read-only path (#1822, SECONDARY). | Yes. Reads are default-deny. Explicit `deniedPaths` needs `PSE_SUPPORT_FS_DENY`, otherwise the request is rejected. | Yes, WFP filters owned by the OS. Open leak through the WebClient service (WebDAV, #1930, SECONDARY). | `captureDenials` JSON (`resource`, `resourceType`, `accessType`, `pid`). Documented; the docs name only internal builds `26657.1002` (absent) and `26663.1000` (present). User reports show file capture on `26100` builds (SECONDARY). Unproven. | Only `tcp://ip:port`, only with an explicit `network.egress` section, only on builds with `StartLearningModeTraceWithOptions`. Reported absent on released builds (#1843, #1741, SECONDARY). Never a host name. Host names come only from our own proxy log. | `ui.disable:true`: 0.19 s, but node and PowerShell exit `0xC0000142`. `ui.disable:false`: about 1 s (one 24H2 report), 28 s (one 25H2 report). All SECONDARY. | No ACLs, accounts or firewall rules. Capture files under `%LOCALAPPDATA%\Microsoft\MXC`. Kernel paged pool that is freed only at reboot (#1487, SECONDARY). Placeholder directories if we create missing denied paths. Microsoft's binaries send Required telemetry. | Codex `mxc` mode, Copilot CLI, VS Code (experimental), Zed (calls `processmodel.dll` directly), sandbox-runtime (experimental backend). None of them uses `captureDenials`. | Medium |
| **B. Dedicated sandbox user + WFP/firewall keyed on its SID + `WRITE_RESTRICTED` token + ACEs** | UAC once at install / none. Fails where policy forbids local users, firewall changes or the logon right (error `1385`). | Windows 10 1809+ ("best effort", Codex). Edition unknown. | Yes, except objects writable by Everyone or the logon SID (Codex keeps both in the restricting list). | Yes (deny ACEs work for a real principal). | Yes. | None from the OS. Output keywords only. | Proxy log (host, port) for clients that use the proxy. Codex collects no WFP events. | unknown. First ACL pass is proportional to tree size; the profile read grant "takes minutes the first time" (srt-win). | Local accounts and a group, firewall rules, WFP filters, ACEs across the profile and workspace, an HKLM key. Logon-session leak per command reported (#35940, SECONDARY). | Codex `elevated`, sandbox-runtime `srt-win` (alpha, still its default). | Large |
| **C. `WRITE_RESTRICTED` token of the real user + ACEs for a synthetic SID + job object** | None / none. | Windows 10. Edition unknown. | Yes, with the same Everyone / logon-SID gap. Which rights count as "write" (`DELETE`, `WRITE_DAC`, `WRITE_OWNER`) is not documented. | No. | No. Environment variables only ("advisory", OpenAI). | None. | Proxy log only. | unknown. ACL application "can be expensive". | ACEs on the workspace and temp for the synthetic SID. | Codex `unelevated`. | Medium (ctypes is enough) |
| **D. Low integrity token + Low label on the workspace + job object** | None / none. Gemini compiles its helper with `csc.exe` on the user's machine. | unknown | Yes, but every Low process on the machine can then write the workspace. | No by default. | No. Only a bandwidth limit of 1 through `JobObjectNetRateControlInformation`. | Regex over output. | Regex over output. | unknown | Low labels and ACEs stay on the workspace until a manual `icacls /setintegritylevel Medium`. | Gemini CLI. | Small to medium |
| **E. Classic AppContainer + ACL grants** | Admin for the drive-root and NUL fixes, loopback exemption, firewall rules and any denial capture. | Windows 8 | Yes. | Yes (default-deny reads). | Yes, all or nothing. | Only through an elevated ETW/WPR trace. | Only with admin. | unknown. Grant and revoke rewrite the ACL of the whole tree. | ACEs on user files, a profile under `%LOCALAPPDATA%\Packages`, machine ACL changes. | MXC v0.8.0. Microsoft removed it. | Large |
| **F. Reporting add-on: filtering proxy + output keywords** (not confinement) | None / none. | Any | - | - | Only for clients that honour proxy variables, unless A or B blocks the rest. | A guess from text. Codex's list has no Windows message and extracts no Windows path. Gemini matches "access is denied", "0x80070005", "10013". | Host, port, protocol from the proxy log. | Negligible | None | Codex, sandbox-runtime (proxy); Codex, Gemini (keywords). | Small |
| **G. Reporting add-on: report-only Detours hook DLL under kernel enforcement** (not confinement) | None (INFERRED). | Windows 10 (INFERRED) | - | - | - | Path, access and status for hooked processes (INFERRED). Also logs denials that have nothing to do with the sandbox. | `connect` / `WSAConnect` / `GetAddrInfoW` arguments (INFERRED). | Milliseconds per process (INFERRED) | None | No product ships it in this layered form. BuildXL and MSBuild use the hook technique as their own enforcer. | Large (native exe and DLL for x64, x86, ARM64) |

## 3. Recommended design for a first version

### Confinement mechanism

Use approach A. For each would-ask command in Smart or Autonomous mode, the server writes a JSON request and starts `wxc-exec.exe <request.json>` as a child process. The request shape, taken from `tests/examples/` and `docs/schema.md` in `microsoft/mxc`:

```json
{
  "version": "1.0.0",
  "containerId": "kodo-<run-id>",
  "containment": "processcontainer",
  "process": { "commandLine": "<the command>", "timeout": 0 },
  "filesystem": {
    "readwritePaths": ["<workspace>", "<session scratch folder>", "<extra granted paths>"],
    "readonlyPaths": ["C:\\", "<other fixed drive roots>"],
    "deniedPaths": ["%USERPROFILE%\\.ssh (expanded)", "<other sensitive paths>"]
  },
  "ui": { "disable": false },
  "processContainer": {
    "captureDenials": { "mode": "block", "outputPath": "<per-run dir outside every grant>\\denials.json" }
  }
}
```

Points the designer has to settle from this:

- **Reads.** PSEC reads are an allow-list. "Other reads allowed" is built by granting each fixed drive root read-only, as Zed does (`crates/sandbox/src/windows_psec.rs`, "Reads are allowed everywhere"). The Codex README says "Read-only volume-root grants recurse without enumerating children. Writable volume-root grants do not recurse", while MXC `docs/schema.md` says a volume-root grant "does **not** cascade to its child folders" (stated under `readwritePaths`). MXC's own example `08_pwsh.json` grants `C:\` read-only and still lists `C:\Program Files\PowerShell\7` and `C:\Users` separately. Whether one read-only root grant is enough is unproven (experiment 4).
- **Sensitive reads.** Use `deniedPaths` for `.ssh`, credential stores and browser profiles. On a host without `PSE_SUPPORT_FS_DENY` the request is rejected. I recommend treating such a host as "no sandbox" in the first version, because the alternative (many allow entries placed around the secrets) is complex and makes the pool leak worse. PSEC protects only paths that exist when the container is created. Decide whether Kōdo skips missing sensitive paths or creates placeholder directories as Codex and Copilot do; skipping leaves no state behind.
- **Protected folders inside the workspace.** COMMAND_SCREENING.md §5.1 keeps `.kodo/`, `.git/hooks/` and `.git/config` unwritable inside a writable workspace root. They go into `readonlyPaths`. Codex does the same for its protected folders (`codex-rs/mxc-sandbox/src/policy.rs`) and its README says "more-specific paths override ancestor grants". MXC's `docs/schema.md` documents that rule only for the read-write and denied overlap, and issue #1822 reports that renaming a parent folder gets around a read-only path (SECONDARY). Experiment 15 tests both.
- **The session's scratch folder** has to be listed in `readwritePaths` beside the workspace.
- **Keep the grant list short.** The reported `bfs.sys` leak (#1487) grows with the number of granted folders per command. Drive roots, the workspace and a handful of denied paths are a few entries, not the roughly 400 in the report that reached 27 GB.
- **Temp.** `%TEMP%`, `%TMP%` and `%LOCALAPPDATA%` are per-command scratch inside the container (sandbox-runtime README). That satisfies "temp is writable", but caches under `LOCALAPPDATA` do not survive between commands.
- **`ui.disable` must be `false`.** The default `true` makes anything that loads `user32` or `gdi32` (PowerShell, git, node) exit with `0xC0000142`.
- **Tree lifetime.** MXC puts the tree in a job with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`. Remaining children stop when the foreground command exits.

### Network

MXC can handle the network in three ways. With no `network` section it blocks everything, and the denial list then holds one record, `"resource": "internetClient", "resourceType": "capability"`, with no address. With direct egress rules (`network.egress.default: "deny"` plus numeric `allow` rules) it also blocks everything, and on builds that have `StartLearningModeTraceWithOptions` the list holds `tcp://ip:port` records. In proxy mode (`runtimeConfig.networkProxy` pointing at a loopback proxy, with `network.ingress.default: "allow"` and `hostLoopback: "allow"` when the proxy is an ordinary program with no package identity) Windows permits connections only to the proxy.

Host names and "allow this host" exist only in proxy mode, so the target design is a small filtering proxy inside the Kōdo server (HTTP and `CONNECT`, deny by default, pure Python) and proxy mode on every confined run. The risk is loopback: Kōdo's own server and the llama server listen on loopback. Codex's MXC policy opens all of `127.0.0.0/8`; sandbox-runtime measured port-scoped loopback on `26200.9711` but says "MXC documents no guarantee of either". Microsoft calls a proxy that has no package identity "the lowest-enforcement deployment option ... intended primarily for development and debugging". So:

- If experiment 6 shows that other loopback ports are unreachable from the container, use proxy mode from the first run.
- If not, run the first attempt with no `network` section (hard block, no loopback exposure). The first-run report then says only "network was attempted" and names no host, so the security expert has nothing to grant: every network command goes to the user, who grants a host or the whole network; in Autonomous mode it is denied unless the user granted the network in advance (COMMAND_SCREENING.md §5.6). Proxy mode is used only on the rerun after the user's grant. A second run in proxy mode only to record the hosts would name them, but it would give an unapproved command the open loopback ports.

### How blocked actions are collected

Every entry handed to the security expert carries its source, because the sources differ in reliability. These are the sources of [COMMAND_SCREENING.md](COMMAND_SCREENING.md) §5.5; its `rules` source (a sensitive path written in the command line) works on Windows as on the other platforms and is not repeated here.

1. `kernel`: on Windows, the `captureDenials` JSON, when the probe reports capture. Use `resourceType` `file` with `accessType` `read`/`write`/`execute`, and `capability` `internetClient` as "network attempted". The list is de-duplicated per `(resource, accessType)` and capped at 10,000 entries (`deniedResourcesTruncated`). MXC marks registry writes as verbose-only (`notActionable`), so they are not in the denial list. Set `outputPath` to a per-run directory under `~/.kodo` that is in no writable grant, and read the file from there (a run id is stamped into the file stem). Do not locate it from the pointer line on stderr, because the confined command writes to the same stream. Paths in the list are chosen by the confined command; the expert prompt must treat them as untrusted text.
2. `proxy`: host, port and protocol of every request the Kōdo proxy refused. This is the only source of host names. A client that ignores the proxy variables is blocked by WFP and produces no actionable record (MXC records reason `103 proxyContainment` only in its verbose output).
3. `output`: Windows-specific patterns over stdout and stderr when the exit code is nonzero: "Access is denied", `0x80070005`, `[WinError 5]`, `PermissionError`, `EPERM`, `EACCES`, `10013`, plus a drive-letter path extractor. This is a guess, and localized Windows messages will not match (INFERRED). It is the only source on a build without capture.

A fourth outcome needs its own category: the command could not run in the container at all (`backend_unavailable`, exit `0xC0000142` or `0xC0000005`, an MSYS2 or MSIX program). A grant cannot fix that. Report it as "incompatible with the sandbox" so that Kōdo asks the user (Autonomous: deny) and does not call the expert again and again.

### Applying an exception on the rerun

Policy is per launch, so a grant is one more entry in the next request, and nothing has to be undone afterwards.

- Extra writable path: append to `filesystem.readwritePaths`.
- Extra readable path: append to `readonlyPaths`, or drop the entry from `deniedPaths`.
- Allowed host: add `host:port` to the allow list of the Kōdo proxy for that run, and run in proxy mode.
- Allowed numeric endpoint without a proxy: `network.egress.allow` with `to: [{cidr}]` and `ports: [{protocol, port}]`. Proxy mode and direct egress rules do not combine ("Direct egress allow and deny rules do not apply when `runtimeConfig.networkProxy` is present").

### One-time setup and elevation

Nothing in Kōdo needs elevation. The user needs a Windows 11 build at or above the floor, and the feature has to be enabled on that device. KB5120998 is an optional preview update and lists the feature under "Gradual rollout", so the build number alone proves nothing.

### Helper executable or ctypes

A compiled helper is needed in practice, and Microsoft's `wxc-exec.exe` is that helper: `x64/wxc-exec.exe` is 13,368,168 bytes and `arm64/wxc-exec.exe` 7,797,048 bytes in `mxc-release-binaries.zip` v1.3.0 (MIT). Two other routes exist and I do not recommend either for the first version. `mxc_ffi.dll` (`mxc_run_json`, `mxc_probe_request_json_with_error`) could be loaded with ctypes, but nobody has shown that. Calling `processmodel.dll` directly, as Zed does (`CreateProcessSecurityEnvironment`, then `CreateProcessW` with `UpdateProcThreadAttribute(..., 35 | PROC_THREAD_ATTRIBUTE_INPUT, ...)`), needs a FlatBuffer request and loses the denial list, because `StopLearningModeTrace` yields an ETL file that MXC decodes itself. ctypes is still useful for a cheap pre-check: `LoadLibraryExW("processmodel.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32)` and `GetProcAddress` for the export names.

### Probe and fallback

Once at server start on Windows: check the export names with ctypes, then run `wxc-exec.exe --probe` (and `--probe <config>` with a representative request) and read which of `captureDenials`, `filesystemDeniedPaths` and `ingressHostLoopbackAllow` the host has. The probe exits 0 even when PSEC is unavailable, so read the JSON, not the exit code. Its format is in the source (`src/mxc-sdk/src/backends/process_container/common/probe.rs`): `tier`, `needsDaclAugmentation`, `error`, and under `probes` the facts `baseContainerApiPresent`, `nativeCaptureAvailable`, `baseContainerSupportsDenyPaths` and `baseContainerSupportsIdentitylessLoopbackProxy`, among others. It has not been seen on a real machine (experiment 2).

- Probe fails, or `deniedPaths` is unsupported: no confinement on this machine ([COMMAND_SCREENING.md](COMMAND_SCREENING.md) §5.7).
- Probe passes without capture: confine, and build the list from `proxy`, `rules` and `output` only.
- Probe passes with capture: all sources.
- The workspace is on a volume where PSEC cannot attach its `bfs` filter (a Dev Drive that refuses it, per a Zed source comment): the request fails; treat as no sandbox for that workspace.

### Decisions that are yours, not mine

1. **Telemetry.** Microsoft's released `wxc-exec.exe` sends Required diagnostic data that no setting or policy turns off, and `docs/telemetry.md` asks integrating products to "inform their users". Building from source in CI with an empty `MXC_TELEMETRY_COMPONENT_PATH` (Rust 1.93, Node 24) avoids it, at the cost of an unsigned binary and a build to maintain. Microsoft also describes the executor as "for testing or when the SDK cannot be embedded".
2. **Windows 10 and old Windows 11 get no sandbox in the first version.** Approach C could give write-only confinement there later, but it changes ACLs on the workspace and blocks neither reads nor network.
3. **Proxy from the first run, or hard block first** (see Network above), if experiment 6 shows open loopback. With the hard block the expert can grant no host on Windows.
4. **Hosts without `PSE_SUPPORT_FS_DENY`**: no sandbox (my recommendation), or a sandbox without the sensitive-read block.

## 4. What will break

All of these are reported against PSEC or MXC ProcessContainer. Items from user issues are SECONDARY.

- **Git Bash, `sh` git hooks, anything on the MSYS2 or Cygwin runtime.** `msys-2.0.dll` crashes at start-up with `0xC0000005` inside a BaseContainer (sandbox-runtime README), `fork()` fails (#1962), and `NtCreateDirectoryObject(\BaseNamedObjects\msys-2.0S5-...)` returns `0xC0000022` (#1061). Native `git.exe` commands without an MSYS descendant work. A fix in a newer Git for Windows is claimed but UNVERIFIABLE.
- **Store and MSIX programs** (Store Python, `WindowsApps` aliases, Store PowerShell 7): "Packaged apps cannot be launched inside a sandboxed container" (`launch_diagnostics.rs`).
- **`del`, `rmdir /s /q`, `Remove-Item` inside a writable path** are denied until `processContainer.filesystem.enumeratePaths: ["C:\\"]` is added, and that lets the command list names under `%USERPROFILE%\.ssh` (#1676, open). `fs.unlinkSync` and `[IO.File]::Delete` work. Whether a read-only root grant already covers this is unknown.
- **`cargo test`**: `CreatePipe` and `CreateSemaphoreA` denied (#2015). Global named pipes need the `\\.\pipe\LOCAL\` prefix in AppContainers.
- **PowerShell start-up**: "may fail when it requires drive-root enumeration" (`docs/troubleshooting.md`). On August builds it may report a drive root as its current directory, so `Set-Location` and git commands that depend on the current directory fail (GitHub docs).
- **Tools that search upward from the working directory** (git repository discovery, Node module resolution) get `ACCESS_DENIED` at a parent that is not granted. A read-only root grant should remove this if it cascades.
- **Detached dev servers and watchers**: remaining children stop when the foreground command exits (Codex docs).
- **Package caches**: `%LOCALAPPDATA%` is per-command scratch, so npm and pip caches there do not persist.
- **Environment**: the child gets a fixed set of Windows variables, "never the user's profile environment" (sandbox-runtime README). PATH entries and tool variables from the user's profile may be missing unless Kōdo passes them in `process.env`.
- **Network clients that ignore proxy variables**, and in proxy mode anything that is not HTTP or HTTPS ("GA proxying is WinHTTP HTTP/S only"): `git` over ssh, raw sockets, DNS-based tools. They fail with a plain connection error and no host in the report.
- **Local servers on loopback** (a dev server, a local model server) are unreachable when loopback is blocked, and reachable for every confined command when it is open.
- **Start-up time**: about 1 s to 28 s per command in user reports with `ui.disable:false`, and possibly windows appearing on the user's desktop (#1629).
- **Long sessions**: paged pool grows with every confined command and is freed only at reboot (#1487, #1912). Several confined commands at once can stall host file I/O for seconds (sandbox-runtime README).
- **Remote hosts over SSH (session 0)**: container creation fails with `0x80070002` in one report (#1631, open, no maintainer answer).
- **Dev Drive or other non-NTFS workspaces**: the whole policy can fail (Zed source comment).
- **Managed machines**: IT policy can refuse or narrow container creation, and Intune control is announced.
- **Automatic rerun** repeats the first part of the command. That is your earlier decision and not specific to Windows, but the per-command scratch temp means the second run does not see temp files of the first.

Python venvs and MSVC have no report either way.

## 5. What is still unproven

### The automatic check

`python -m kodo.confine` runs most of the experiments below by itself. Run it on each Windows 11 PC, in PowerShell, **not** as administrator, with the Python that Kōdo is installed in:

1. Download `mxc-release-binaries.zip` of the v1.3.0 release from `https://github.com/microsoft/mxc/releases` and copy only `x64\wxc-exec.exe` (or `arm64\wxc-exec.exe`) to `%USERPROFILE%\.kodo\bin`. **This program sends diagnostic data to Microsoft when it runs, and no setting turns that off** (MXC `docs/telemetry.md`). A copy built from source with `MXC_TELEMETRY_COMPONENT_PATH` set to empty does not. As long as the file is there, Kōdo also uses it for confined runs if its own test passes. Delete it to switch that off.
2. `python -m kodo.confine --report kodo-sandbox.txt`. It can take several minutes. Watch whether windows appear on the desktop, and whether Windows asks for administrator rights.
3. Send `kodo-sandbox.txt` back. It holds paths of the machine, and with them the user name, but no values of environment variables other than the temp folders and the proxy address.

The check works in folders of its own, below `~/.kodo/confine` and in the temp folder, and removes them. It connects to `1.1.1.1` and `example.com`; `--offline` leaves that out. Without `wxc-exec.exe` it still does experiment 1.

| Experiment | Automatic? |
| --- | --- |
| 1, 2, 3, 4, 5, 6, 11, 15 | Yes. 4 uses a made-up home folder and not the real `.ssh`. 6 also tries another port without a proxy. |
| 7 | Yes, five starts of each program. Someone has to watch for windows. |
| 8 | In part: `del`, `rmdir`, `Remove-Item`, `git status`, `bash`, `python`, and the names of the variables. Not commits with hooks, venvs, `npm`, `cargo` and MSVC. |
| 14 | In part: `echo >`, `type`, PowerShell and Python. |
| 10 | Run the same check in an SSH session; the report says whether it was one. |
| 13 | Run the same check there; the report names the edition. |
| 9, 12 | No. |

Each experiment prints what was expected, what happened, and `NOT AS EXPECTED` where the two differ. The answers to `--probe` and the records of blocked actions are printed as they are. The check is as unproven as the rest: if it stops with an error, the report up to that point is still useful.

### The experiments by hand

Run these on a Windows 11 PC as a normal (non-elevated) user in PowerShell. Get `x64\wxc-exec.exe` from `mxc-release-binaries.zip` of the v1.3.0 release at `https://github.com/microsoft/mxc/releases` and copy only that file into `C:\kodo-sbx\bin` (this also tests that it runs standalone). Create `C:\kodo-sbx\ws` (workspace) and `C:\kodo-sbx\out` (reports). Note that this binary sends Required telemetry. The invocation forms `wxc-exec.exe <config.json>`, `--debug <config.json>` and `--probe` are from the MXC README and `docs/schema.md`; I did not read the full CLI help, so run `wxc-exec.exe --help` first.

Base request `C:\kodo-sbx\base.json` (replace `<you>`), then change `commandLine` per experiment:

```json
{
  "version": "1.0.0",
  "containerId": "kodo-test",
  "containment": "processcontainer",
  "process": { "commandLine": "cmd /c echo hello", "timeout": 60000 },
  "filesystem": {
    "readwritePaths": ["C:\\kodo-sbx\\ws"],
    "readonlyPaths": ["C:\\"],
    "deniedPaths": ["C:\\Users\\<you>\\.ssh"]
  },
  "ui": { "disable": false },
  "processContainer": {
    "captureDenials": { "mode": "block", "outputPath": "C:\\kodo-sbx\\out\\denials.json" }
  }
}
```

| # | Assumption | Experiment | Confirms / refutes |
| --- | --- | --- | --- |
| 1 | The PSEC and Learning Mode exports exist on your builds. | Record the build: `Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' \| Select CurrentBuild,UBR,EditionID,DisplayVersion`. Then a Python script: `k=ctypes.WinDLL("kernel32")`; set `LoadLibraryExW.restype=c_void_p`, `GetProcAddress.restype=c_void_p`, `GetProcAddress.argtypes=[c_void_p,c_char_p]`; `h=k.LoadLibraryExW("processmodel.dll",None,0x800)`; print `bool(k.GetProcAddress(h,name))` for `CreateProcessSecurityEnvironment`, `QueryProcessSecurityEnvironmentSupport`, `IsProcessSecurityEnvironmentVersionSupported`, `StartLearningModeTrace`, `StartLearningModeTraceWithOptions`, `IsLearningModeTraceSourceOptionSupported`, `StopLearningModeTrace`, `CloseLearningModeTrace`. | `True` for the first three: the container API is present. `True` for `StartLearningModeTrace`: access capture may work. `True` for `...WithOptions`: network records are possible. All `False` on a build at or above `26100.9278`: the reports' claim about internal-only builds holds. Presence does not prove the feature is enabled; experiment 2 does. |
| 2 | `wxc-exec.exe --probe` runs standalone and names the capabilities. | `C:\kodo-sbx\bin\wxc-exec.exe --probe; $LASTEXITCODE` and `wxc-exec.exe --probe C:\kodo-sbx\base.json`. | JSON that says whether ProcessContainer, `captureDenials`, denied paths and host loopback are supported. Save the exact output; the design needs its field names. A missing-DLL error refutes "standalone". |
| 3 | A confined command runs without admin, and its stdout, stderr and exit code pass through `wxc-exec.exe`. | Remove the `captureDenials` block. Run with `cmd /c "echo out & echo err 1>&2 & exit 7"` and print `$LASTEXITCODE`. Repeat with capture on and check what extra appears on stderr. | "out", "err" and 7 arrive unchanged: confirmed. With capture, one JSON line `{"type":"captureDenials",...}` on stderr: confirmed, and the server must strip it. A UAC prompt or `backend_unavailable` refutes. |
| 4 | Writes outside the workspace are blocked, `.ssh` reads are blocked, other reads work with only a read-only root grant, and the denial list names the blocked paths. | Use a script file `C:\kodo-sbx\ws\t.py` that tries in turn, printing OK or the exception: write `C:\kodo-sbx\ws\a.txt`; write `%USERPROFILE%\Desktop\b.txt`; read `%USERPROFILE%\.ssh\config` (create one first); read `%USERPROFILE%\.gitconfig`; read `C:\Windows\win.ini`; list `%USERPROFILE%\.ssh`. Run `python C:\kodo-sbx\ws\t.py` confined, then `Get-ChildItem C:\kodo-sbx\out; Get-Content C:\kodo-sbx\out\denials*.json`. | Expected: write 1 OK, write 2 denied, `.ssh` read and list denied, the two other reads OK. If the `.gitconfig` read fails, a root grant does not cascade and the read list must be built per directory. If the request is rejected for `deniedPaths`, the host lacks `PSE_SUPPORT_FS_DENY`. The JSON should contain `Desktop\b.txt` with `accessType` `write` and `.ssh\config` with `read`. An empty file or `backend_unavailable` refutes capture on that build. |
| 5 | Network is blocked, and what the report says about it. | (a) Base request, `commandLine`: `python -c "import socket;socket.create_connection(('1.1.1.1',443),5)"`. (b) Add `"network":{"egress":{"default":"deny"}}` and repeat. (c) `curl.exe -m 5 https://example.com`. | (a) fails and the JSON has `"resource":"internetClient","resourceType":"capability"`. (b) fails and the JSON has `tcp://1.1.1.1:443`: network capture works. No such record: issue #1843 holds on your build. A successful connect in (a) or (b) refutes the block. |
| 6 | In proxy mode the container reaches only the proxy port, not other loopback ports and not the internet directly. | On the host start two listeners: `python -m http.server 8080 --bind 127.0.0.1` and `python -m http.server 8765 --bind 127.0.0.1`. Request: add `"network":{"egress":{"default":"deny"},"ingress":{"default":"allow","hostLoopback":"allow"}}`, `"runtimeConfig":{"networkProxy":"http://127.0.0.1:8080"}` and `"processContainer":{"capabilities":["internetClient"], ...}` (shape of `tests/examples/11_localhost_proxy_processcontainer.json`). `commandLine`: a script that connects to `127.0.0.1:8080`, `127.0.0.1:8765`, `1.1.1.1:443` and prints `HTTP_PROXY`. Also try the Kōdo server port. | 8080 connects, 8765 and 1.1.1.1 fail, `HTTP_PROXY` is set: proxy from the first run is safe. 8765 connects: loopback is open, use hard block first. Request rejected: the build lacks host-loopback support. |
| 7 | Start-up cost with `ui.disable:false` is acceptable. | `1..10 \| % { (Measure-Command { C:\kodo-sbx\bin\wxc-exec.exe C:\kodo-sbx\base.json }).TotalMilliseconds }` for `cmd /c echo hi`, `powershell -NoProfile -Command "1"`, `node -e "1"`, `python -c "1"`, `git --version`; repeat with capture off, and with `"disable": true`. Watch for windows flashing on the desktop. | Median near 1 s: usable. Tens of seconds: #1629 applies to your build and the feature is not usable there. `0xC0000142` with `true` confirms the UI setting. |
| 8 | Common tools work inside the container. | In `C:\kodo-sbx\ws` (a git repo with a `pre-commit` hook that is a `#!/bin/sh` script), run confined: `git status`; `git commit -am x`; `cmd /c del a.txt`; `cmd /c rmdir /s /q d`; `powershell -NoProfile -Command "Remove-Item a.txt"`; `python -m venv .venv` then `.venv\Scripts\python -c "import sys;print(sys.prefix)"`; `npm install` in a project with a populated cache; `cargo build` and `cargo test`; `cmd /c "call vcvars64.bat && cl /nologo hello.c"`; `"C:\Program Files\Git\bin\bash.exe" -c "echo hi"`; `cmd /c set`. | Record pass, exit code and the denials JSON for each. Failures whose JSON names a path are fixable by a grant. Failures with `0xC0000005`, `0xC0000142` or pipe and semaphore denials are "incompatible" and need the user. `set` shows which variables survive. |
| 9 | Kernel pool growth per command is small with a short grant list. | `(Get-Counter '\Memory\Pool Paged Bytes').CounterSamples.CookedValue` before and after `1..300 \| % { C:\kodo-sbx\bin\wxc-exec.exe C:\kodo-sbx\base.json \| Out-Null }`. | Growth of a few hundred kilobytes: acceptable. Growth of tens of megabytes that does not return: #1487 applies and long sessions need a limit or a warning. |
| 10 | The server can start containers when it runs on a remote host. | Run experiment 3 from an OpenSSH session into the PC. | Works: remote hosts are covered. `0x80070002`: #1631 holds; remote Windows gets no sandbox. |
| 11 | The denial file cannot be forged by the confined command. | With `outputPath` under `C:\kodo-sbx\out` (not granted), run a confined command that tries to write `C:\kodo-sbx\out\denials.json` and that prints a fake `{"type":"captureDenials","outputPath":"C:\\kodo-sbx\\ws\\fake.json"}` line on stderr. | The write is denied and the real file appears in `out` with a run id in its name: reading from the directory is safe. A successful write refutes. |
| 12 | A self-built `wxc-exec.exe` without telemetry works the same (only if you choose that route). | Build `microsoft/mxc` at tag v1.3.0 with `MXC_TELEMETRY_COMPONENT_PATH` set to empty (see `build.bat` and README), then repeat experiments 2 to 5 with it. | Same results: the source build is viable for CI. A probe or launch that fails only with the unsigned build refutes. |
| 13 | Home edition is supported. | Run experiments 1 to 4 on a Home machine if you have one. | Only two user comments say Home works. |
| 14 | Windows output patterns find the blocked path when capture is absent. | From experiments 4 and 8, save stdout and stderr of each denied operation (cmd, PowerShell, python, node, git, cargo) and check them against the pattern list in section 3. Repeat on a non-English Windows if available. | Each denied operation matches at least one pattern and yields the path: the fallback is usable. Misses show which patterns to add, or that the fallback gives no path. |
| 15 | A folder inside a writable folder can be made read-only, and renaming does not get around it. | In `C:\kodo-sbx\ws` (a git repo) create `.kodo\kodo.md`. Request: `readwritePaths` `C:\kodo-sbx\ws`; `readonlyPaths` `C:\`, `C:\kodo-sbx\ws\.kodo`, `C:\kodo-sbx\ws\.git\hooks`, `C:\kodo-sbx\ws\.git\config`. Run confined: write and read `.kodo\kodo.md`; write `.git\hooks\pre-commit`; `git config user.name x`; then `ren .git g`, write `g\hooks\pre-commit`, `ren g .git`. | Reads work and each write is denied, with records in the denial list: the read-only entries win over the read-write parent. If the rename sequence leaves a `pre-commit` file behind, #1822 holds and the design needs another way to protect `.git`. |

Not part of the recommended design, so no experiment here: the three open questions about approach C (which rights a `WRITE_RESTRICTED` token blocks, behaviour without Everyone and logon SID in the restricting list, process creation through WMI or Task Scheduler). They matter only if a Windows 10 tier is added later.

## 6. Rejected approaches and why

- **Classic AppContainer with ACL grants.** Reads are default-deny, the workspace needs ACEs on the user's files, cmd, PowerShell and node need admin-only host fixes (drive root, NUL device), loopback needs admin, and denials can be read only through an elevated trace. Microsoft built this in MXC v0.8.0 and removed it.
- **LPAC.** Stricter in the wrong direction (registry and COM need capabilities), and PSEC has no LPAC option.
- **Win32 app isolation and the Application Capability Profiler.** For packaged apps, in preview, and the profiler needs admin, Developer Mode and WPR.
- **Dedicated sandbox user with WFP and firewall rules (Codex `elevated`, `srt-win`).** It works and is proven, but needs a UAC setup, local accounts, persistent ACLs and firewall state, breaks Schannel clients (`curl.exe`, `dotnet restore`, `winget`, cargo) per the srt-win README, and still gives no file-denial list. Keep it in mind only if an admin-installed tier for Windows 10 is wanted later.
- **`WRITE_RESTRICTED` token of the real user (Codex `unelevated`).** No read block, no real network block, no denial list, real ACEs on the workspace, and an undocumented set of rights that count as "write". It does not meet the policy.
- **Fully restricted token (Chromium `USER_LIMITED` style).** It could restrict reads without admin (INFERRED), but nobody runs developer tools this way, and it needs wide ACL changes. A lead, not a design.
- **Low integrity plus a Low label on the workspace (Gemini CLI).** Every Low process on the machine can then write the user's checkout, the label persists, and network is only throttled.
- **Job objects alone.** They carry no file or network policy. Useful only for killing the tree.
- **BuildXL sandbox as the enforcer.** User-mode hooks are not a security boundary, there are no network hooks, it needs a .NET host, the package is not on nuget.org, and ARM64 is unreleased.
- **Report-only Detours hook DLL.** The only plausible way to get file denials on builds without capture, but no product ships it in this form, it risks MSYS `fork` failures and antivirus reactions, and it needs a native helper for three architectures. Leave it as a separate prototype after the first version.
- **ETW (Kernel-File, Kernel-Network, NT Kernel Logger), Security auditing (4656, 5157), `FwpmNetEventSubscribe0`.** All need admin or a privilege a standard user does not hold; auditing also needs SACLs on user directories.
- **Minifilter driver, Process Monitor.** A signed kernel driver and admin install; Sysinternals tools may not be redistributed.
- **ProjFS, Debug API.** Neither produces the list: ProjFS sees only its virtualization root and needs an elevated feature; debug events are not file or network events.
- **Windows Sandbox, Windows containers, WSL2.** Not the user's real environment or toolchain, admin to enable, not on Home (Windows Sandbox), and `wsb exec` returns no output.

## 7. Sources

MXC (`https://github.com/microsoft/mxc`, main at `947f4f5f63b2de3cc814c05f6b992f0a22540e8b` unless a tag is named):
- `README.md`, `LICENSE.md`, `docs/schema.md`, `docs/learning-mode.md`, `docs/telemetry.md`, `docs/troubleshooting.md`
- `docs/backends/process-container/os-version-support.md`, `networking.md`, `filesystem.md`, `process-termination.md`, `common-filesystem-baseline.json`
- `docs/development/plans/backend-support-probe-api.md`, `docs/development/guides/diagnostics.md`
- `src/mxc-sdk/src/core/learning_mode_windows/mod.rs` and `ffi.rs`, `src/mxc-sdk/src/backends/process_container/common/launch_diagnostics.rs`, `src/ffi/mxc_ffi/src/lib.rs`
- `external/windows-sdk/ProcessSecurityEnvironment.fbs`, `schemas/stable/mxc-config.schema.1.0.0.json`
- `tests/examples/02_filesystem_access.json`, `08_pwsh.json`, `11_localhost_proxy_processcontainer.json`, `29_capture_denials.json`
- Tag v0.8.0: `docs/host-prep.md`, `docs/process-container/os-version-support.md`, `docs/learning-mode/capabilities.md`, `docs/playground-limitations.md`, `src/core/wxc_common/src/filesystem_dacl.rs`
- Issues #1061, #1487, #1629, #1631, #1676, #1741, #1822, #1843, #1912, #1930, #1962, #2015 (all SECONDARY)
- Release v1.3.0 asset `mxc-release-binaries.zip`
- `https://blogs.windows.com/windowsdeveloper/2026/10/07/microsoft-execution-containers-policy-driven-containment-for-ai-agents/`
- `https://support.microsoft.com/en-us/servicing/os/windows-11/2026/08/kb5120998-windows-11-24h2-25h2-update`
- `https://learn.microsoft.com/en-us/windows-insider/flight-hub/`

Products using PSEC:
- Codex (`https://github.com/openai/codex` at `44a0abce8a464da69b3e470f2301dc825b499aee`): `codex-rs/mxc-sandbox/README.md`, `codex-rs/mxc-sandbox/src/policy.rs`, `codex-rs/sandboxing/src/violation.rs`, `codex-rs/sandboxing/src/windows.rs`, `codex-rs/network-proxy/src/runtime.rs`, `codex-rs/windows-sandbox-rs/src/token.rs`, `cap.rs`, `env.rs`, `acl.rs`, `setup.rs`, `wfp/filter_specs.rs`, `setup_provisioning/firewall.rs`, `setup_provisioning/sandbox_users.rs`, `elevated/runner_client.rs`, `sandbox_smoketests.py`; docs `https://developers.openai.com/codex/windows.md`, `https://learn.chatgpt.com/docs/windows/windows-sandbox.md`; `https://openai.com/index/building-codex-windows-sandbox/`
- sandbox-runtime (`https://github.com/anthropic-experimental/sandbox-runtime` at `47408b1994099a3c42dbb849e95d225dbfabaf2b`): `README.md`, `src/sandbox/mxc-sandbox-utils.ts`, `src/sandbox/sandbox-manager.ts`
- Zed (`https://github.com/zed-industries/zed` at `51241d4560e98778bbf56a645655652b45993e96`): `crates/sandbox/src/windows_psec.rs`, `crates/sandbox/README.md`, `docs/src/ai/sandboxing.md`
- Gemini CLI (`https://github.com/google-gemini/gemini-cli` at `65067659da4db7a7f354379b7aa118b3cf2b749a`): `packages/core/src/sandbox/windows/GeminiSandbox.cs`, `windowsSandboxDenialUtils.ts`, `docs/cli/sandbox.md`
- GitHub docs: `https://docs.github.com/en/copilot/concepts/security-governance-and-network-settings/about-cloud-and-local-sandboxes`, `https://docs.github.com/en/copilot/how-tos/cloud-and-local-sandboxes/using-local-sandboxing`
- VS Code: `https://code.visualstudio.com/docs/agents/run/agent-sandboxing.md`

Microsoft Learn:
- `https://learn.microsoft.com/en-us/windows/win32/secauthz/createprocessinsandbox`
- `https://learn.microsoft.com/en-us/windows/win32/secauthz/implementing-an-appcontainer`
- `https://learn.microsoft.com/en-us/windows/win32/secauthz/appcontainer-for-legacy-applications-`
- `https://learn.microsoft.com/en-us/windows/win32/secauthz/app-isolation-overview` and `app-isolation-capability-profiler`
- `https://learn.microsoft.com/en-us/windows/win32/secauthz/restricted-tokens`
- `https://learn.microsoft.com/en-us/windows/win32/api/securitybaseapi/nf-securitybaseapi-createrestrictedtoken`
- `https://learn.microsoft.com/en-us/windows/win32/secauthz/mandatory-integrity-control`
- `https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects`
- `https://learn.microsoft.com/en-us/windows/win32/fwp/access-control`, `.../fwp/logging`
- `https://learn.microsoft.com/en-us/windows/win32/api/evntrace/nf-evntrace-starttracew`
- `https://learn.microsoft.com/en-us/windows/uwp/communication/interprocess-communication`
- `https://learn.microsoft.com/en-us/previous-versions/windows/it-pro/windows-10/security/threat-protection/auditing/event-4656` and `event-5157`
- `https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/`

Other:
- Chromium `docs/design/sandbox.md` and `sandbox/win/src/security_level.h`
- BuildXL (`https://github.com/microsoft/BuildXL`): `Documentation/Specs/Sandboxing.md`, `Public/Src/Sandbox/Windows/DetoursServices/DetoursServices.cpp`
- Detours wiki FAQ (`https://github.com/microsoft/Detours/wiki/FAQ`), `https://cygwin.com/faq.html` (BLODA section)
- `https://projectzero.google/2021/08/understanding-network-access-windows-app.html` (SECONDARY)
