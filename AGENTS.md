# Repository instructions

## Project

Toboggan turns an existing remote command execution primitive into a semi-interactive post-exploitation terminal. It does not discover or establish the initial RCE.

Read [`DEVELOPMENT.md`](DEVELOPMENT.md) when changing execution, OS detection, target command discovery, command transformations, actions, FIFO behavior, or local and remote artifacts. For focused changes, read only the relevant section and its linked source files.

When preparing a commit, first bring the current branch up to date with its configured upstream using `git pull --ff-only`; never commit against stale remote history. If it refuses because history has diverged, stop and reconcile deliberately rather than forcing a rebase. Then follow [`CONTRIBUTING.md`](CONTRIBUTING.md).

## Core contracts

- A user execution module exposes `execute(command, timeout)` and returns clean command output as text.
- A user execution module may optionally expose `setup(argv)`. Toboggan forwards the command-line tokens after `--` to it before the session starts, so the module can parse its own arguments and initialise itself. This is additive: `execute(command, timeout)` stays the only required entry point, and a module without `setup` is unaffected.
- Keep transport-specific behavior in execution modules or handlers; keep target-side execution behavior in the executor, helpers, and actions.
- Put platform-dependent operations in OS-specific helpers or `linux.py`/`windows.py` action modules.
- Do not add a `windows.py` variant for an action whose workflow is inherently Linux/Unix-centric (e.g. `imds`, `kube_check`). Ship the `linux.py` module only; the action is then offered on Linux targets, and a Windows variant is added later only when there is a real need for it. The reverse holds for Windows-only workflows.
- Preserve Linux command-discovery fallback order and caching unless intentionally redesigning it.
- Target-side commands must stay POSIX wherever possible, so they run on BusyBox and embedded targets as well as GNU systems. Prefer behavior POSIX already specifies (for example, `grep` prefixing filenames when given several file operands) over convenience flags; GNU-only flags such as `grep -H`, `grep -a`, `ps --forest` or `ls --color` are rejected outright by many targets. When a non-POSIX construct is genuinely needed, probe for it and fall back rather than assuming it works.
- Always resolve target-side utilities through `get_command_location()` instead of hardcoding bare names or absolute paths. This respects the command-discovery cache, works with custom PATH entries, and keeps output consistent when the same binary lives at different locations across targets.
- User actions override built-in actions with the same name.
- Custom execution modules and actions are trusted local Python code, not sandboxed extensions.
- Document any new local or remote artifacts and their cleanup behavior.
- Treat target cleanup as best-effort and keep cleanup possible when an operation fails partway through.

## Verification

Run the affected tests, or the full suite with:

```shell
uv run pytest -v
```
