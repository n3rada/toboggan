# toboggan/core/executor.py

from __future__ import annotations

# Built-in imports
import base64
import random
import time
from typing import TYPE_CHECKING

# External library imports
from loguru import logger

# Local application/library specific imports
from . import action, target
from .helpers.linux import LinuxHelper
from .helpers.windows import WindowsHelper
from .utils.common import SingletonMeta

if TYPE_CHECKING:
    from .helpers.base import OSHelperBase


class Executor(metaclass=SingletonMeta):
    """Manage remote command execution with optional obfuscation and base64 wrapping."""

    def __init__(
        self,
        execute_method: callable | None = None,
        shell: str | None = None,
        working_directory: str | None = None,
        target_os: str | None = None,
        base64_wrapping: bool = False,
        obfuscation: bool = False,
        custom_paths: list | None = None,
    ):
        if execute_method is None:
            raise ValueError("Executor should have an execute callable method.")

        self.__execute = execute_method
        self.__base64_wrapping = base64_wrapping
        self.__obfuscation = False

        self._initial_execution_successful = False  # Will become True only if remote is reachable

        self._avg_response_time = None  # Exponential moving average
        self._response_alpha = 0.4  # Weight of most recent observation (adjustable)
        self._default_timeout: float | None = None  # User-configurable floor for command timeout

        self._command_max_size = 2048  # Default chunk size for remote commands (input)
        self._command_max_size_configured = False
        self._output_max_size = 2048  # Default chunk size for remote output (download)
        self._output_max_size_configured = False

        if target_os is None:
            self.__os = self.__guess_os()
        else:
            self.__os = target_os
            logger.info(f"OS set to {target_os}")

        self._shell = shell
        self._shell_validated = False  # Shell validation flag

        if self.__os not in ["linux", "windows"]:
            raise ValueError("Operating System should be either linux or windows.")

        # Attach the appropriate OS Helper
        if self.__os == "linux":
            self._os_helper = LinuxHelper(self, custom_paths=custom_paths)
        else:
            self._os_helper = WindowsHelper(self)

        self.__action_manager = action.ActionsManager(target_os=self.__os)

        self._provided_working_directory = working_directory
        self._working_directory = None

        if obfuscation:
            # Temporarily disable obfuscation during action initialization
            self.__obfuscation = False

            # For Windows with obfuscation, force PowerShell mode
            if self.__os == "windows" and hasattr(self._os_helper, "force_powershell"):
                self._os_helper.force_powershell()

            self.__obfuscation_action = self.__action_manager.get_action("obfuscate")(executor=self)

            self.__unobfuscation_action = self.__action_manager.get_action("deobfuscate")(executor=self)

            self.__obfuscation = True
            logger.success("Obfuscation enabled")
        else:
            self.__obfuscation = False

        self.__target = target.Target(
            os=self.__os,
            user=self._os_helper.get_current_user(),
            hostname=self._os_helper.get_hostname(),
            pwd=self._os_helper.get_current_path(),
        )

    # Dunders

    # Properties
    @property
    def target(self) -> target.Target:
        """Return the remote target information."""
        return self.__target

    @property
    def action_manager(self) -> action.ActionsManager:
        """Return the actions manager instance."""
        return self.__action_manager

    @property
    def has_working_directory(self) -> bool:
        """Return whether a working directory has been initialized."""
        return hasattr(self, "_working_directory") and self._working_directory is not None

    @property
    def working_directory(self) -> str:
        """Lazily initialize and return the working directory.

        Creates the remote directory only when accessed the first time.
        """
        if not self.has_working_directory:
            self._working_directory = (
                self._provided_working_directory
                if (hasattr(self, "_provided_working_directory") and self._provided_working_directory is not None)
                else self._os_helper.format_working_directory()
            )

            self.remote_execute(command=f'mkdir "{self._working_directory}"')
            logger.info(f"Remote working directory initialized: {self._working_directory}")

        return self._working_directory

    @property
    def os_helper(self) -> OSHelperBase:
        """Return the OS-specific helper instance."""
        return self._os_helper

    @property
    def shell(self) -> str:
        """Returns the current shell to be used for remote command execution.

        This property determines and validates the appropriate shell for the remote target,
        depending on the operating system. For Linux targets, it tries a list of common shells
        in order, falling back if validation fails. For Windows, it defaults to PowerShell.

        The shell is validated by attempting to locate it on the
        remote system.

        Raises:
            RuntimeError: If no valid shell can be found or validated on a Linux target.

        Returns:
            str: The name of the validated shell to use for remote execution.
        """
        linux_shells = ["$0", "zsh", "bash", "sh"]

        if not self._shell:
            if isinstance(self._os_helper, LinuxHelper):
                # Try first one
                self.shell = linux_shells.pop(0)

            elif isinstance(self._os_helper, WindowsHelper):
                self.shell = "powershell"
                self._shell_validated = True  # Assume PowerShell is valid

        while not self._shell_validated:
            logger.trace(f"Validating shell: {self._shell}")
            if not self.__validate_shell():
                if isinstance(self._os_helper, LinuxHelper):
                    if linux_shells:
                        next_shell = linux_shells.pop(0)
                        logger.info(f"Falling back to {next_shell}")
                        self.shell = next_shell
                        continue

                    logger.error("No valid shell found on Linux target.")
                    raise RuntimeError("No valid shell found on Linux target.")

        return self._shell

    @shell.setter
    def shell(self, shell: str) -> None:
        """Sets the shell to be used for remote command execution.

        This setter updates the shell used by the Executor for running remote commands.
        It also resets the shell validation flag, so the next access to the shell property
        will trigger validation of the new shell.

        Args:
            shell (str): The name or path of the shell to use for remote execution (e.g., 'bash', 'zsh', 'powershell').
        """
        self._shell = shell
        self._shell_validated = False  # Reset validation flag

    @property
    def is_ready(self) -> bool:
        """Return whether the initial remote execution succeeded."""
        return self._initial_execution_successful

    @property
    def avg_response_time(self) -> float | None:
        """Rolling average of response time for remote commands."""
        return self._avg_response_time

    @property
    def default_timeout(self) -> float | None:
        """User-configurable timeout floor for regular commands."""
        return self._default_timeout

    @default_timeout.setter
    def default_timeout(self, value: float | None) -> None:
        if value is not None and value <= 0:
            raise ValueError("Timeout must be a positive number.")
        self._default_timeout = value

    @property
    def command_max_size(self) -> int:
        """Maximum size of a chunk for remote command execution."""
        return self._command_max_size

    @property
    def command_max_size_configured(self) -> bool:
        """Return whether command_max_size has been probed or manually set."""
        return self._command_max_size_configured

    @command_max_size.setter
    def command_max_size(self, size: int) -> None:
        """Set the maximum size of a chunk for remote command execution."""
        if size <= 0:
            raise ValueError("Chunk size must be a positive integer.")

        # Only align to 1024 for larger sizes
        if size >= 1024 and size % 1024 != 0:
            logger.warning(f"Chunk size {size} is not a multiple of 1024. Rounding down to nearest 1024.")
            size = (size // 1024) * 1024
        elif size >= 1024:
            # Already aligned
            pass
        else:
            # Small size - no alignment needed
            logger.debug(f"Using small chunk size: {size} bytes (no alignment)")

        if size <= 0:
            logger.error("Chunk size must be positive after alignment.")
            return

        try:
            self.remote_execute(
                f"echo {'A' * (size - len('echo') - 1)}",
                # -1 for space
                timeout=5,
                retry=False,
                raise_on_failure=True,
                debug=False,
            )
        except Exception:
            logger.error(f"Chunk size of {size} bytes does not work on the remote system.")
            return

        self._command_max_size = size
        self._command_max_size_configured = True
        logger.info(f"Command max size set to: {self._command_max_size} bytes")

    def ensure_command_max_size(self) -> int:
        """Probe once when an upload needs a size that has not been configured."""
        if not self._command_max_size_configured:
            logger.info("Probing input command size before file transfer.")
            size = self.calculate_max_command_size()
            if size <= 0:
                raise ValueError("Could not determine command size; set !size or a transfer override.")
            self._command_max_size = size
            self._command_max_size_configured = True
        return self._command_max_size

    @property
    def output_max_size(self) -> int:
        """Maximum output size the execution channel can return."""
        return self._output_max_size

    @output_max_size.setter
    def output_max_size(self, size: int) -> None:
        if size <= 0:
            raise ValueError("Output size must be a positive integer.")
        self._output_max_size = size
        self._output_max_size_configured = True
        logger.info(f"Output max size set to: {self._output_max_size} bytes")

    def ensure_output_max_size(self) -> int:
        """Probe once when a download needs an output size that has not been configured."""
        if not self._output_max_size_configured:
            logger.info("Probing output size before file transfer.")
            size = self.calculate_max_output_size()
            if size <= 0:
                raise ValueError("Could not determine output size; set !size or a transfer override.")
            self._output_max_size = size
            self._output_max_size_configured = True
        return self._output_max_size

    # Properties
    @property
    def obfuscation(self) -> bool:
        """Return whether command obfuscation is enabled."""
        return self.__obfuscation

    @property
    def base64_wrapping(self) -> bool:
        """Return whether base64 wrapping is enabled."""
        return self.__base64_wrapping

    # Public methods

    def toggle_obfuscation(self) -> bool:
        """Toggle command obfuscation and return the new state."""
        if self.__obfuscation:
            self.__obfuscation = False
            logger.success("Obfuscation disabled")
            return False

        self.__obfuscation = False

        if self.__os == "windows" and hasattr(self._os_helper, "force_powershell"):
            self._os_helper.force_powershell()

        self.__obfuscation_action = self.__action_manager.get_action("obfuscate")(executor=self)
        self.__unobfuscation_action = self.__action_manager.get_action("deobfuscate")(executor=self)

        self.__obfuscation = True
        logger.success("Obfuscation enabled")
        if self.__base64_wrapping:
            logger.warning(
                "Both obfuscation and base64 wrapping are active: commands will be "
                "obfuscated first, then the resulting pipeline will be base64-encoded "
                "before reaching execute()"
            )
        return True

    def toggle_base64(self) -> bool:
        """Toggle base64 wrapping and return the new state."""
        if self.__base64_wrapping:
            self.__base64_wrapping = False
            logger.success("Base64 wrapping disabled")
            return False

        self.__base64_wrapping = True
        logger.success("Base64 wrapping enabled")
        if self.__obfuscation:
            logger.warning(
                "Both obfuscation and base64 wrapping are active: commands will be "
                "obfuscated first, then the resulting pipeline will be base64-encoded "
                "before reaching execute()"
            )
        return True

    def one_shot_execute(self, command: str | None = None, debug: bool = False) -> None:
        """Execute a command without returning output and with a fast timeout.

        Args:
            command (str): Command to be executed.
            debug (bool): Enable or disable debug logging for this execution.
        """
        try:
            self.remote_execute(command=command, timeout=3, retry=False, debug=debug)
        except Exception:
            return

    def remote_execute(
        self,
        command: str,
        timeout: float | None = None,
        retry: bool = True,
        raise_on_failure: bool = False,
        debug: bool = True,
        bypass_obfuscation: bool = False,
    ) -> str:
        """Executes the specified command within the module.

        Args:
            command (str): Command to be executed remotely.
            timeout (float, optional): Timeout for command execution.
            retry (bool, optional): Whether to retry on failure.
            raise_on_failure (bool, optional): Raise the exception instead of returning empty on failure.
            debug (bool, optional): Enable or disable debug logging for this execution.
            bypass_obfuscation (bool, optional): Bypass obfuscation check.

        Returns:
            str: The output of the executed command, if successful.
        """
        if not command:
            logger.trace("Attempted to execute an empty command. Skipping.")
            return ""

        if debug:
            logger.debug(f"Executing: {command}")

        # Apply user-configured default when no explicit timeout is given.
        if timeout is None and self._default_timeout is not None:
            timeout = self._default_timeout

        # Adjust timeout based on avg response time, even if passed explicitly
        if self._avg_response_time is not None and timeout is not None:
            timeout = max(timeout, self._avg_response_time * 1.5)
            if debug:
                logger.debug(f"Timeout adjusted to {timeout:.2f}s based on avg RTT")

        result = ""

        # Apply obfuscation if enabled
        if not bypass_obfuscation and self.__obfuscation:
            command = self.__obfuscation_action.run(command)

        # Apply Base64 encoding if enabled
        if self.__base64_wrapping:
            command = base64.b64encode(command.encode()).decode()
            logger.trace(f"Base64-encoded command: {command}")

        cmd_len = len(command)
        if debug and self._command_max_size_configured and cmd_len > self._command_max_size:
            logger.error(
                f"Command is {cmd_len} chars but limit is {self._command_max_size} — skipping execution."
            )
            if raise_on_failure:
                raise ValueError(f"Command is {cmd_len} chars, limit is {self._command_max_size}")
            return ""

        for attempt in range(3):
            try:
                start_time = time.time()
                result = self.__execute(command=command, timeout=timeout)
                end_time = time.time()

                # Update response time average
                elapsed = end_time - start_time
                if self._avg_response_time is None:
                    self._avg_response_time = elapsed
                else:
                    self._avg_response_time = (
                        self._response_alpha * elapsed + (1 - self._response_alpha) * self._avg_response_time
                    )

                if self._initial_execution_successful is False:
                    self._initial_execution_successful = True
                    logger.success(f"Remote target is reachable in {elapsed:.2f}s.")

                break  # Exit retry loop on success

            except KeyboardInterrupt:
                logger.warning("Interrupted.")
                return ""

            except Exception as exc:
                if self._initial_execution_successful is False:
                    logger.error(f"Failed initial execution check: {exc}")
                    raise RuntimeError("Unable to communicate with remote target. Aborting.")

                if debug:
                    logger.warning(f"Execution failed (Attempt {attempt + 1}/3): {exc}")

                if not retry:
                    if debug:
                        logger.error("Retrying is disabled. Returning empty result.")
                    if raise_on_failure:
                        raise exc

                    return ""

                # Apply exponential backoff with jitter
                sleep_time = (2**attempt) + (random.randint(0, 1000) / 1000)
                if debug:
                    logger.warning(f"Retrying after {sleep_time:.2f} seconds..")
                try:
                    time.sleep(sleep_time)
                except KeyboardInterrupt:
                    logger.warning("Interrupted.")
                    return ""

        if not result:
            return ""

        logger.trace(f"Received raw output: {result!r}")

        # Attempt to de-obfuscate the result if obfuscation was used
        if not bypass_obfuscation and self.__obfuscation:
            try:
                result = self.__unobfuscation_action.run(result)
                logger.trace(f"De-obfuscated output: {result!r}")
            except ValueError:
                if debug:
                    logger.error(
                        f"Failed to de-obfuscate command output.\n"
                        f"\t• Original Command: {command!r}\n"
                        f"\t• Received Output: {result!r}"
                    )
                raise

        return str(result)

    def delete_working_directory(self) -> None:
        """Delete the remote working directory if it has been created.

        Uses rm -rf to force removal of all contents.
        """
        if not self.has_working_directory:
            logger.debug("No working directory to delete.")
            return

        try:
            logger.debug(f"Deleting remote working directory: {self._working_directory}")
            # Use -rf to force deletion, bypass obfuscation for cleanup reliability
            self.remote_execute(
                f'rm -rf "{self._working_directory}"',
                debug=False,
                bypass_obfuscation=True,
            )

        except Exception as exc:
            logger.warning(f"Failed to delete remote working directory: {exc}")
        finally:
            self._working_directory = None

    def calculate_max_command_size(self, min_size=10, max_size=4194304) -> int:
        """Determine the maximum command chunk size accepted by the remote shell.

        First tries the maximum size directly, then falls back to binary search if needed.
        Sizes >= 1024 are aligned to 1024, smaller sizes use natural alignment.
        Validates output integrity by checking the last characters aren't truncated.
        Uses marker truncation and output length to deduce the actual working size.

        Returns:
            int: Maximum command size in bytes that the remote shell accepts.
        """

        def align_size(size: int) -> int:
            """Align size appropriately - 1024 for large sizes, no alignment for small."""
            if size >= 1024:
                return (size // 1024) * 1024
            return size

        # Align initial bounds
        max_size = align_size(max_size)

        def test_command_size(size: int) -> tuple[bool, int]:
            """Test if a command of given size works without truncation.

            Uses start and end markers around junk padding. Both markers
            present means the full command round-tripped. A partial end
            marker lets us deduce the exact truncation point. Output that
            contains neither marker is treated as an error response from
            the execution backend and ignored for sizing purposes.
            """
            start_marker = "TBGSTART"
            end_marker = "TBGEND"
            overhead = len("echo ") + len(start_marker) + len(end_marker)
            junk_size = size - overhead

            if junk_size < 0:
                return False, 0

            junk = "A" * junk_size
            cmd = f"echo {start_marker}{junk}{end_marker}"

            try:
                result = self.remote_execute(
                    cmd,
                    timeout=5,
                    retry=False,
                    raise_on_failure=True,
                    debug=False,
                )

                output = result.strip()

                # Neither marker present — the output is not from our echo
                # (error page, WAF block, module-level failure, etc.).
                if start_marker not in output:
                    logger.debug(f"No start marker at {size} bytes — output is not from our probe.")
                    return False, 0

                if output.endswith(end_marker):
                    return True, size

                # Partial end marker — deduce exact truncation point.
                for i in range(len(end_marker) - 1, 0, -1):
                    if output.endswith(end_marker[:i]):
                        actual_size = size - (len(end_marker) - i)
                        logger.debug(f"Partial end marker ({i}/{len(end_marker)} chars) — deduced {actual_size} bytes.")
                        return False, actual_size

                # Start marker present but no end marker at all — truncated
                # somewhere in the junk. Use output length as estimate.
                output_len = len(output)
                estimated_size = output_len + len("echo ")
                logger.debug(f"Start marker present, no end marker — estimated upper bound: {estimated_size} bytes.")
                return False, estimated_size

            except Exception as e:
                logger.debug(f"Exception at {size} bytes: {e}")
                return False, 0

        # Try maximum size first
        logger.info(f"Trying maximum size: {max_size} bytes")

        success, actual_size = test_command_size(max_size)
        if success:
            logger.success(f"Maximum size {max_size} bytes works!")
            return max_size

        # Adjust binary search range based on initial test
        low = min_size
        high = max_size
        best = 0

        if actual_size > 0:
            # Got output or partial marker - use to optimize search range
            estimated_upper = actual_size * 4  # Give 4x headroom
            estimated_upper_aligned = align_size(estimated_upper)

            if estimated_upper_aligned < max_size:
                # Narrow the search space - likely limit is around estimated size
                high = min(estimated_upper_aligned, max_size)
                logger.info(
                    f"Output suggests limit around {actual_size} bytes - narrowing search to {min_size}-{high} bytes"
                )
            else:
                logger.info("Maximum size failed, using full binary search range")
        else:
            logger.info("No output from maximum size test")

        # Binary search for the actual limit
        logger.info(f"Binary search range: {min_size} to {high} bytes")

        while low <= high:
            mid = (low + high) // 2
            if mid >= 1024:
                aligned = (mid // 1024) * 1024
                if aligned >= low and aligned > best:
                    mid = aligned

            if mid <= best:
                break

            logger.info(f"Trying size: {mid} bytes")

            success, actual_size = test_command_size(mid)
            if success:
                logger.info(f"Success at {mid} bytes (output verified)")
                best = mid
                low = mid + (1024 if mid >= 1024 else 1)
            elif actual_size > 0 and actual_size < mid:
                logger.info(f"Truncation at {mid} bytes.")
                if actual_size > best and actual_size >= min_size:
                    verify_success, _ = test_command_size(actual_size)
                    if verify_success:
                        best = actual_size
                        logger.success(f"Verified deduced size: {best} bytes")
                        return best
                    else:
                        logger.debug(f"Deduced size {actual_size} verification failed")
                high = min(mid, actual_size) - 1
            else:
                logger.info(f"Failed at {mid} bytes")
                high = mid - (1024 if mid > 1024 else 1)

            logger.debug(f"Search range: low={low}, high={high}, best={best}")

        if best > 0:
            logger.success(f"Final maximum command size: {best} bytes")
        else:
            logger.error("Could not determine a working command size")

        return best

    def calculate_max_output_size(self, min_size=64, max_size=1048576) -> int:
        """Determine the maximum output the execution channel can return.

        Sends a short command that produces N bytes of output and checks
        whether the response is truncated, using the same dual-marker
        approach as the input probe.
        """

        def align_size(size: int) -> int:
            if size >= 1024:
                return (size // 1024) * 1024
            return size

        max_size = align_size(max_size)
        start_marker = "TBGSTART"
        end_marker = "TBGEND"

        def test_output_size(size: int) -> tuple[bool, int]:
            # printf repeats 'A' to fill the gap between markers.
            fill = size - len(start_marker) - len(end_marker)
            if fill < 0:
                return False, 0
            # Use printf to avoid shell argument limits — the command itself is small.
            cmd = f"printf '{start_marker}%0.s' && printf 'A%.0s' $(seq 1 {fill}) && printf '{end_marker}'"
            try:
                result = self.remote_execute(cmd, timeout=30, retry=False, raise_on_failure=True, debug=False)
            except Exception as e:
                logger.debug(f"Output probe exception at {size}: {e}")
                return False, 0

            output = result.strip()
            if start_marker not in output:
                logger.debug(f"No start marker in output at {size} — not our probe output.")
                return False, 0
            if output.endswith(end_marker):
                return True, size
            # Truncated — estimate from output length.
            return False, len(output)

        logger.info(f"Trying maximum output size: {max_size} bytes")
        success, actual = test_output_size(max_size)
        if success:
            logger.success(f"Maximum output size {max_size} bytes works!")
            return max_size

        low = min_size
        high = max_size
        best = 0

        if actual > 0:
            estimated_upper = align_size(actual * 2)
            if estimated_upper < max_size:
                high = estimated_upper
                logger.info(f"Output truncated around {actual} bytes — narrowing search to {low}-{high}")

        logger.info(f"Binary search range: {low} to {high} bytes")
        while low <= high:
            mid = (low + high) // 2
            if mid >= 1024:
                aligned = (mid // 1024) * 1024
                if aligned >= low and aligned > best:
                    mid = aligned

            if mid <= best:
                break
            logger.info(f"Trying output size: {mid} bytes")
            success, actual = test_output_size(mid)
            if success:
                best = mid
                low = mid + (1024 if mid >= 1024 else 1)
            elif actual > 0 and actual < mid:
                high = min(mid, actual) - 1
            else:
                high = mid - (1024 if mid > 1024 else 1)

        if best > 0:
            logger.success(f"Final maximum output size: {best} bytes")
        else:
            logger.error("Could not determine a working output size")
        return best

    # Private methods

    def __guess_os(self) -> str:
        logger.debug("Guessing remote OS")

        ls_output = self.remote_execute(command="ls /", retry=False).strip().lower()

        if ls_output:
            if "bin" in ls_output or "etc" in ls_output:
                logger.info("Detected Linux OS via ls /.")
                return "linux"
            if "windows" in ls_output or "program files" in ls_output:
                logger.info("Detected Windows OS via ls /.")
                return "windows"

        ver_output = self.remote_execute(command="ver", retry=False).strip().lower()

        if ver_output and "microsoft" in ver_output:
            logger.info("Detected Windows OS via ver.")
            return "windows"

        logger.info("Assuming Linux OS.")
        return "linux"

    def __validate_shell(self) -> bool:
        """Validates the current shell for remote command execution.

        Attempts multiple validation methods for maximum compatibility:
        1. command -v (POSIX)
        2. which (common but not POSIX)
        3. type (built-in, very portable)

        Returns:
            bool: True if the shell is valid and available on the remote system, False otherwise.
        """
        if isinstance(self._os_helper, WindowsHelper):
            return True  # Assume PowerShell is valid for Windows

        # Try multiple validation methods in order of preference
        validation_commands = [
            f"command -v {self._shell}",  # POSIX standard
            f"which {self._shell} 2>/dev/null",  # Common utility
            f"type {self._shell} 2>/dev/null",  # Shell built-in
        ]

        for validation_command in validation_commands:
            try:
                output = (
                    self.remote_execute(
                        validation_command,
                        timeout=10,
                        retry=False,
                        debug=False,
                        bypass_obfuscation=True,
                    )
                    .strip()
                    .lower()
                )

                if output and "not found" not in output and "no such file" not in output:
                    logger.debug(f"Shell validation succeeded with: {validation_command}")
                    logger.info(f"Remote shell: '{self._shell}' — verified and ready.")
                    self._shell_validated = True
                    return True

            except Exception:
                continue  # Try next validation method

        logger.error(f"Remote shell '{self._shell}' could not be validated.")
        self._shell_validated = False
        return False
