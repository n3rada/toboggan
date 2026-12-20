# Development Guide

This guide covers the technical architecture, project layout, and instructions for extending Toboggan. See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the contribution workflow and commit conventions.

## 🏛️ Architecture

Toboggan's runtime is a pipeline: the CLI parses arguments and loads an **execution module** (user script, Burp request, or shell wrapper), feeds it to the **Executor** singleton, which drives the **Terminal** prompt loop. Every command typed by the operator flows through optional obfuscation, the executor, and back.

```mermaid
%% Generated with https://gitdiagram.com/n3rada/toboggan and corrected against the source
flowchart TD

subgraph group_operator["Operator machine"]
  node_operator(("Operator"))
  node_cli["CLI<br/>cli.py"]
  node_terminal["Interactive terminal<br/>terminal.py"]
  node_history["Optional command history"]
  node_executor["Command executor<br/>executor.py"]
  node_transform["Obfuscation / transport base64"]
  node_action_manager["Action manager<br/>action.py"]
  node_actions["File transfer and<br/>post-exploitation actions"]
  node_fifo["Linux FIFO action"]
  node_os_helpers["Linux / Windows helpers"]
  node_target["Target context<br/>target.py"]
  node_utilities["Logs, tokens, JWTs,<br/>and binary cache"]
end

subgraph group_backends["Exactly one selected execution backend"]
  node_rce_module["User RCE module"]
  node_burp["Burp request<br/>burpsuite.py"]
  node_wrapper["Command wrapper<br/>os_command.py"]
end

node_remote_target(("Remote system"))
node_persistent_shell["Persistent shell process<br/>stdin FIFO + output file"]

node_operator -->|"starts"| node_cli
node_cli -->|"configures"| node_executor
node_cli -->|"opens"| node_terminal
node_terminal -->|"raw command"| node_executor
node_terminal -->|"records locally"| node_history
node_terminal -->|"!action"| node_action_manager
node_action_manager -->|"runs"| node_actions
node_action_manager -->|"starts"| node_fifo
node_actions -->|"remote_execute()"| node_executor
node_fifo -->|"write and poll commands"| node_executor
node_executor -->|"uses"| node_os_helpers
node_executor -->|"stores"| node_target
node_executor -->|"optionally applies"| node_transform
node_executor -->|"uses"| node_utilities

node_executor -.->|"calls execute(command, timeout) on one"| node_rce_module
node_executor -.->|"calls execute(command, timeout) on one"| node_burp
node_executor -.->|"calls execute(command, timeout) on one"| node_wrapper
node_rce_module -->|"RCE transport"| node_remote_target
node_burp -->|"HTTP request"| node_remote_target
node_wrapper -->|"wrapped local command"| node_remote_target
node_remote_target -.->|"transport response"| node_rce_module
node_remote_target -.->|"HTTP response"| node_burp
node_remote_target -.->|"command output"| node_wrapper
node_rce_module -.->|"clean text"| node_executor
node_burp -.->|"response text"| node_executor
node_wrapper -.->|"decoded stdout"| node_executor
node_fifo -->|"creates and controls"| node_persistent_shell
node_persistent_shell --- node_remote_target

click node_cli "https://github.com/n3rada/toboggan/blob/main/src/toboggan/cli.py"
click node_executor "https://github.com/n3rada/toboggan/blob/main/src/toboggan/core/executor.py"
click node_terminal "https://github.com/n3rada/toboggan/blob/main/src/toboggan/core/terminal.py"
click node_action_manager "https://github.com/n3rada/toboggan/blob/main/src/toboggan/core/action.py"
click node_actions "https://github.com/n3rada/toboggan/tree/main/src/toboggan/core/actions"
click node_fifo "https://github.com/n3rada/toboggan/blob/main/src/toboggan/core/actions/fifo/linux.py"
click node_os_helpers "https://github.com/n3rada/toboggan/tree/main/src/toboggan/core/helpers"
click node_target "https://github.com/n3rada/toboggan/blob/main/src/toboggan/core/target.py"
click node_utilities "https://github.com/n3rada/toboggan/tree/main/src/toboggan/core/utils"
click node_burp "https://github.com/n3rada/toboggan/blob/main/src/toboggan/core/handlers/burpsuite.py"
click node_wrapper "https://github.com/n3rada/toboggan/blob/main/src/toboggan/core/handlers/os_command.py"

classDef toneBlue fill:#dbeafe,stroke:#2563eb,stroke-width:1.5px,color:#172554
classDef toneAmber fill:#fef3c7,stroke:#d97706,stroke-width:1.5px,color:#78350f
classDef toneMint fill:#dcfce7,stroke:#16a34a,stroke-width:1.5px,color:#14532d
classDef toneRose fill:#ffe4e6,stroke:#e11d48,stroke-width:1.5px,color:#881337
classDef toneIndigo fill:#e0e7ff,stroke:#4f46e5,stroke-width:1.5px,color:#312e81
class node_cli,node_terminal,node_executor toneBlue
class node_rce_module,node_burp,node_wrapper toneAmber
class node_action_manager,node_actions,node_fifo,node_persistent_shell toneMint
class node_history,node_transform,node_os_helpers,node_target,node_utilities toneRose
class node_operator,node_remote_target toneIndigo
```

The initial architecture diagram was generated with [GitDiagram](https://gitdiagram.com/n3rada/toboggan) and corrected to match the implementation.

### Key Components

| Component | File | Role |
|---|---|---|
| **CLI** | [`cli.py`](src/toboggan/cli.py) | Parses arguments, loads the execution module via [`modwrap`](https://pypi.org/project/modwrap/), bootstraps logging, creates the `Executor` |
| **Executor** | [`core/executor.py`](src/toboggan/core/executor.py) | Singleton that wraps the `execute()` callable. Handles OS detection, shell validation, command transformations, command-size probing, and response-time tracking |
| **Terminal** | [`core/terminal.py`](src/toboggan/core/terminal.py) | `prompt-toolkit` REPL with tab-completion, command history, action dispatch (`!` prefix), and FIFO session management |
| **Target** | [`core/target.py`](src/toboggan/core/target.py) | Holds the detected remote OS, user, hostname, initial working directory, and optional system information and architecture |
| **OSHelper** | [`core/helpers/`](src/toboggan/core/helpers/) | Abstract [`base.py`](src/toboggan/core/helpers/base.py) + OS-specific [`linux.py`](src/toboggan/core/helpers/linux.py) and [`windows.py`](src/toboggan/core/helpers/windows.py) for user lookup, path formatting, command location, named-pipe lifecycle |
| **ActionsManager** | [`core/action.py`](src/toboggan/core/action.py) | Discovers and dynamically loads action modules from both system ([`core/actions/`](src/toboggan/core/actions/)) and user directories; resolves OS-specific files (`linux.py` / `windows.py`) |
| **Handlers** | [`core/handlers/`](src/toboggan/core/handlers/) | Built-in execution backends: [`os_command.py`](src/toboggan/core/handlers/os_command.py) (shell wrapper via `subprocess`) and [`burpsuite.py`](src/toboggan/core/handlers/burpsuite.py) (Burp XML request replay via `httpx`) |
| **Utilities** | [`core/utils/`](src/toboggan/core/utils/) | Shared helpers: [`common.py`](src/toboggan/core/utils/common.py) (encoding, tokens, path validation, HTML analysis), [`jwt.py`](src/toboggan/core/utils/jwt.py) (JWT parsing), [`logbook.py`](src/toboggan/core/utils/logbook.py) (Loguru setup + XDG log paths), [`binaries.py`](src/toboggan/core/utils/binaries.py) (static binary management), [`navigator.py`](src/toboggan/core/utils/navigator.py) (reusable full-screen browser that fetches nested data on demand), [`table.py`](src/toboggan/core/utils/table.py) (ASCII table rendering for action output, capped to the terminal width) |

## 🔬 Execution Internals

### Startup and Execution Backends

[`cli.py`](src/toboggan/cli.py) selects exactly one command transport:

- A user module whose callable is `execute(command, timeout)`.
- A saved Burp request handled by [`burpsuite.py`](src/toboggan/core/handlers/burpsuite.py), with `||cmd||` replaced in its URL, headers, or body.
- A local command template handled by [`os_command.py`](src/toboggan/core/handlers/os_command.py), with the target command substituted for `||cmd||`.

The supplied callable is trusted local Python code and is not sandboxed. It owns authentication, protocol details, transport encoding, response extraction, and returning clean text. Toboggan then creates the [`Executor`](src/toboggan/core/executor.py), detects the target, and starts the [`Terminal`](src/toboggan/core/terminal.py).

### Module Arguments (`--` passthrough)

A user module often needs its own configuration — credentials, a target address, a session file. Everything on the command line after a `--` separator is forwarded verbatim to the module and never parsed by toboggan:

```shell
toboggan ./exploit.py -- --username admin --password 's3cr3t' --target 10.0.0.1
```

[`split_module_args()`](src/toboggan/cli.py) binds the module positional that precedes the `--` as usual (via `parse_known_args`, which also preserves the GNU end-of-options use of `--`, e.g. `--proxy -- exploit.py`) and returns the trailing tokens. After the module is loaded and its `execute` signature validated, but before the `Executor` is created, toboggan hands those tokens to the module's optional `setup(argv)` hook. The hook is where the module runs its own `argparse` and establishes state (logs in, opens a session) so that later `execute(command, timeout)` calls succeed.

`setup(argv)` is optional and additive: a module that needs no arguments omits it, and `execute(command, timeout)` remains the only required entry point. Passing arguments after `--` to a module that defines no `setup` is an error, as is using `--` passthrough without a module source. Toboggan logs only the number of forwarded tokens, never their values, which may carry credentials.

### Target Detection and Context

Unless `--os` is supplied, [`Executor.__guess_os()`](src/toboggan/core/executor.py) tries `ls /`, then `ver`, and otherwise assumes Linux. During initialization it uses the chosen OS helper to query the current user, hostname, and path. [`Target`](src/toboggan/core/target.py) stores those results. Its architecture is populated only when `system_info` is explicitly provided; normal executor initialization does not currently do so.

Linux shell selection tries `$0`, `zsh`, `bash`, and `sh`, validating them through common lookup commands. Windows initializes either CMD or PowerShell detection in [`WindowsHelper`](src/toboggan/core/helpers/windows.py), while named-pipe support remains Linux-only.

### Command Execution Pipeline

All raw terminal commands and action commands eventually call [`Executor.remote_execute()`](src/toboggan/core/executor.py):

1. Apply target-side obfuscation when enabled.
2. Apply transport-level base64 wrapping when enabled.
3. Invoke the selected `execute(command, timeout)` callable.
4. Track the rolling response time and retry failures up to three times.
5. Decode obfuscated output and return it as text.

Obfuscation and base64 wrapping have different contracts. The obfuscation actions create executable target-side decoding pipelines and encoded responses: [`Linux implementation`](src/toboggan/core/actions/obfuscate/linux.py) and [`Windows implementation`](src/toboggan/core/actions/obfuscate/windows.py). `-b64` only encodes the string handed to `execute()`; the transport or target must decode and evaluate it.

The maximum command size is initially 2048 bytes. `!size` can probe or set it. Uploads and downloads automatically probe and cache a size when none has been configured; a per-transfer `command_size` override bypasses this probe. Short transfers reduce their chunk size without changing the session setting. Upload payloads account for the complete command, including paths, offsets, and the CMD-to-PowerShell wrapper, before executor transformations. Writes use explicit offsets and acknowledge the staged file length, allowing retries without duplicate appends; a final checksum mismatch fails the upload. `remote_execute()` does not automatically split arbitrary commands.

### Linux Command Discovery

The OS-independent contract is defined in [`helpers/base.py`](src/toboggan/core/helpers/base.py), while [`LinuxHelper.get_command_location()`](src/toboggan/core/helpers/linux.py) resolves a target utility in this order:

1. Return a cached result, including a cached miss.
2. Test executable files under the operator-supplied `--path` and `--paths` directories.
3. Use `/bin/busybox <command>` if BusyBox has previously been checked and exposes the applet.
4. Retry the lookup method that previously succeeded.
5. Try `command -v`, `which`, `type`, and `whence` in sequence.
6. Cache and return an empty result if all methods fail.

Actions should use `self._os_helper.get_command_location()` when utility availability or a constrained `PATH` matters. `!paths add` updates custom locations, while `!paths clear` clears the command-location cache. Empty locations must be treated as unsupported commands rather than executable paths.

BusyBox detection is lazy through `LinuxHelper.is_busybox_present`; `get_command_location()` itself does not trigger the check. Preserve that distinction or test and document an intentional change to it.

### Static Binary Deployment

`!drop_bin <local_path> [remote_path]` uploads an operator-supplied binary. `!drop_static <name> [remote_path]` instead resolves a supported build (`busybox`, `curl`, or `kubectl`), validates its SHA-256, uploads it, makes it executable, and registers the exact remote path with Linux command discovery. Curl uses GitHub's latest static-curl release metadata, while kubectl uses Kubernetes' current `stable.txt` and matching checksum. BusyBox retains a known official static fallback because its binary directory has no equivalent current-release contract.

Static binaries use versioned operating-system and architecture cache paths beneath the operator's XDG cache. Architecture aliases must be normalised explicitly; unknown or unsupported combinations fail rather than selecting a guessed build. Release fetching intentionally disables HTTPS certificate verification for intercepted assessment environments. The resolved digest is stored beside each cache entry, and a release-lookup failure may use only the latest matching cache entry that still passes that digest.

A dropped BusyBox is validated with `--list`, after which its applets resolve as `<dropped-path> <applet>`. Registration clears earlier cached misses. This is explicit operator-triggered target modification, never an automatic side effect of a failed command lookup. A transfer still requires the upload and executable-permission primitives needed to bootstrap the binary.

### Actions and FIFO Sessions

[`ActionsManager`](src/toboggan/core/action.py) discovers compatible `linux.py` or `windows.py` files beneath [`core/actions/`](src/toboggan/core/actions/) and the platform user-data directory. User modules take precedence over built-ins. Standard actions inherit `BaseAction`; persistent channels inherit `NamedPipe`.

Actions that let the operator browse remote data expose a `loader` with `list(path)` and `read(path)` and hand it to [`browse_tree()`](src/toboggan/core/utils/navigator.py), which fetches one directory listing or one leaf per keypress as the operator descends and caches what it fetched. Browsing is therefore lazy and opsec-friendly: one keypress maps to at most one target request, and nothing is dumped up front. The loader must raise `LoaderError` on failure (shown in place), and the caller suppresses host logging (`logger.disable`/`logger.enable`) around the full-screen app so remote-exec output cannot corrupt the screen. The app is safe to start because the terminal's `PromptSession` is idle while an action runs; fall back to plain output when stdin/stdout is not a TTY. [`imds`](src/toboggan/core/actions/imds/common.py) is the reference: its Linux module ([`linux.py`](src/toboggan/core/actions/imds/linux.py), curl/wget) only sends one HTTP request, while path rules, IMDSv2 negotiation, the capped recursive walk, and the `ImdsLoader` live in the shared `common.py`. It ships a Linux module only, so `!imds` is offered on Linux targets.

The Linux [`FIFO action`](src/toboggan/core/actions/fifo/linux.py) creates an input FIFO and starts a long-lived `tail -f <stdin> | <shell> > <stdout> 2>&1` pipeline. Each operator command is written to the FIFO through the original RCE channel, while a daemon thread polls and truncates the output file. This preserves shell state but does not provide a real PTY or forward control characters. On exit, Toboggan stops the poller, kills the recorded pipeline process, and removes both paths.

### Files, State, and Cleanup

- The executor creates its remote working directory lazily, when an action first needs it, and attempts recursive deletion on normal exit. See [`Executor.working_directory`](src/toboggan/core/executor.py).
- File transfers stage encoded data remotely; downloads also use local temporary files: [`upload actions`](src/toboggan/core/actions/upload/) and [`download actions`](src/toboggan/core/actions/download/).
- Uploads stage one random Base64 file in the remote working directory (with a `.b64` suffix on Windows). The staged file is removed in `finally` on completion, failure, or interruption. The destination is retained even if checksum verification fails, and the failure is reported; no local temporary files are created by upload.
- Downloads stage a random `.b64` file on Linux, or `.zip` and `.zip.b64` files on Windows, inside the executor's remote working directory. On Linux the file is piped through the first available compressor (`tar`, `gzip`) before base64-encoding; when none is present the file is transferred uncompressed. Cleanup is attempted in `finally`, including when preparation, size retrieval, transfer, or extraction fails. Local encoded data and archives live in a `TemporaryDirectory` that is removed on success or failure; extracted output remains at the requested destination. Cleanup failures report the remote paths for manual removal.
- Linux transfers treat `base64` as optional, because minimal and BusyBox-only targets may not ship it. Windows keeps using `[Convert]::ToBase64String` unconditionally.
  - Upload stages a `sh` script of `printf "\ooo"` statements instead of Base64 text and decodes it with `sh <staged> > <destination>`. Statements are separated with `;` and formats are double-quoted, so the staged text holds no newline and no single quote and still travels inside the same single-quoted `printf %s` chunk command. The payload grows to four bytes of command per file byte. The fallback needs `sh` in addition to the usual `printf`, `dd`, `wc`, and `rm`, and the staged script is the same single artifact removed in `finally`.
  - Download pipes the archive through `od -A n -v -t x1 | tr -cd '0-9a-f'`, or through `hexdump -v -e '/1 "%02x"'` when `tr` is missing, and stages a `.hex` file that Python decodes with `bytes.fromhex()`. The dump must contain hex digits only, because chunks are sliced by byte offset: `-v` keeps duplicate lines that `od` would collapse into `*`, and the `tr` filter drops its padding and line breaks.
- The FIFO action creates random remote paths under `/dev/shm`, `/tmp`, or `/var/tmp` unless paths are supplied.
- `ssh_backdoor` modifies `authorized_keys` and writes a private key to the operator's current directory. See [`ssh_backdoor/linux.py`](src/toboggan/core/actions/ssh_backdoor/linux.py).
- `imds` and `kube_check` only send HTTP requests from the target and create no remote files.
- `drop_bin`, `drop_static`, and `peas` deliberately leave useful target artifacts or asynchronous work behind. See [`core/actions/`](src/toboggan/core/actions/).
- Logs (rotating JSONL file `toboggan.jsonl`), optional persistent command history, and downloaded static binaries use XDG or platform data directories. See [`logbook.py`](src/toboggan/core/utils/logbook.py), [`terminal.py`](src/toboggan/core/terminal.py), and [`binaries.py`](src/toboggan/core/utils/binaries.py).

Cleanup is best-effort. Transport failure, forceful termination, or a failed partial action can leave remote artifacts behind, so actions that create them should retain enough information to remove them explicitly.

## 📂 Project Layout

```
src/toboggan/
├── __init__.py              # Version resolution (importlib.metadata → pyproject.toml fallback)
├── __main__.py              # python -m toboggan entry point
├── banner.py                # ASCII art banner
├── cli.py                   # Argument parsing, module loading, Executor bootstrap
└── core/
    ├── executor.py          # Singleton: remote execution, OS detection, obfuscation
    ├── target.py            # Remote system info (OS, user, hostname, arch)
    ├── terminal.py          # prompt-toolkit REPL, action dispatch, FIFO management
    ├── action.py            # BaseAction, NamedPipe ABCs, ActionsManager (discovery + loading)
    ├── actions/             # Built-in action plugins (one subdir per action)
    │   ├── download/        #   linux.py + windows.py
    │   ├── upload/          #   linux.py + windows.py
    │   ├── fifo/            #   linux.py (mkfifo forward shell)
    │   ├── obfuscate/        #   Target-side AES/base64 command wrapping
    │   ├── deobfuscate/      #   Decode obfuscated command output
    │   ├── imds/            #   common.py (shared IMDS logic) + linux.py (curl/wget)
    │   └── ...              #   netcheck, ip, users, history, privbins, ssh_find, …
    ├── handlers/            # Execution backends
    │   ├── os_command.py    #   subprocess wrapper (--cmd-wrapper)
    │   └── burpsuite.py     #   Burp XML request replay (--request)
    ├── helpers/             # OS-specific logic
    │   ├── base.py          #   OSHelperBase ABC
    │   ├── linux.py         #   LinuxHelper: command location, busybox, named pipes
    │   └── windows.py       #   WindowsHelper: PowerShell detection, path formatting
    └── utils/
        ├── common.py        # Encoding, tokens, path validation, HTML analysis
        ├── jwt.py           # JWT parsing and TokenReader
        ├── logbook.py       # Loguru config, XDG log directory resolution
        ├── binaries.py      # Static binary cache management
        └── navigator.py     # TreeNavigator + browse_tree() (prompt_toolkit TUI)
```

## 🎬 Adding a New Action

### Step 1: Create the Action Directory

Create a subdirectory under `src/toboggan/core/actions/` named after your action, with OS-specific files:

```
src/toboggan/core/actions/
  my_action/
    linux.py      # Linux implementation
    windows.py    # Windows implementation (optional)
```

Ship only the module(s) the action's workflow actually needs. An action that is inherently Linux/Unix-centric (such as [`imds`](src/toboggan/core/actions/imds/) or [`kube_check`](src/toboggan/core/actions/kube_check/)) provides `linux.py` alone and is simply offered on Linux targets; do not add a `windows.py` for symmetry — add it later only when there is a real need. Share OS-agnostic logic in a `common.py` the OS-specific modules import.

### Step 2: Implement the Action Class

For a standard action, inherit from `BaseAction` and implement `run()`:

```python
from toboggan.core.action import BaseAction


class MyAction(BaseAction):
    DESCRIPTION = "Short description shown in !help"

    def run(self, target_path, recursive=False):
        # self._executor  - remote command execution
        # self._os_helper - OS-specific helpers (command lookup, path formatting, etc.)

        result = self._executor.remote_execute(f"ls -la {target_path}")
        return result
```

For a named-pipe (FIFO) action, inherit from `NamedPipe` and implement `setup()`, `execute()`, and `_stop()`:

```python
from toboggan.core.action import NamedPipe


class MyPipe(NamedPipe):
    DESCRIPTION = "Interactive pipe-based session"

    def setup(self):
        # Create pipes on the remote system
        ...

    def execute(self, command):
        # Send command through the pipe
        ...

    def _stop(self):
        # Clean up pipes and background processes
        ...
```

Actions are automatically discovered by `ActionsManager`, no registration needed. The filename (`linux.py` / `windows.py`) determines which OS the action is available for.

### Step 3: User Actions (BYOA)

User-defined actions follow the same structure but live in the user data directory:

| Platform | Path |
|---|---|
| Linux/macOS | `$XDG_DATA_HOME/toboggan/actions/` (default: `~/.local/share/toboggan/actions/`) |
| Windows | `%LOCALAPPDATA%\toboggan\actions\` |

User actions take priority over built-in ones with the same name, allowing overrides.

## 🧪 Testing

Run the test suite with:

```shell
uv run pytest -v
```

Tests are in the `tests/` directory. Platform-specific tests use `@pytest.mark.skipif` to run only on the appropriate OS (e.g., Windows logbook path tests skip on Linux and vice versa).
