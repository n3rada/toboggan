# Built-in imports
import base64
import posixpath
import shlex
from pathlib import Path

# External library imports
from loguru import logger
from tqdm import tqdm

# Local application/library specific imports
from toboggan.core.action import BaseAction
from toboggan.core.utils.common import generate_fixed_length_token
from toboggan.core.utils.transfer import send_chunks, validate_chunk_size, verify_md5

# Bytes rebuilt by a single printf statement of the staged fallback script. Keeping
# statements small bounds each printf argument instead of relying on the target's ARG_MAX.
_STATEMENT_BYTES = 512


def build_printf_script(data: bytes, printf: str) -> str:
    r"""Return a shell script that rebuilds data with POSIX printf octal escapes.

    printf expands `\ooo` escapes in its format operand, so a target without
    base64 can still restore exact bytes, NUL included. Statements are separated
    with `;` so the staged text never holds a newline, which keeps the chunked
    transfer byte-for-byte identical to the Base64 path. Formats are double-quoted
    because the staged text itself travels inside a single-quoted printf argument;
    `\ooo` survives double quotes untouched, where an unquoted one would not.
    """
    statements = []
    for index in range(0, len(data), _STATEMENT_BYTES):
        escaped = "".join(f"\\{byte:03o}" for byte in data[index : index + _STATEMENT_BYTES])
        statements.append(f'{printf} "{escaped}";')
    return "".join(statements)


class UploadAction(BaseAction):
    """Encode and upload a local file, verifying writes and the final checksum."""

    DESCRIPTION = "Encode and upload a local file to a remote system."

    def run(
        self,
        local_path: str,
        remote_path: str | None = None,
        command_size: int | str | None = None,
    ) -> bool:
        """Upload using the session size or a per-transfer command-size override."""
        local_file = Path(local_path)
        if not local_file.is_file():
            logger.error(f"Local file does not exist: {local_path}")
            return False
        try:
            limit = validate_chunk_size(
                self._executor.ensure_command_max_size() if command_size is None else command_size
            )
            raw_bytes = local_file.read_bytes()
        except Exception as exc:
            logger.error(f"Cannot prepare upload: {exc}")
            return False

        directory = self._executor.target.pwd
        if not remote_path:
            remote_path = posixpath.join(directory, local_file.name)
        else:
            if not posixpath.isabs(remote_path):
                remote_path = posixpath.join(directory, remote_path)
            if remote_path.endswith("/"):
                remote_path += local_file.name

        commands = {name: self._os_helper.get_command_location(name) for name in ("printf", "dd", "wc", "cat", "base64", "rm")}
        # base64 is optional: a printf script can decode the staged data instead.
        missing = [name for name, command in commands.items() if not command and name != "base64"]
        if missing:
            logger.error(f"Required upload commands unavailable: {', '.join(missing)}")
            return False

        if not commands["base64"]:
            openssl = self._os_helper.get_command_location("openssl")
            if openssl:
                commands["base64"] = f"{openssl} enc -base64"
                logger.info("base64 unavailable, using openssl for base64 decoding.")
            else:
                commands["sh"] = self._os_helper.get_command_location("sh")
                if not commands["sh"]:
                    logger.error("Required upload commands unavailable: base64, and no sh to run the printf fallback.")
                    return False
                if "'" in commands["printf"]:
                    logger.error(f"Cannot stage a printf fallback script with a quoted location: {commands['printf']}")
                    return False
                logger.warning("base64 is unavailable on the target: staging a printf octal-escape script instead.")

        remote_encoded_path = f"{self._executor.working_directory}/{generate_fixed_length_token(24)}"
        staged = shlex.quote(remote_encoded_path)
        destination = shlex.quote(remote_path)
        if commands["base64"]:
            encoded_file = base64.b64encode(raw_bytes).decode("ascii")
        else:
            encoded_file = build_printf_script(raw_bytes, commands["printf"])

        def make_command(offset: int, chunk: str) -> str:
            # Without conv=notrunc, dd discards any old tail beyond the seek offset.
            # https://www.gnu.org/software/coreutils/manual/html_node/dd-invocation.html
            return (
                f"{commands['printf']} '%s' '{chunk}' | {commands['dd']} of={staged} "
                f"bs=1 seek={offset} 2>/dev/null && {commands['wc']} -c < {staged}"
            )

        if commands["base64"]:
            decode_cmd = f"{commands['cat']} {staged} | {commands['base64']} -d > {destination}"
        else:
            decode_cmd = f"{commands['sh']} {staged} > {destination}"
        md5sum = self._os_helper.get_command_location("md5sum")
        checksum_cmd = f"{md5sum} {destination}" if md5sum else None
        cleanup_cmd = f"{commands['rm']} -f {staged}"
        if any(len(command.encode("utf-8")) > limit for command in (make_command(0, ""), decode_cmd, cleanup_cmd)):
            logger.error("Command size is too small for the upload command overhead.")
            return False

        def execute(command: str) -> str:
            return self._executor.remote_execute(command, timeout=30, retry=False, raise_on_failure=True, debug=False)

        logger.info(
            f"Uploading {local_path} to {remote_path} ({len(encoded_file)} encoded bytes, command limit {limit})."
        )
        try:
            with tqdm(
                total=len(encoded_file),
                unit="B",
                unit_scale=True,
                desc="Uploading",
                disable=logger._core.min_level <= logger.level("TRACE").no,
            ) as progress:
                send_chunks(execute, make_command, encoded_file, limit, progress.update)
            self._executor.remote_execute(decode_cmd, timeout=60, retry=False, raise_on_failure=True)
            try:
                checksum = execute(checksum_cmd).strip() if checksum_cmd else ""
            except Exception:
                checksum = ""
            remote_md5 = checksum.split()[0] if checksum else ""
            if verify_md5(raw_bytes, remote_md5):
                logger.success(f"File uploaded and checksum verified: {remote_path}")
            else:
                logger.success(f"File uploaded (no checksum): {remote_path}")
            return True
        except KeyboardInterrupt:
            logger.warning("Upload interrupted; cleaning up staged data.")
            return False
        except Exception as exc:
            logger.error(f"Upload failed: {exc}")
            return False
        finally:
            try:
                output = execute(cleanup_cmd).strip()
                if output:
                    logger.warning(f"Cleanup of {remote_encoded_path} returned: {output}")
            except Exception as exc:
                logger.warning(f"Could not remove staged upload {remote_encoded_path}: {exc}")
