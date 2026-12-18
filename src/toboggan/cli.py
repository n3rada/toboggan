# toboggan/cli.py

# Built-in imports
import argparse
import os
import sys
import time
from importlib.resources import files

import httpx

# External library imports
from loguru import logger
from modwrap import ModuleWrapper

# Local library imports
from . import __version__, banner
from .core import executor, runner, terminal
from .core.utils import common, logbook

# Directory where built-in handlers are stored
BUILTIN_DIR = files("toboggan.core.handlers")


def build_parser() -> argparse.ArgumentParser:
    """Build and return the argument parser for the toboggan CLI."""
    parser = argparse.ArgumentParser(
        prog="toboggan",
        add_help=True,
        description="Bring intelligence to any remote command execution (RCE) vector.",
        epilog="For more information, visit: https://github.com/n3rada/toboggan",
        allow_abbrev=True,
        exit_on_error=True,
    )

    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="Show version and exit.",
    )

    parser.add_argument(
        "--proxy",
        type=str,
        nargs="?",
        const="http://127.0.0.1:8080",
        help="Set HTTP(S) proxy, e.g. 'http://127.0.0.1:8080'. Default is Burp Suite proxy.",
    )

    parser.add_argument(
        "--history",
        action="store_true",
        required=False,
        default=False,
        help="Enable persistent command history (stored in temporary folder).",
    )

    execution_group = parser.add_argument_group(
        "Execution Configuration", "Options to configure how commands are executed."
    )

    execution_group.add_argument(
        "--shell",
        type=str,
        default=None,
        help=("Specify the shell binary to be used for named pipe execution (e.g., /bin/sh, /bin/bash)"),
    )

    execution_group.add_argument(
        "-b64",
        "--base64",
        action="store_true",
        required=False,
        help="Base64-encode every command before execution.",
    )

    execution_group.add_argument(
        "-O",
        "--obfuscate",
        action="store_true",
        required=False,
        help="Obfuscate commands using AES encryption or base64 encoding to evade detection.",
    )

    parser.add_argument(
        "module",
        type=str,
        nargs="?",
        default=None,
        help="Python module implementing the 'execute(command, timeout)' function.",
    )

    # Alternative execution sources (mutually exclusive with positional module)
    source_group = execution_group.add_mutually_exclusive_group(required=False)

    source_group.add_argument(
        "--cmd-wrapper",
        type=str,
        help="Shell command template with placeholder ||cmd|| (e.g., 'sh -c \"||cmd||\"').",
    )
    source_group.add_argument(
        "-r",
        "--request",
        type=str,
        help="Burp request template file with placeholder ||cmd||.",
    )

    # Named Pipe Settings
    named_pipe_group = parser.add_argument_group("Named Pipe Settings", "Options to manage named pipe.")

    named_pipe_group.add_argument(
        "--fifo",
        action="store_true",
        required=False,
        help="Start a semi-interactive session using a FIFO (named pipe).",
    )

    named_pipe_group.add_argument(
        "-ri",
        "--read-interval",
        type=float,
        default=0.3,
        help="Interval (in seconds) for reading output from the named pipe.",
    )

    named_pipe_group.add_argument(
        "-i",
        "--stdin",
        type=str,
        default=None,
        help="Input path (file or directory) for FIFO where commands go. If directory, filename will be auto-generated.",
    )

    named_pipe_group.add_argument(
        "-o",
        "--stdout",
        type=str,
        default=None,
        help="Output path (file or directory) for FIFO where command output appears. If directory, filename will be auto-generated.",
    )

    system_group = parser.add_argument_group("System Configuration", "Specify the target operating system.")

    system_group.add_argument(
        "--os",
        type=str,
        choices=["linux", "windows"],
        required=False,
        help="Specify the target operating system (unix or windows).",
    )
    system_group.add_argument(
        "-wd",
        "--working-directory",
        type=str,
        default=None,
        required=False,
        help="Specify the target working directory (must be an absolute path to a directory).",
    )
    system_group.add_argument(
        "--paths",
        type=str,
        nargs="+",
        default=None,
        required=False,
        help="Custom paths to search for commands (e.g., /opt/bin /usr/local/bin). These are checked before standard detection methods.",
    )
    system_group.add_argument(
        "--path",
        type=str,
        default=None,
        required=False,
        help="Custom PATH string with colon-separated directories (e.g., /opt/bin:/usr/local/bin:/custom/path). These are checked before standard detection methods.",
    )

    advanced_group = parser.add_argument_group("Advanced Options", "Additional advanced or debugging options.")

    advanced_group.add_argument(
        "--prefix",
        type=str,
        default="!",
        help="Command prefix to use actions in the terminal session.",
    )

    advanced_group.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging (shortcut for --log-level DEBUG).",
    )

    advanced_group.add_argument(
        "--trace",
        action="store_true",
        help="Enable TRACE logging (shortcut for --log-level TRACE).",
    )

    advanced_group.add_argument(
        "--log-level",
        type=str,
        choices=["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default=None,
        help="Set the logging level explicitly.",
    )

    # Non-interactive mode
    runner_group = parser.add_argument_group(
        "Non-interactive Mode", "Run commands or actions without an interactive terminal."
    )

    runner_group.add_argument(
        "-x",
        "--exec",
        type=str,
        action="append",
        dest="exec_commands",
        metavar="CMD",
        help="Execute CMD and exit. Repeatable. Prefix with ! for actions (e.g. -x '!ps').",
    )

    runner_group.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output results as NDJSON (one JSON object per command). Implies --quiet.",
    )

    runner_group.add_argument(
        "--quiet",
        action="store_true",
        default=False,
        help="Suppress banner and informational log output (sets log level to WARNING).",
    )

    return parser


def split_module_args(parser: argparse.ArgumentParser, raw_argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    """Parse toboggan's own arguments and separate the module passthrough.

    Tokens after ``--`` are forwarded verbatim to the execution module's
    optional ``setup(argv)`` hook and are never parsed by toboggan. argparse
    consumes its own ``--`` and still binds the module positional that precedes
    it, so ``parse_known_args`` returns exactly those trailing tokens as
    leftovers. Without a ``--`` present, any leftover is a genuine unknown
    option and is rejected, preserving strict argument checking.

    Args:
        parser: The toboggan argument parser from :func:`build_parser`.
        raw_argv: Arguments excluding the program name (``sys.argv[1:]``).

    Returns:
        The parsed namespace and the list of tokens to forward to the module
        (empty when no ``--`` is present).
    """
    args, extras = parser.parse_known_args(raw_argv)
    if "--" in raw_argv:
        # parse_known_args may leave the "--" sentinel in extras when
        # other optional arguments (e.g. -x) are consumed before it.
        if extras and extras[0] == "--":
            extras = extras[1:]
        return args, extras
    if extras:
        parser.error(f"unrecognized arguments: {' '.join(extras)}")
    return args, []


def main() -> int:
    """Parse arguments, initialize the executor, and run the terminal session."""
    parser = build_parser()
    args, module_argv = split_module_args(parser, sys.argv[1:])

    # Show help if no cli args provided
    if len(sys.argv) <= 1:
        print(banner.display_banner())
        parser.print_help()
        return 1

    headless = bool(args.exec_commands)
    quiet = args.quiet or args.json or headless

    if not quiet:
        print(banner.display_banner())

    # Determine log level: --log-level takes precedence, then --debug, then --trace, then default INFO
    if args.log_level:
        log_level = args.log_level
    elif args.trace:
        log_level = "TRACE"
    elif args.debug:
        log_level = "DEBUG"
    elif quiet:
        log_level = "WARNING"
    else:
        log_level = "INFO"

    logbook.setup_logging(level=log_level)

    if args.proxy:
        if not args.proxy.startswith(("http://", "https://")):
            logger.error("Invalid proxy format.")
            return 1

        for k in [
            "http_proxy",
            "https_proxy",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "all_proxy",
        ]:
            os.environ[k] = args.proxy

        logger.info(f"Proxy set to {args.proxy}")

    if not quiet:
        try:
            with httpx.Client(verify=False, http1=True, http2=False) as client:
                start_time = time.perf_counter()
                response = client.get("https://api.ipify.org?format=json", timeout=15)
                rtt = time.perf_counter() - start_time

                if response.status_code == 200:
                    public_ip = response.json().get("ip")
                    if public_ip:
                        logger.info(f"Public IP: {public_ip} (RTT: {rtt:.2f}s)")

        except httpx.TimeoutException:
            logger.warning("Public IP check timed out.")
        except Exception as e:
            logger.warning(f"Could not retrieve public IP: {e}")

    execution_module = None

    # Check for mutually exclusive options
    source_count = sum([bool(args.module), bool(args.cmd_wrapper), bool(args.request)])

    if source_count == 0:
        logger.error("No execution source provided. Specify a module, --cmd-wrapper, or --request.")
        return 1

    if source_count > 1:
        logger.error(
            "Multiple execution sources provided. Use only one: module (positional), --cmd-wrapper, or --request."
        )
        return 1

    if args.cmd_wrapper:
        logger.info(f"Using OS command wrapper: '{args.cmd_wrapper}'.")
        wrapper = ModuleWrapper(BUILTIN_DIR / "os_command.py")
        execution_module = wrapper.module
        execution_module.BASE_CMD = args.cmd_wrapper
        logger.info("Use OS system command as base.")
    elif args.request:
        try:
            wrapper = ModuleWrapper(BUILTIN_DIR / "burpsuite.py")
            execution_module = wrapper.module

            # BurpRequest.__init__ handles all validation
            logger.info(f"Loading Burp Suite request from: {args.request}")
            execution_module.BURP_REQUEST_OBJECT = execution_module.BurpRequest(args.request)
            logger.success("Burp Suite request loaded and validated successfully")
        except (FileNotFoundError, ValueError) as e:
            logger.error(str(e))
            logger.info("Tip: Save a request from Burp Suite (right-click → Save item) with ||cmd|| placeholder")
            return 1
        except Exception as e:
            logger.error(f"Failed to load Burp Suite request: {e}")
            logger.debug("Full error:", exc_info=True)
            return 1
    elif args.module:
        logger.info(f"Use provided module: '{args.module}'")

        try:
            wrapper = ModuleWrapper(args.module, load=False)
        except Exception as e:
            logger.error(f"Failed to read module '{args.module}': {e}")
            logger.debug("Full error:", exc_info=True)
            return 1

        # Check dependencies statically, before executing any of the module's code.
        deps = wrapper.get_dependencies()
        if deps["missing"]:
            # Warning only: find_spec cannot resolve imports that rely on
            # runtime sys.path manipulation (e.g. local sibling modules).
            # A truly missing import will fail at wrapper.load() below.
            logger.warning(f"Possibly missing imports: {', '.join(deps['missing'])}")
        if deps["unsatisfied"]:
            logger.error(f"Module declares unsatisfied requirements: {', '.join(deps['unsatisfied'])}")
            logger.warning(f"Install them, e.g. 'uv pip install {' '.join(deps['unsatisfied'])}'")
            return 1

        # Only now execute the module, then validate its execute() signature.
        try:
            execution_module = wrapper.load()
        except Exception as e:
            logger.error(f"Failed to load module '{args.module}': {e}")
            logger.debug("Full error:", exc_info=True)
            return 1

        if not wrapper.has_args("execute", ["command", "timeout"]):
            logger.error("Provided module does not implement required 'execute(command, timeout)' function.")
            return 1

    # Forward any post-"--" tokens to the user module's optional setup(argv) hook.
    # This is additive: a module that needs no arguments omits setup() and is
    # unaffected. Only the argument count is logged, never the values, which may
    # carry credentials.
    if module_argv:
        if not args.module:
            logger.error("Arguments after '--' are only valid with a user module source.")
            return 1
        if not callable(getattr(execution_module, "setup", None)):
            logger.error("Arguments were passed after '--' but the module has no 'setup(argv)' hook.")
            return 1
        logger.info("Forwarding arguments to module setup().")
        try:
            execution_module.setup(module_argv)
        except SystemExit as exc:
            # The module's own argparse may exit on bad flags or --help.
            return exc.code if isinstance(exc.code, int) else 1
        except Exception as exc:
            logger.error(f"Module setup() failed: {exc}")
            logger.debug("Full error:", exc_info=True)
            return 1

    if args.base64:
        logger.info("Base64 wrapping enabled: every command will be base64-encoded before reaching execute().")
        if args.obfuscate:
            logger.warning(
                "Both --obfuscate and -b64 are active: commands will be obfuscated "
                "first, then the resulting pipeline will be base64-encoded before "
                "reaching execute()"
            )

    # Validate working directory if provided
    if args.working_directory:
        if not common.is_valid_directory_path(args.working_directory):
            logger.error(f"Invalid working directory path: {args.working_directory}")
            return 1

    # Merge --path and --paths arguments
    custom_paths = []
    if args.path:
        # Split colon-separated PATH string
        custom_paths.extend([p.strip() for p in args.path.split(":") if p.strip()])
        logger.info(f"Parsed --path: {', '.join(custom_paths)}")

    if args.paths:
        # Add space-separated paths
        custom_paths.extend(args.paths)
        logger.info(f"Added --paths: {', '.join(args.paths)}")

    # Remove duplicates while preserving order
    if custom_paths:
        seen = set()
        unique_paths = []
        for path in custom_paths:
            if path not in seen:
                seen.add(path)
                unique_paths.append(path)
        custom_paths = unique_paths

    try:
        command_executor = executor.Executor(
            execute_method=execution_module.execute,
            working_directory=args.working_directory,
            shell=args.shell,
            target_os=args.os,
            base64_wrapping=args.base64,
            obfuscation=args.obfuscate,
            custom_paths=custom_paths if custom_paths else None,
        )
    except RuntimeError as e:
        logger.error(f"Failed to initialize executor: {e}")
        return 1
    except Exception:
        logger.exception("Unexpected error during executor initialization")
        return 1

    if not quiet:
        logger.info(f"It takes about {command_executor.avg_response_time:.2f}s for a command to slide down the toboggan")

    # -- Non-interactive mode ------------------------------------------------
    if headless:
        cmd_runner = runner.CommandRunner(executor=command_executor, prefix=args.prefix)
        all_ok = True

        for cmd in args.exec_commands:
            try:
                result = cmd_runner.run_line(cmd)
            except KeyboardInterrupt:
                logger.warning("Interrupted.")
                break

            if not result.ok:
                all_ok = False

            if args.json:
                sys.stdout.write(result.to_json() + "\n")
            elif result.output:
                sys.stdout.write(result.output)
                if not result.output.endswith("\n"):
                    sys.stdout.write("\n")

            if not result.ok and not args.json:
                logger.error(result.error or f"{result.input} failed")

        if command_executor.has_working_directory:
            command_executor.delete_working_directory()

        return 0 if all_ok else 1

    # Validate and set stdin/stdout paths if provided
    if args.stdin:
        if common.is_valid_file_path(args.stdin):
            # It's a file path
            logger.info(f"Using FIFO stdin file path: {args.stdin}")
            command_executor.os_helper.stdin_path = args.stdin
        elif common.is_valid_directory_path(args.stdin):
            # It's a directory, generate filename
            base_dir = args.stdin.rstrip("/")
            file_name = common.generate_uuid()
            stdin_path = f"{base_dir}/{file_name}"
            command_executor.os_helper.stdin_path = stdin_path
            logger.info(f"Generated FIFO stdin path: {stdin_path}")
        else:
            logger.error(f"Invalid stdin path: {args.stdin}")
            return 1

    if args.stdout:
        if common.is_valid_file_path(args.stdout):
            # It's a file path
            logger.info(f"Using FIFO stdout file path: {args.stdout}")
            command_executor.os_helper.stdout_path = args.stdout
        elif common.is_valid_directory_path(args.stdout):
            # It's a directory, generate filename
            base_dir = args.stdout.rstrip("/")
            file_name = common.generate_uuid()
            stdout_path = f"{base_dir}/{file_name}"
            command_executor.os_helper.stdout_path = stdout_path
            logger.info(f"Generated FIFO stdout path: {stdout_path}")
        else:
            logger.error(f"Invalid stdout path: {args.stdout}")
            return 1

    try:
        remote_terminal = terminal.Terminal(
            executor=command_executor,
            prefix=args.prefix,
            history=args.history,
            log_level=log_level,
        )

        logger.debug("Terminal initialized successfully")

        if args.fifo:
            logger.info("Making your dumb shell semi-interactive using 'fifo' action.")

            fifo_action = command_executor.action_manager.get_action("fifo")

            if fifo_action is None:
                logger.error("FIFO action is not available for the target OS.")
                return 1

            command_executor.os_helper.start_named_pipe(
                action_class=fifo_action,
                read_interval=args.read_interval,
            )

        logger.debug("Starting terminal session")
        exit_code = remote_terminal.start()

        # Cleanup: Delete remote working directory if it was created
        if command_executor.has_working_directory:
            logger.info("Cleaning up remote working directory...")
            command_executor.delete_working_directory()

        return exit_code
    except Exception:
        logger.exception("Unhandled exception occurred")
        # Attempt cleanup even on error
        try:
            if "command_executor" in locals() and command_executor.has_working_directory:
                command_executor.delete_working_directory()
        except Exception:
            pass
        return 1
