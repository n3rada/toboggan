# toboggan/core/terminal.py

# Built-in imports
import os
import posixpath
import re
import shlex
import sys
from collections.abc import Iterable
from pathlib import Path

# External library imports
from loguru import logger
from modwrap import ModuleWrapper
from prompt_toolkit import PromptSession
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory, ThreadedAutoSuggest
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.cursor_shapes import CursorShape
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.history import FileHistory, InMemoryHistory, ThreadedHistory

from .action import NamedPipe
from .executor import Executor
from .filemap import RemoteFileMap
from .utils.navigator import LoaderError, browse_tree as _browse_tree

# Local library imports
from .utils import logbook


class _FileMapLoader:
    """Adapter bridging a RemoteFileMap to the navigator's Loader protocol.

    A directory that is not cached yet is listed on the target through
    *fetch*, so opening a node in the browser costs one remote ``ls``.
    """

    def __init__(self, filemap: RemoteFileMap, fetch: callable = None):
        self._filemap = filemap
        self._fetch = fetch
        self.navigator = None

    def list(self, path: str) -> list[tuple[str, str, bool]]:
        clean = posixpath.normpath(path.rstrip("/") or "/")
        bucket = self._filemap.entries(clean)
        if bucket is None and self._fetch is not None:
            if self.navigator:
                self.navigator.status = f"listing {clean} ..."
            self._fetch(clean)
            bucket = self._filemap.entries(clean)
            if self.navigator:
                count = len(bucket) if bucket else 0
                self.navigator.status = f"listed {clean} ({count} entries)"
        if bucket is None:
            raise LoaderError("not explored yet — ls this directory to cache it")

        # Detail leads the label, as in ``ls -l``, so the navigator's trailing
        # slash for a directory lands on the name.
        details = {name: self._filemap.detail(clean, name) for name in bucket}
        width = max((len(d) for d in details.values()), default=0)
        result = []
        for name, is_dir in bucket.items():
            child = posixpath.join(clean, name)
            detail = details[name]
            label = f"{detail:<{width}}  {name}" if width else name
            if is_dir is not False:
                result.append((label, child + "/", True))
            else:
                result.append((label, child, False))
        return result

    def read(self, path: str) -> str:
        raise LoaderError("no content cached — cat this file to see it")


class TerminalCompleter(Completer):
    """Completer for terminal commands, actions, and remote filesystem paths."""

    def __init__(self, prefix: str, executor: Executor, filemap: RemoteFileMap, cwd_fn: callable):
        self._prefix = prefix
        self._executor = executor
        self._filemap = filemap
        self._cwd_fn = cwd_fn

        # Built-in commands with descriptions (including aliases)
        self._builtins = {
            "exit": "Exit the terminal",
            "e": "Exit the terminal (alias)",
            "ex": "Exit the terminal (alias)",
            "help": "Show help message",
            "h": "Show help message (alias)",
            "size": "Probe or manually set the max command size",
            "cmdsize": "Probe or manually set the max command size (alias)",
            "debug": "Toggle debug mode on/off",
            "trace": "Toggle trace mode on/off",
            "paths": "Show custom paths and command location cache",
            "obfuscate": "Toggle command obfuscation on/off",
            "b64": "Toggle base64 wrapping of commands before execute()",
            "map": "Show cached remote filesystem tree",
        }

    def get_completions(self, document: Document, complete_event) -> Iterable[Completion]:
        """Yield completions for built-in commands, actions, and remote paths."""
        text = document.text_before_cursor

        if not text:
            return

        if text.startswith(self._prefix):
            yield from self._complete_builtins(text)
            return

        yield from self._complete_paths(text)

    def _complete_builtins(self, text: str) -> Iterable[Completion]:
        text = text[len(self._prefix) :].lstrip()
        available_actions = self._executor.action_manager.get_actions()

        if not text:
            for cmd, desc in self._builtins.items():
                yield Completion(cmd, start_position=0, display_meta=desc)
            for action_name, action_info in available_actions.items():
                yield Completion(
                    action_name,
                    start_position=0,
                    display_meta=action_info.get("description", "No description available"),
                )
            return

        for cmd, desc in self._builtins.items():
            if cmd.startswith(text):
                yield Completion(cmd[len(text) :], display_meta=desc)

        for action_name, action_info in available_actions.items():
            if action_name.startswith(text):
                yield Completion(
                    action_name[len(text) :],
                    display_meta=action_info.get("description", "No description available"),
                )

    def _complete_paths(self, text: str) -> Iterable[Completion]:
        """Complete remote filesystem paths from the cached filemap."""
        parts = text.split()
        if not parts:
            return

        is_cd = parts[0] == "cd"

        if text.endswith(" "):
            partial = ""
            replace_len = 0
        elif len(parts) >= 2:
            partial = parts[-1]
            replace_len = len(partial)
        else:
            return

        cwd = self._cwd_fn()
        matches = self._filemap.completions(partial, cwd, dirs_only=is_cd)

        if "/" in partial:
            prefix_in_dir = partial.rsplit("/", 1)[1]
        else:
            prefix_in_dir = partial

        for name, is_dir in matches:
            suffix = "/" if is_dir else ""
            yield Completion(
                name + suffix,
                start_position=-len(prefix_in_dir),
                display=name + suffix,
            )


class Terminal:
    """Interactive terminal interface for executing commands on a remote target.

    Provides a prompt-based interface with command history, auto-completion,
    and support for both regular command execution and FIFO-based sessions.
    """

    def __init__(
        self,
        executor: Executor,
        prefix="!",
        history: bool = False,
        log_level: str = "INFO",
    ):
        """Initialize the Terminal instance.

        Args:
            executor: The Executor instance for running remote commands.
            prefix: Command prefix for built-in actions (default: '!').
            history: Whether to enable persistent command history (default: False).
            log_level: Initial logging level (default: 'INFO').
        """
        filemap_path = None

        if history:
            # Store history alongside logs in XDG_STATE_HOME
            if os.name == "nt":
                base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
            else:
                base = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
            self.__history_dir = base / "toboggan" / "history"
            self.__history_dir.mkdir(parents=True, exist_ok=True)

            # Create unique history file using hostname
            self.__history_file = self.__history_dir / f"{executor.target.hostname}_history"

            # Create the history file first if it doesn't exist
            self.__history_file.touch(exist_ok=True)

            # Set permissions to 0600 (rw-------)
            try:
                os.chmod(self.__history_file, 0o600)
            except PermissionError as e:
                logger.warning(f"Could not set secure permissions on history file: {e}")

            history_backend = ThreadedHistory(FileHistory(str(self.__history_file)))
            logger.info(f"Persistent command history: {self.__history_file}")

            filemap_path = self.__history_dir / f"{executor.target.hostname}_filemap.json"

        else:
            history_backend = ThreadedHistory(InMemoryHistory())
            logger.info("In-memory command history (use --history to persist).")

        self.__target = executor.target
        self.__executor = executor
        self.__prefix = prefix

        self.__user_has_cd = False
        self.__prev_pwd = None
        self.__chaining_supported: bool | None = None
        self.__filemap = RemoteFileMap(persist_path=filemap_path)

        self.__log_level = log_level

        # Create prompt session with completer
        self.__prompt_session = PromptSession(
            cursor=CursorShape.BLINKING_BEAM,
            multiline=False,
            enable_history_search=True,
            wrap_lines=True,
            auto_suggest=ThreadedAutoSuggest(auto_suggest=AutoSuggestFromHistory()),
            history=history_backend,
            completer=TerminalCompleter(
                prefix, executor, self.__filemap, lambda: self.__target.pwd or "/"
            ),
        )

    # Private Methods
    def _exit(self) -> bool:
        """Clean up and exit the terminal session.

        Stops any active FIFO sessions and deletes the remote working directory.

        Returns:
            bool: True if terminal should exit completely, False if it should continue.
        """
        logger.info("Sliding back up the toboggan")

        if self.__target.os == "linux" and self.__executor.os_helper.is_fifo_active():
            self.__executor.os_helper.stop_named_pipe()
            return False

        self.__filemap.save()
        self.__executor.delete_working_directory()
        return True

    # Public Methods
    def start(self) -> int:
        """Start the interactive terminal session.

        Runs the main command loop, handling user input, executing commands,
        and dispatching to appropriate handlers (built-in commands, actions, or remote execution).
        Continues until the user exits or an unrecoverable error occurs.

        Returns:
            int: Exit code (0 for normal exit or EOF/Control-D, 130 for SIGINT/Control-C)
        """
        result = None
        user_input = ""

        logger.info(f"Prefix set to '{self.__prefix}' — use '{self.__prefix}h' for available commands.")

        try:
            while True:
                try:
                    user_input = self.__prompt_session.prompt(
                        message=self.__prompt(), rprompt=self.__rprompt
                    )
                    if not user_input:
                        continue
                except EOFError:
                    # Control-D pressed - normal exit
                    self._exit()
                    return 0
                except KeyboardInterrupt:
                    # Control-C pressed - check if buffer has text first
                    if self.__prompt_session.app.current_buffer.text:
                        continue

                    if self._exit():
                        return 130  # SIGINT exit code

                    continue

                except Exception as exc:
                    logger.warning(f"Exception occurred: {exc}")
                    continue
                else:
                    if not user_input.startswith(self.__prefix):
                        if self.__target.os == "linux" and self.__executor.os_helper.is_fifo_active():
                            self.__executor.os_helper.fifo_execute(user_input)
                            continue

                        # Intercept standalone cd commands
                        stripped = user_input.strip()
                        try:
                            parts = shlex.split(stripped)
                        except ValueError:
                            parts = stripped.split(maxsplit=1)

                        if parts and parts[0] == "cd" and len(parts) <= 2:
                            self.__handle_cd(parts)
                            continue

                        # Prepend cd prefix when the user has changed directory
                        command = user_input
                        if self.__user_has_cd and self.__target.pwd:
                            command = self.__executor.os_helper.format_cd_prefix(self.__target.pwd) + command

                        try:
                            if result := self.__executor.remote_execute(command=command):
                                self.__feed_filemap(user_input, result)
                                print(result)

                            continue
                        except KeyboardInterrupt:
                            print("\r", end="", flush=True)  # Clear the ^C
                            logger.warning("Keyboard interruption received during remote command execution.")
                            continue
                        except Exception as exc:
                            logger.error(f"Command execution failed: {exc}")
                            continue

                    try:
                        command_parts = shlex.split(user_input[len(self.__prefix) :].strip())
                    except ValueError as e:
                        logger.error(f"Command parsing failed: {e}")
                        continue

                    if not command_parts:
                        continue

                    command = command_parts[0].lower().replace("-", "_")

                    if command in ["e", "ex", "exit"]:
                        if self._exit():
                            return 0

                        continue

                    if command in ["help", "h"]:
                        print(self.__get_help())
                        continue

                    raw_args = command_parts[1:]

                    if command == "size" or command == "cmdsize":
                        try:
                            if len(raw_args) >= 2:
                                self.__executor.command_max_size = int(raw_args[0])
                                self.__executor.output_max_size = int(raw_args[1])
                            elif len(raw_args) == 1:
                                val = int(raw_args[0])
                                self.__executor.command_max_size = val
                                self.__executor.output_max_size = val
                            else:
                                self.__executor.command_max_size = self.__executor.calculate_max_command_size()
                                self.__executor.output_max_size = self.__executor.calculate_max_output_size()
                            logger.info(
                                f"Input (upload): {self.__executor.command_max_size} bytes | "
                                f"Output (download): {self.__executor.output_max_size} bytes"
                            )
                        except ValueError as e:
                            logger.error(f"Invalid command size: {e}")
                        except Exception as e:
                            logger.error(f"Failed to set command size: {e}")

                        continue

                    if command == "proxy":
                        proxy_vars = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy")
                        if raw_args:
                            value = raw_args[0]
                            if value.lower() == "off" or value.lower() == "none":
                                for k in proxy_vars:
                                    os.environ.pop(k, None)
                                logger.info("Proxy disabled.")
                            elif value.startswith(("http://", "https://")):
                                for k in proxy_vars:
                                    os.environ[k] = value
                                logger.info(f"Proxy set to {value}")
                            else:
                                logger.error("Invalid proxy format. Use http://host:port or 'off'.")
                        else:
                            current = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
                            if current:
                                logger.info(f"Current proxy: {current}")
                            else:
                                logger.info("No proxy configured.")
                        continue

                    if command == "timeout":
                        try:
                            if raw_args:
                                val = raw_args[0]
                                if val.lower() in ("off", "none", "default"):
                                    self.__executor.default_timeout = None
                                    logger.info("Timeout reset to default (no floor).")
                                else:
                                    self.__executor.default_timeout = float(val)
                                    logger.info(f"Default timeout set to {self.__executor.default_timeout}s.")
                            else:
                                current = self.__executor.default_timeout
                                if current is not None:
                                    logger.info(f"Default timeout: {current}s")
                                else:
                                    logger.info("No timeout floor configured (using RTT-based adjustment).")
                        except ValueError as e:
                            logger.error(f"Invalid timeout value: {e}")
                        continue

                    if command == "debug":
                        # Toggle debug mode
                        if self.__log_level == "DEBUG":
                            self.__log_level = "INFO"
                            logbook.setup_logging(self.__log_level)
                            logger.info("Debug mode disabled")
                        else:
                            self.__log_level = "DEBUG"
                            logbook.setup_logging(self.__log_level)
                            logger.info("Debug mode enabled")

                        continue

                    if command == "trace":
                        # Toggle trace mode
                        if self.__log_level == "TRACE":
                            self.__log_level = "INFO"
                            logbook.setup_logging(self.__log_level)
                            logger.info("Trace mode disabled")
                        else:
                            self.__log_level = "TRACE"
                            logbook.setup_logging(self.__log_level)
                            logger.info("Trace mode enabled")

                        continue

                    if command == "obfuscate":
                        enabled = self.__executor.toggle_obfuscation()
                        state = "on" if enabled else "off"
                        logger.info(f"Obfuscation is now {state}")
                        continue

                    if command == "b64":
                        enabled = self.__executor.toggle_base64()
                        state = "on" if enabled else "off"
                        logger.info(f"Base64 wrapping is now {state}")
                        continue

                    if command == "paths":
                        try:
                            # Handle paths subcommands
                            if raw_args and raw_args[0] in ["add", "a"]:
                                # Add new paths
                                if len(raw_args) > 1:
                                    self.__handle_paths_add(raw_args[1:])
                                else:
                                    logger.error(
                                        "No paths provided. Usage: !paths add /path1 /path2 or !paths add /path1:/path2"
                                    )
                            elif raw_args and raw_args[0] in ["clear", "c"]:
                                # Clear cache
                                self.__handle_paths_clear()
                            else:
                                # Show paths info
                                print(self.__get_paths_info())
                        except Exception as e:
                            logger.error(f"Paths command failed: {e}")

                        continue

                    if command == "map":
                        root = raw_args[0] if raw_args else self.__target.pwd or "/"
                        self.__browse_filemap(root)
                        continue

                    try:
                        actions_dict = self.__executor.action_manager.get_actions()
                    except Exception as e:
                        logger.error(f"Failed to get actions: {e}")
                        continue

                    # Check if action exists in the file system but failed to load
                    if command not in actions_dict:
                        # Try to detect if the action file exists but had loading issues
                        try:
                            action_manager = self.__executor.action_manager
                            expected_path = action_manager._action_directory / command

                            if expected_path.exists() and expected_path.is_dir():
                                # Action directory exists but didn't load - likely syntax/import error
                                logger.error(
                                    f"Action '{command}' exists but failed to load. "
                                    "Check for syntax errors or missing dependencies."
                                )
                            else:
                                # Truly unknown command
                                logger.error(f"Unknown command: '{command}'. Type '!help' to see available commands.")
                        except Exception:
                            logger.error(f"Unknown command: '{command}'. Type '!help' to see available commands.")

                        continue

                    if targeted_action := actions_dict.get(command):
                        try:
                            action_class = self.__executor.action_manager.load_action_from_path(targeted_action["path"])

                            if not action_class:
                                # Action exists in dict but failed to load from path
                                logger.error(
                                    f"Action '{command}' failed to load. Check for syntax errors or missing dependencies."
                                )
                                continue

                            # Parse args into kwargs and positionals
                            keyword_args = {}
                            positional_args = []

                            i = 0
                            while i < len(raw_args):
                                arg = raw_args[i]

                                # Handle --key=value
                                if arg.startswith("--") and "=" in arg:
                                    key, value = arg[2:].split("=", 1)
                                    # Convert hyphens to underscores for Python parameter names
                                    key = key.replace("-", "_")
                                    keyword_args[key] = value
                                    i += 1
                                    continue

                                # Handle --key value
                                if arg.startswith("--"):
                                    key = arg[2:]
                                    # Convert hyphens to underscores for Python parameter names
                                    key = key.replace("-", "_")

                                    # If next token exists and is not another --flag, treat it as value
                                    if i + 1 < len(raw_args) and not raw_args[i + 1].startswith("--"):
                                        keyword_args[key] = raw_args[i + 1]
                                        i += 2
                                    else:
                                        keyword_args[key] = True  # Boolean flag
                                        i += 1
                                    continue

                                # Handle -h (short flag for help)
                                if arg == "-h":
                                    keyword_args["h"] = True
                                    i += 1
                                    continue

                                # Handle positional argument
                                positional_args.append(arg)
                                i += 1

                            # Filter out 'executor' from keyword_args - it's injected automatically
                            if "executor" in keyword_args:
                                logger.warning("Ignoring '--executor' parameter (automatically provided)")
                                keyword_args.pop("executor")

                            # Check for help flag
                            if keyword_args.get("help") or keyword_args.get("h"):
                                print(self.__get_action_help(command, action_class))
                                continue

                            if raw_args:
                                logger.debug(f"Running '{command}' with args: {raw_args}")
                            else:
                                logger.debug(f"Running '{command}'")

                            try:
                                if issubclass(action_class, NamedPipe):
                                    self.__executor.os_helper.start_named_pipe(
                                        action_class=action_class, **keyword_args
                                    )
                                    continue

                                action = action_class(self.__executor)

                                if positional_args or keyword_args:
                                    action_output = action.run(*positional_args, **keyword_args)
                                else:
                                    action_output = action.run()

                            except TypeError as exc:
                                logger.warning(f"Incorrect arguments for '{command}': {exc}")
                                continue
                            except Exception as exc:
                                logger.error(f"Action '{command}' failed: {exc}")
                                continue

                            if action_output is not None and not isinstance(action_output, bool):
                                print(action_output)

                        except Exception as exc:
                            logger.error(f"Failed to execute action '{command}': {exc}")
                            continue

        except Exception as exc:
            logger.exception(f"Unhandled exception in terminal: {exc}")
            return 1

        # This should never be reached due to while True loop
        return 0

    # Private methods

    def __get_help(self) -> str:
        """Generate a formatted help message listing available actions and built-in commands.

        Returns:
            str: Formatted help text with action names, descriptions, and parameters.
        """
        actions = self.__executor.action_manager.get_actions()

        if not actions:
            return "No available actions found."

        # ANSI styles
        BOLD = "\033[1m"
        GREEN = "\033[92m"
        CYAN = "\033[96m"
        DIM = "\033[2m"
        RESET = "\033[0m"

        def ansi_ljust(text: str, width: int) -> str:
            """Left-justify while ignoring ANSI escape codes."""
            ansi_escape = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
            visible_length = len(ansi_escape.sub("", text))
            return text + " " * (width - visible_length)

        # Align column widths
        max_action_length = max(len(action) for action in actions) + 2

        lines = []
        lines.append(f"\n{BOLD}Available Actions:{RESET}")
        lines.append(DIM + "-" * (max_action_length + 50) + RESET)

        for action, details in sorted(actions.items()):
            description = details.get("description", "No description available")
            action_colored = f"{GREEN}{action}{RESET}"
            lines.append(f"{ansi_ljust(action_colored, max_action_length)} → {CYAN}{description}{RESET}")
            if details.get("parameters"):
                params = ", ".join(details["parameters"])
                lines.append(f"\tParameters: {params}")

        lines.append(DIM + "-" * (max_action_length + 50) + RESET)
        lines.append(f"{BOLD}Usage:{RESET} Type '!action_name' followed by parameters if required.\n")

        # Built-in commands
        lines.append(f"{BOLD}Built-in Commands:{RESET}")
        lines.append(DIM + "-" * (max_action_length + 50) + RESET)
        lines.append(
            f"{ansi_ljust(f'{GREEN}help{RESET} ({DIM}h{RESET})', max_action_length)} → "
            f"{CYAN}Show this help message.{RESET}"
        )
        lines.append(
            f"{ansi_ljust(f'{GREEN}exit{RESET} ({DIM}e, ex{RESET})', max_action_length)} → "
            f"{CYAN}Exit the toboggan shell session.{RESET}"
        )
        lines.append(
            f"{ansi_ljust(f'{GREEN}size{RESET}', max_action_length)} → "
            f"{CYAN}Probe or manually set the max command size.{RESET}"
        )
        lines.append("\tParameters: [bytes] (optional)")
        lines.append(
            f"{ansi_ljust(f'{GREEN}debug{RESET}', max_action_length)} → {CYAN}Toggle debug logging on/off.{RESET}"
        )
        lines.append(
            f"{ansi_ljust(f'{GREEN}trace{RESET}', max_action_length)} → {CYAN}Toggle trace logging on/off.{RESET}"
        )
        lines.append(
            f"{ansi_ljust(f'{GREEN}paths{RESET}', max_action_length)} → "
            f"{CYAN}Show custom paths and command location cache.{RESET}"
        )
        lines.append("\tSubcommands: add <paths>, clear")
        lines.append(
            f"{ansi_ljust(f'{GREEN}obfuscate{RESET}', max_action_length)} → "
            f"{CYAN}Toggle command obfuscation on/off.{RESET}"
        )
        lines.append(
            f"{ansi_ljust(f'{GREEN}b64{RESET}', max_action_length)} → "
            f"{CYAN}Toggle base64 wrapping of commands before execute().{RESET}"
        )
        lines.append(
            f"{ansi_ljust(f'{GREEN}map{RESET}', max_action_length)} → "
            f"{CYAN}Browse the remote filesystem; Enter lists a directory on the target.{RESET}"
        )
        lines.append("\tParameters: [root_path] (optional, default: current directory)")

        return "\n".join(lines)

    def __get_action_help(self, action_name: str, action_class) -> str:
        """Generate detailed help for a specific action.

        Args:
            action_name: Name of the action
            action_class: The action class

        Returns:
            str: Formatted help text with parameters, types, defaults, and description.
        """
        # ANSI styles
        BOLD = "\033[1m"
        GREEN = "\033[92m"
        CYAN = "\033[96m"
        YELLOW = "\033[93m"
        DIM = "\033[2m"
        RESET = "\033[0m"

        lines = []
        lines.append(f"\n{BOLD}{GREEN}Action:{RESET} {action_name}")
        lines.append(DIM + "-" * 70 + RESET)

        # Get description
        description = getattr(action_class, "DESCRIPTION", None)
        if description:
            lines.append(f"{BOLD}Description:{RESET}")
            lines.append(f"  {CYAN}{description}{RESET}")
            lines.append("")

        # Get the action info from action manager
        actions_dict = self.__executor.action_manager.get_actions()
        action_info = actions_dict.get(action_name)

        if not action_info:
            lines.append(f"{YELLOW} Could not retrieve action information{RESET}")
            lines.append("")
            lines.append(f"{BOLD}Usage:{RESET}")
            lines.append(f"  {GREEN}!{action_name}{RESET} {DIM}[--param value ..]{RESET}")
            lines.append(DIM + "-" * 70 + RESET)
            return "\n".join(lines)

        # Try to get detailed signature using modwrap
        try:
            action_path = action_info["path"]
            wrapper = ModuleWrapper(action_path)

            logger.trace(repr(wrapper))

            # Determine which method to get signature from
            class_name = action_class.__name__
            if issubclass(action_class, NamedPipe):
                method_path = f"{class_name}.__init__"
            else:
                method_path = f"{class_name}.run"

            # Get detailed signature with types and defaults
            signature = wrapper.get_signature(method_path)

            if signature:
                lines.append(f"{BOLD}Parameters:{RESET}")

                has_params = False
                for param_name, param_info in signature.items():
                    # Skip 'executor' parameter - it's injected automatically
                    if param_name == "executor":
                        continue

                    has_params = True
                    # Convert underscores to hyphens for CLI convention
                    cli_param_name = param_name.replace("_", "-")
                    param_type = param_info.get("type", "Any")
                    default_value = param_info.get("default")

                    if default_value is None and "default" not in param_info:
                        # Required parameter (no default key means required)
                        status = f"{GREEN}[required]{RESET}"
                        lines.append(f"  {YELLOW}--{cli_param_name}{RESET} {DIM}({param_type}){RESET} {status}")
                    else:
                        # Optional parameter with default
                        lines.append(
                            f"  {YELLOW}--{cli_param_name}{RESET} {DIM}({param_type}){RESET} "
                            f"{DIM}[default: {default_value}]{RESET}"
                        )

                if not has_params:
                    lines.append(f"{DIM}  No parameters required{RESET}")

                lines.append("")
            else:
                lines.append(f"{DIM}  No parameters required{RESET}")
                lines.append("")

            # Get docstring
            try:
                docstring = wrapper.get_doc(method_path)

                if docstring:
                    lines.append(f"{BOLD}Details:{RESET}")
                    # Indent each line of the docstring
                    for line in docstring.split("\n"):
                        if line.strip():
                            lines.append(f"  {DIM}{line.strip()}{RESET}")
                    lines.append("")
            except Exception as e:
                logger.debug(f"Could not extract docstring for {action_name}: {e}")

        except Exception as e:
            logger.debug(f"Could not use modwrap for {action_name}: {e}")

            # Fallback to basic parameter list from action_info
            parameters = action_info.get("parameters", [])

            if parameters:
                lines.append(f"{BOLD}Parameters:{RESET}")

                has_params = False
                for param_str in parameters:
                    # Parse parameter string format: "name (default)" or "name"
                    if "(" in param_str and param_str.endswith(")"):
                        # Has default value
                        param_name = param_str[: param_str.index("(")].strip()

                        # Skip 'executor' parameter
                        if param_name == "executor":
                            continue

                        has_params = True
                        # Convert underscores to hyphens for CLI convention
                        cli_param_name = param_name.replace("_", "-")
                        default_value = param_str[param_str.index("(") + 1 : -1].strip()

                        lines.append(f"  {YELLOW}--{cli_param_name}{RESET} {DIM}[default: {default_value}]{RESET}")
                    else:
                        # Required parameter (no default)
                        param_name = param_str.strip()

                        # Skip 'executor' parameter
                        if param_name == "executor":
                            continue

                        has_params = True
                        # Convert underscores to hyphens for CLI convention
                        cli_param_name = param_name.replace("_", "-")
                        status = f"{GREEN}[required]{RESET}"
                        lines.append(f"  {YELLOW}--{cli_param_name}{RESET} {status}")

                if not has_params:
                    lines.append(f"{DIM}  No parameters required{RESET}")

                lines.append("")
            else:
                lines.append(f"{DIM}  No parameters required{RESET}")
                lines.append("")

        # Usage example
        lines.append(f"{BOLD}Usage:{RESET}")
        lines.append(f"  {GREEN}!{action_name}{RESET} {DIM}[--param value ..]{RESET}")
        lines.append(DIM + "-" * 70 + RESET)

        return "\n".join(lines)

    def __get_paths_info(self) -> str:
        """Generate formatted information about custom paths and command location cache.

        Returns:
            str: Formatted text showing custom paths and cached command locations.
        """
        # ANSI styles
        BOLD = "\033[1m"
        GREEN = "\033[92m"
        CYAN = "\033[96m"
        YELLOW = "\033[93m"
        DIM = "\033[2m"
        RESET = "\033[0m"

        lines = []
        lines.append(f"\n{BOLD}Custom Command Paths Configuration{RESET}")
        lines.append(DIM + "-" * 70 + RESET)

        # Check if OS helper has custom paths (Linux only)
        if self.__target.os == "linux":
            os_helper = self.__executor.os_helper
            custom_paths = getattr(os_helper, "_LinuxHelper__custom_paths", [])

            if custom_paths:
                lines.append(f"{GREEN}{RESET} Custom paths are configured:")
                for i, path in enumerate(custom_paths, 1):
                    lines.append(f"  {i}. {CYAN}{path}{RESET}")
            else:
                lines.append(f"{YELLOW}{RESET} No custom paths configured (using standard detection methods)")

            lines.append("")
            lines.append(f"{BOLD}Command Location Cache{RESET}")
            lines.append(DIM + "-" * 70 + RESET)

            # Get the cache
            cache = os_helper.command_location_cache

            if cache:
                lines.append(f"{GREEN}{RESET} Cached command locations ({len(cache)} entries):")
                lines.append("")

                # Find longest command name for alignment
                max_cmd_length = max(len(cmd) for cmd in cache.keys()) if cache else 0

                for command, location in sorted(cache.items()):
                    if location:
                        lines.append(f"  {CYAN}{command.ljust(max_cmd_length)}{RESET} → {GREEN}{location}{RESET}")
                    else:
                        lines.append(f"  {CYAN}{command.ljust(max_cmd_length)}{RESET} → {DIM}(not found){RESET}")
            else:
                lines.append(f"{YELLOW}{RESET} No commands cached yet")

            lines.append("")
            lines.append(f"{DIM}Usage: !paths [add <paths>] [clear]{RESET}")
            lines.append(f"{DIM}  - !paths add /opt/bin /usr/local/bin   # Add space-separated paths{RESET}")
            lines.append(f"{DIM}  - !paths add /opt/bin:/usr/local/bin  # Add colon-separated paths{RESET}")
            lines.append(f"{DIM}  - !paths clear                        # Clear command cache{RESET}")
        else:
            lines.append(f"{YELLOW}{RESET} Custom paths feature is only available for Linux targets")

        lines.append(DIM + "-" * 70 + RESET)

        return "\n".join(lines)

    def __handle_paths_add(self, path_args: list) -> None:
        """Add new custom paths to the LinuxHelper configuration.

        Args:
            path_args: List of paths to add (can include colon-separated strings)
        """
        if self.__target.os != "linux":
            logger.error("Custom paths feature is only available for Linux targets")
            return

        os_helper = self.__executor.os_helper
        custom_paths = getattr(os_helper, "_LinuxHelper__custom_paths", [])

        new_paths = []
        for arg in path_args:
            # Support both space-separated and colon-separated paths
            if ":" in arg:
                new_paths.extend([p.strip() for p in arg.split(":") if p.strip()])
            else:
                new_paths.append(arg.strip())

        # Remove duplicates while preserving order
        added_count = 0
        for path in new_paths:
            if path not in custom_paths:
                custom_paths.append(path)
                added_count += 1
                logger.success(f"Added custom path: {path}")
            else:
                logger.info(f" Path already exists: {path}")

        # Update the LinuxHelper's custom paths
        setattr(os_helper, "_LinuxHelper__custom_paths", custom_paths)

        if added_count > 0:
            logger.success(f"Added {added_count} new custom path(s)")
        else:
            logger.info(" No new paths were added")

    def __handle_paths_clear(self) -> None:
        """Clear the command location cache."""
        if self.__target.os != "linux":
            logger.error("Custom paths feature is only available for Linux targets")
            return

        os_helper = self.__executor.os_helper
        cache = os_helper.command_location_cache
        cache_size = len(cache)

        if cache_size > 0:
            os_helper.clear_command_cache()
            logger.success(f" Cleared {cache_size} cached command location(s)")
        else:
            logger.info(" Command cache is already empty")

    def __check_chaining(self) -> bool:
        """Verify the execution module supports command chaining. Probes once, caches."""
        if self.__chaining_supported is True:
            return True
        if self.__chaining_supported is False:
            logger.warning("cd unavailable (no command chaining support)")
            return False

        # Test with the same chaining syntax the OS helper produces
        test_cmd = self.__executor.os_helper.format_cd_prefix("/") + "echo TBG_CHAIN_OK"
        try:
            result = self.__executor.remote_execute(command=test_cmd, retry=False).strip()
            self.__chaining_supported = "TBG_CHAIN_OK" in result
        except Exception:
            self.__chaining_supported = False

        if not self.__chaining_supported:
            logger.error(
                "cd unavailable: execution module does not support command chaining. "
                "Each command runs in isolation without directory context."
            )
        return self.__chaining_supported

    def __handle_cd(self, parts: list[str]) -> None:
        """Resolve a cd command remotely and update the logical working directory."""
        if not self.__check_chaining():
            return

        target_path = parts[1] if len(parts) > 1 else ""
        was_dash = target_path == "-"

        if was_dash:
            if not self.__prev_pwd:
                logger.warning("cd: OLDPWD not set")
                return
            target_path = self.__prev_pwd

        resolve_cmd = self.__executor.os_helper.resolve_cd_command(target_path)

        try:
            result = self.__executor.remote_execute(command=resolve_cmd).strip()
        except Exception:
            logger.warning(f"cd: failed to resolve '{target_path or '~'}'")
            return

        if not result:
            logger.warning(f"cd: {target_path or '~'}: No such file or directory")
            return

        # Detect shell error messages that leaked into stdout
        result_lower = result.lower()
        if "not a directory" in result_lower or "not a folder" in result_lower:
            logger.warning(f"cd: {target_path}: Not a directory")
            return

        # Validate the result looks like an absolute path
        if self.__target.os == "linux" and not result.startswith("/"):
            if "no such file" in result_lower or "not found" in result_lower:
                logger.warning(f"cd: {target_path}: No such file or directory")
            else:
                logger.warning(f"cd: {target_path}: failed to change directory")
            return
        if self.__target.os == "windows" and not (len(result) >= 2 and result[1] == ":" or result.startswith("\\\\")):
            logger.warning(f"cd: {target_path}: failed to change directory")
            return

        self.__prev_pwd = self.__target.pwd
        self.__target.pwd = result
        self.__user_has_cd = True
        self.__filemap.mark_directory(result)

        if was_dash:
            print(result)

    def __list_remote(self, directory: str) -> None:
        """List *directory* on the target and merge it into the filemap."""
        if self.__target.os == "windows":
            return
        ls = self.__executor.os_helper.get_command_location("ls") or "ls"
        # Trailing slash forces ls to follow symlinks into the directory.
        quoted = shlex.quote(directory.rstrip("/") + "/")
        # Try the richest flags first; fall back to plain ls -la which every
        # BusyBox and GNU coreutils supports.
        for flags in ("-lath", "-la"):
            command = f"{ls} {flags} {quoted}"
            try:
                output = self.__executor.remote_execute(command=command, debug=False)
            except Exception as exc:
                logger.debug(f"Remote ls of {directory} failed: {exc}")
                return
            logger.debug(f"ls {flags} {directory}: {output!r}")
            entries = RemoteFileMap.parse_ls_entries(output or "")
            if entries or flags == "-la":
                break
            logger.debug(f"ls {flags} yielded no entries, retrying with -la")
        logger.debug(f"Parsed {len(entries)} entries for {directory}")
        self.__filemap.update(directory, entries, replace=True)
        self.__filemap.mark_directory(directory)

    def __browse_filemap(self, root: str) -> None:
        """Open the navigator TUI to browse the cached filesystem map."""
        loader = _FileMapLoader(self.__filemap, self.__list_remote)
        root_path = posixpath.normpath(root.rstrip("/") or "/")

        try:
            root_entries = loader.list(root_path + "/")
        except LoaderError:
            logger.error(f"'{root}' could not be listed on the target.")
            return

        logger.info(
            f"Filesystem map: {self.__filemap.entry_count} entries "
            f"across {self.__filemap.directory_count} directories"
        )

        if not sys.stdin.isatty():
            print(self.__filemap.render_tree(root_path))
            return

        logger.info("Opening filesystem browser (q or Esc to quit).")
        hostname = self.__target.hostname or "target"
        logger.disable("toboggan")
        try:
            _browse_tree(root_path + "/", loader, root_entries, title=f"{hostname}:")
        finally:
            logger.enable("toboggan")

    def __feed_filemap(self, user_input: str, output: str) -> None:
        """Opportunistically parse ls output and feed it into the filemap."""
        stripped = user_input.strip()
        try:
            parts = shlex.split(stripped)
        except ValueError:
            return
        if not parts or parts[0] != "ls":
            return

        # Determine which directory was listed
        path_args = [p for p in parts[1:] if not p.startswith("-")]
        if len(path_args) > 1:
            return
        target = path_args[0] if path_args else None

        cwd = self.__target.pwd or "/"
        if target is None:
            listed_dir = cwd
        elif not target.startswith("/"):
            listed_dir = posixpath.normpath(posixpath.join(cwd, target))
        else:
            listed_dir = target

        entries = RemoteFileMap.parse_ls_entries(output)
        self.__filemap.update(listed_dir, entries)
        self.__filemap.mark_directory(listed_dir)

    def __rprompt(self) -> str | ANSI:
        """Dynamic right-prompt showing remaining command budget."""
        if not self.__executor.command_max_size_configured:
            return ""
        overhead = (
            len(self.__executor.os_helper.format_cd_prefix(self.__target.pwd))
            if self.__user_has_cd and self.__target.pwd
            else 0
        )
        budget = self.__executor.command_max_size - overhead
        try:
            typed = len(self.__prompt_session.app.current_buffer.text)
        except Exception:
            typed = 0
        remaining = budget - typed

        if remaining < 50:
            return ANSI(f"\033[91m[{remaining}]\033[0m")
        if remaining < 200:
            return ANSI(f"\033[93m[{remaining}]\033[0m")
        return ANSI(f"\033[2m[{remaining}]\033[0m")

    def __prompt(self) -> str:
        """Generate a dynamic shell prompt based on available target information.

        Creates a context-aware prompt showing user, hostname, and current directory
        when available. Returns empty string when in FIFO mode.

        Returns:
            str: The formatted prompt string (e.g., '(user@host)-[/path]$ ').
        """
        if self.__target.os == "linux" and self.__executor.os_helper.is_fifo_active():
            return ""

        user = self.__target.user
        host = self.__target.hostname
        pwd = self.__target.pwd

        # Build prompt with available information
        if user and host and pwd:
            return f"({user}@{host})-[{pwd}]$ "

        if user and host:
            return f"{user}@{host}:~$ "

        if host and pwd:
            return f"{host}:{pwd}$ "

        if user and pwd:
            return f"{user}:{pwd}$ "

        if pwd:
            return f"{pwd}$ "

        if user:
            return f"{user}@localhost:~$ "

        if host:
            return f"{host}:~$ "

        return "$ "
