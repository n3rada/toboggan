# toboggan/core/actions/download/linux.py

# Built-in imports
import base64
import shlex
import tarfile
import tempfile
from pathlib import Path

# External library imports
from loguru import logger
from tqdm import tqdm

# Local application/library specific imports
from toboggan.core.action import BaseAction
from toboggan.core.utils import common
from toboggan.core.utils.transfer import receive_chunks, validate_chunk_size


class DownloadAction(BaseAction):
    """Handles remote file retrieval."""

    DESCRIPTION = "Retrieve a file remotely, compress it, and save it locally."

    def run(
        self,
        remote_path: str,
        local_path: str | None = None,
        command_size: int | str | None = None,
    ) -> bool:
        """Attempts to compress, encode, and retrieve a remote file in chunks, saving it locally.

        Args:
            remote_path (str): Path to the remote file.
            local_path (str, optional): Path where the file should be saved. If a directory, saves inside.
                                        If None, saves in the current working directory.
            command_size (int, optional): Initial chunk size. Defaults to the executor's
                                         command_max_size; reduced if responses are short.

        Returns:
            bool: True if the file was successfully downloaded and extracted, False otherwise.
        """
        try:
            if command_size is not None:
                command_size = validate_chunk_size(command_size)
        except ValueError as exc:
            logger.error(str(exc))
            return False

        commands = {
            name: self._os_helper.get_command_location(name)
            for name in ("test", "printf", "tar", "base64", "wc", "dd", "rm")
        }
        # base64 is optional: a hex dump can carry the archive instead.
        missing = [name for name, command in commands.items() if not command and name != "base64"]
        if missing:
            logger.error(f"Required download commands unavailable: {', '.join(missing)}")
            return False

        if commands["base64"]:
            encoder = f"{commands['base64']} -w0"
            suffix = ".b64"
        else:
            encoder = self._hex_encoder()
            suffix = ".hex"
            if not encoder:
                logger.error("Required download commands unavailable: base64, and no od/tr or hexdump fallback.")
                return False
            logger.warning("base64 is unavailable on the target: transferring a hex dump instead.")

        try:
            can_read = self._executor.remote_execute(
                command=(
                    f"{commands['test']} -r {shlex.quote(remote_path)} && "
                    f"{commands['printf']} R || {commands['printf']} U"
                ),
                retry=False,
                raise_on_failure=True,
                debug=False,
            ).strip()
        except Exception as exc:
            logger.error(f"Cannot check remote file accessibility: {exc}")
            return False

        if can_read != "R":
            logger.error(f"No read permission for {remote_path}.")
            return False

        logger.info(f"File is accessible: {remote_path}")

        if command_size is None:
            try:
                command_size = self._executor.ensure_command_max_size()
            except Exception as exc:
                logger.error(f"Cannot determine download chunk size: {exc}")
                return False

        # Determine final local path
        local_destination = Path.cwd() if local_path is None else Path(local_path)

        if local_destination.is_dir():
            save_path = local_destination / Path(remote_path).name
        else:
            save_path = local_destination

        logger.info(f"File will be saved to: {save_path}")

        # Step 2: Compress and text-encode the remote file
        random_file_name = common.generate_fixed_length_token(6) + ".tar.gz"
        remote_archive = f"{self._executor.working_directory}/{random_file_name}"
        remote_encoded_path = f"{remote_archive}{suffix}"

        encoded_remote = shlex.quote(remote_encoded_path)

        def read_chunk(offset: int, size: int) -> str:
            return self._executor.remote_execute(
                command=(f"{commands['dd']} if={encoded_remote} bs=1 skip={offset} count={size} 2>/dev/null"),
                timeout=30,
                retry=False,
                raise_on_failure=True,
                debug=False,
            )

        try:
            self._executor.remote_execute(
                command=(f"{commands['tar']} czf - {shlex.quote(remote_path)} | {encoder} > {encoded_remote}"),
                timeout=60,
                retry=False,
                raise_on_failure=True,
            )
            wc_output = self._executor.remote_execute(
                command=f"{commands['wc']} -c < {encoded_remote}",
                retry=False,
                raise_on_failure=True,
            ).strip()
            if not wc_output or not wc_output.split()[0].isdigit():
                raise ValueError(f"Failed to retrieve file size for: {remote_path}")
            total_encoded_size = int(wc_output.split()[0])
            logger.info(
                f"Downloading {remote_path} ({total_encoded_size} encoded bytes, "
                f"initial chunk size {command_size}) to {save_path}.tar.gz"
            )

            with tempfile.TemporaryDirectory() as temp_dir:
                encoded_path = Path(temp_dir) / f"download{suffix}"
                archive_path = Path(temp_dir) / "download.tar.gz"
                with (
                    encoded_path.open("wb") as temp_file,
                    tqdm(
                        total=total_encoded_size,
                        unit="B",
                        unit_scale=True,
                        desc="Downloading",
                    ) as progress_bar,
                ):
                    receive_chunks(
                        read_chunk,
                        temp_file,
                        total_encoded_size,
                        command_size,
                        progress_bar.update,
                    )
                encoded_data = encoded_path.read_bytes()
                archive_path.write_bytes(
                    base64.b64decode(encoded_data, validate=True)
                    if commands["base64"]
                    else bytes.fromhex(encoded_data.decode("ascii"))
                )
                with tarfile.open(archive_path, "r:gz") as tar:
                    tar.extractall(path=local_destination)
            logger.success(f"File download and extraction completed: {local_destination}")
            return True
        except Exception as exc:
            logger.error(f"File download failed: {exc}")
            return False
        finally:
            try:
                self._executor.remote_execute(
                    command=f"{commands['rm']} -f {encoded_remote}", retry=False, raise_on_failure=True, debug=False
                )
            except Exception as exc:
                logger.warning(f"Could not remove remote download data {remote_encoded_path}: {exc}")

    def _hex_encoder(self) -> str:
        """Return a target pipeline writing an unpadded hex dump, or an empty string.

        Chunks are sliced by byte offset and validated against a text alphabet, so
        the staged dump must hold hex digits only: od pads and wraps its output,
        hence the tr filter, while hexdump can already format bytes without any
        separator. Both are POSIX utilities and BusyBox applets.
        """
        od = self._os_helper.get_command_location("od")
        tr = self._os_helper.get_command_location("tr")
        if od and tr:
            # -v keeps repeated lines, which od would otherwise collapse into "*".
            return f"{od} -A n -v -t x1 | {tr} -cd '0-9a-f'"

        hexdump = self._os_helper.get_command_location("hexdump")
        if hexdump:
            return f"{hexdump} -v -e '/1 \"%02x\"'"

        return ""
