# toboggan/core/actions/download/linux.py

# Built-in imports
import base64
import gzip
import json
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
from toboggan.core.utils.transfer import receive_chunks, validate_chunk_size, verify_md5


def _extract_tar(data: bytes, dest: Path) -> None:
    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    try:
        with tarfile.open(tmp_path, "r:gz") as tar:
            members = [m for m in tar.getmembers() if m.isfile()]
            if len(members) == 1:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(members[0]) as src:
                    dest.write_bytes(src.read())
            else:
                tar.extractall(path=dest.parent)
    finally:
        tmp_path.unlink(missing_ok=True)


def _extract_gzip(data: bytes, dest: Path) -> None:
    dest.write_bytes(gzip.decompress(data))


_COMPRESSION_METHODS = [
    ("tar", "{cmd} -chzf - {file} | ", _extract_tar),
    ("gzip", "{cmd} -c {file} | ", _extract_gzip),
]


class DownloadAction(BaseAction):
    """Handles remote file retrieval."""

    DESCRIPTION = "Retrieve a file remotely, optionally compress it, and save it locally."

    def run(
        self,
        remote_path: str,
        local_path: str | None = None,
        command_size: int | str | None = None,
    ) -> bool:
        """Encode and retrieve a remote file in chunks, saving it locally.

        Automatically resumes from an existing .part file if the remote
        staged data still matches.
        """
        try:
            if command_size is not None:
                command_size = validate_chunk_size(command_size)
        except ValueError as exc:
            logger.error(str(exc))
            return False

        required = ("test", "printf", "cat", "wc", "dd", "rm")
        compression_names = tuple(name for name, _, _ in _COMPRESSION_METHODS)
        commands = {
            name: self._os_helper.get_command_location(name)
            for name in (*required, "base64", *compression_names, "md5sum")
        }
        missing = [name for name in required if not commands[name]]
        if missing:
            logger.error(f"Required download commands unavailable: {', '.join(missing)}")
            return False

        if not commands["base64"]:
            openssl = self._os_helper.get_command_location("openssl")
            if openssl:
                commands["base64"] = f"{openssl} enc -base64"
                logger.info("base64 unavailable, using openssl for base64 encoding.")
            else:
                logger.error("Required download commands unavailable: base64 (and no openssl fallback)")
                return False

        compress_pipe = ""
        local_decode = None
        for name, pipe_tpl, decode_fn in _COMPRESSION_METHODS:
            if commands[name]:
                compress_pipe = pipe_tpl.format(cmd=commands[name], file=shlex.quote(remote_path))
                local_decode = decode_fn
                logger.info(f"Using {name} for compression.")
                break
        if local_decode is None:
            logger.warning("No compression tool available; downloading raw.")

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
                command_size = self._executor.ensure_output_max_size()
            except Exception as exc:
                logger.error(f"Cannot determine download chunk size: {exc}")
                return False

        local_destination = Path.cwd() if local_path is None else Path(local_path)
        if local_destination.is_dir():
            save_path = local_destination / Path(remote_path).name
        else:
            save_path = local_destination

        part_path = save_path.parent / f"{save_path.name}.part"
        meta_path = save_path.parent / f"{save_path.name}.part.meta"

        # Check for resumable state.
        resume_offset, remote_base64_path = self._check_resume(
            meta_path, part_path, commands, remote_path,
        )

        if remote_base64_path is None:
            # Fresh download — stage the file remotely.
            random_file_name = common.generate_fixed_length_token(6) + ".b64"
            remote_base64_path = f"{self._executor.working_directory}/{random_file_name}"

        encoded_remote = shlex.quote(remote_base64_path)

        def read_chunk(offset: int, size: int) -> str:
            return self._executor.remote_execute(
                command=f"{commands['dd']} if={encoded_remote} bs=1 skip={offset} count={size} 2>/dev/null",
                timeout=30,
                retry=False,
                raise_on_failure=True,
                debug=False,
            )

        interrupted = False
        try:
            if resume_offset == 0:
                # Encode remote file.
                if compress_pipe:
                    encode_cmd = f"{compress_pipe}{commands['base64']} | tr -d '\\n' > {encoded_remote}"
                else:
                    encode_cmd = f"{commands['cat']} {shlex.quote(remote_path)} | {commands['base64']} | tr -d '\\n' > {encoded_remote}"
                self._executor.remote_execute(command=encode_cmd, timeout=60, retry=False, raise_on_failure=True)

            wc_output = self._executor.remote_execute(
                command=f"{commands['wc']} -c < {encoded_remote}",
                retry=False,
                raise_on_failure=True,
            ).strip()
            if not wc_output or not wc_output.split()[0].isdigit():
                raise ValueError(f"Failed to retrieve file size for: {remote_path}")
            total_encoded_size = int(wc_output.split()[0])

            # Write metadata so a future run can resume.
            meta_path.write_text(json.dumps({
                "remote_staged": remote_base64_path,
                "remote_path": remote_path,
                "total_size": total_encoded_size,
            }), encoding="utf-8")

            if resume_offset > 0:
                if resume_offset > total_encoded_size:
                    logger.warning("Part file is larger than remote data; starting fresh.")
                    resume_offset = 0
                    part_path.unlink(missing_ok=True)
                elif resume_offset == total_encoded_size:
                    logger.info("Part file is complete; decoding.")
                else:
                    logger.info(
                        f"Resuming download at {resume_offset}/{total_encoded_size} bytes "
                        f"({resume_offset * 100 // total_encoded_size}%)."
                    )

            logger.info(
                f"Downloading {remote_path} ({total_encoded_size} encoded bytes, "
                f"chunk size {command_size}) to {save_path}"
            )

            mode = "ab" if resume_offset > 0 else "wb"
            with (
                part_path.open(mode) as part_file,
                tqdm(
                    total=total_encoded_size,
                    initial=resume_offset,
                    unit="B",
                    unit_scale=True,
                    desc="Downloading",
                ) as progress_bar,
            ):
                receive_chunks(
                    read_chunk,
                    part_file,
                    total_encoded_size,
                    command_size,
                    progress_bar.update,
                    start_offset=resume_offset,
                )

            # Transfer complete - decode.
            raw_bytes = base64.b64decode(part_path.read_bytes(), validate=True)
            if local_decode is not None:
                local_decode(raw_bytes, save_path)
            else:
                save_path.parent.mkdir(parents=True, exist_ok=True)
                save_path.write_bytes(raw_bytes)

            # Checksum verification on the original remote file.
            md5sum = commands.get("md5sum")
            if md5sum:
                try:
                    checksum_output = self._executor.remote_execute(
                        f"{md5sum} {shlex.quote(remote_path)}",
                        retry=False, raise_on_failure=True, debug=False,
                    ).strip()
                    remote_md5 = checksum_output.split()[0] if checksum_output else ""
                except Exception:
                    remote_md5 = ""
                local_data = save_path.read_bytes() if save_path.is_file() else raw_bytes
                if verify_md5(local_data, remote_md5):
                    logger.success(f"File download completed and checksum verified: {save_path}")
                else:
                    logger.success(f"File download completed (no checksum): {save_path}")
            else:
                logger.success(f"File download completed: {save_path}")

            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            return True

        except KeyboardInterrupt:
            interrupted = True
            logger.warning("Download interrupted; cleaning up.")
            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            return False
        except Exception as exc:
            logger.error(f"File download failed: {exc}")
            if part_path.exists() and part_path.stat().st_size > 0:
                logger.info(f"Partial data saved to {part_path} — re-run the same command to resume.")
            return False
        finally:
            if interrupted:
                # Ctrl+C: clean up remote staged file.
                try:
                    self._executor.remote_execute(
                        command=f"{commands['rm']} -f {encoded_remote}",
                        retry=False, raise_on_failure=True, debug=False,
                    )
                except Exception as exc:
                    logger.warning(f"Could not remove remote staged data {remote_base64_path}: {exc}")
            # On non-interrupt failure, leave remote staged file for resume.

    def _check_resume(
        self,
        meta_path: Path,
        part_path: Path,
        commands: dict[str, str],
        remote_path: str,
    ) -> tuple[int, str | None]:
        """Check if a previous partial download can be resumed.

        Returns (offset_to_resume_from, remote_staged_path) or (0, None) for fresh.
        """
        if not part_path.exists() or not meta_path.exists():
            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            return 0, None

        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            staged = meta["remote_staged"]
            expected_total = meta["total_size"]
            saved_remote = meta["remote_path"]
        except (json.JSONDecodeError, KeyError, OSError):
            logger.warning("Corrupt resume metadata; starting fresh.")
            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            return 0, None

        if saved_remote != remote_path:
            logger.warning("Part file is for a different remote path; starting fresh.")
            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            return 0, None

        # Verify remote staged file still exists and matches.
        try:
            wc = self._executor.remote_execute(
                command=f"{commands['wc']} -c < {shlex.quote(staged)} 2>/dev/null",
                retry=False, raise_on_failure=True, debug=False,
            ).strip()
            remote_size = int(wc.split()[0]) if wc and wc.split()[0].isdigit() else 0
        except Exception:
            remote_size = 0

        if remote_size != expected_total:
            logger.warning("Remote staged file missing or changed; starting fresh.")
            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            return 0, None

        offset = part_path.stat().st_size
        return offset, staged
