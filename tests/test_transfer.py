import hashlib
import re

import pytest

from toboggan.core.actions.upload.linux import build_printf_script
from toboggan.core.utils.transfer import verify_md5


def test_verify_md5_accepts_matching_data():
    data = b"transferred data"

    assert verify_md5(data, hashlib.md5(data).hexdigest().upper()) is True


def test_verify_md5_accepts_unavailable_checksum():
    assert verify_md5(b"transferred data", "") is False


def test_verify_md5_accepts_invalid_checksum():
    assert verify_md5(b"transferred data", "not-a-checksum") is False


def test_verify_md5_rejects_mismatched_data():
    expected = hashlib.md5(b"expected data").hexdigest()

    with pytest.raises(ValueError, match="transferred data may be corrupted"):
        verify_md5(b"different data", expected)


# Linux upload fallback: a staged printf script replaces base64 -d


def decode_printf_script(script: str, printf: str) -> bytes:
    """Rebuild the bytes a target printf would write for the staged script."""
    statements = [statement for statement in script.split(";") if statement]
    data = bytearray()
    for statement in statements:
        assert statement.startswith(f'{printf} "') and statement.endswith('"')
        escapes = re.fullmatch(r'[^"]* "((?:\\[0-7]{3})*)"', statement).group(1)
        data.extend(int(octal, 8) for octal in escapes.split("\\") if octal)
    return bytes(data)


def test_printf_script_round_trips_every_byte_value():
    data = bytes(range(256)) * 5

    script = build_printf_script(data, "/usr/bin/printf")

    assert decode_printf_script(script, "/usr/bin/printf") == data


def test_printf_script_stays_safe_inside_a_single_quoted_chunk():
    script = build_printf_script(bytes(range(256)), "/usr/bin/printf")

    # Chunks travel as printf %s '<chunk>', so quotes and newlines must not appear.
    assert "'" not in script
    assert "\n" not in script
    assert set(script) <= set("/usr/bin/printf") | set('\\01234567 ;"')


def test_printf_script_splits_statements_to_bound_each_argument():
    script = build_printf_script(b"\x00" * 1025, "printf")

    assert script.count(";") == 3
    assert decode_printf_script(script, "printf") == b"\x00" * 1025


def test_printf_script_of_an_empty_file_is_empty():
    assert build_printf_script(b"", "/usr/bin/printf") == ""
