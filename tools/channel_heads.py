"""Prepare and verify bundled update heads in a Windows upload set."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

_DOMAIN = b"Krypton update channel head v1\0"
_HEADER = b"KRHD\1\0\1\1\1\0\0\0"


def head_name(processor):
    return f"KryptonUpdate-head-win-{processor}.bin"


def prepare_heads(directory, processors, tool, sign, urgency=None):
    names = []
    with tempfile.TemporaryDirectory(prefix="update-head-", dir=directory.parent) as folder:
        priority = [urgency] if urgency else []
        for processor in processors:
            name = head_name(processor)
            input_file = Path(folder) / f"{processor}.input"
            subprocess.run([tool, "head", "input", directory, processor, input_file, *priority], check=True)
            sign(input_file)
            subprocess.run([tool, "head", "join", input_file, Path(f"{input_file}.sig"),
                            directory / name], check=True)
            names.append(name)
    return names


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("The signed head has a duplicate member")
    return result


def verify_head(directory, processor, verifier):
    path = directory / head_name(processor)
    with path.open("rb") as stream:
        envelope = stream.read(2049)
    if (not 81 <= len(envelope) <= 2048 or not envelope.startswith(_HEADER)
            or int.from_bytes(envelope[12:16], "big") != len(envelope) - 80):
        raise ValueError(f"Invalid signed channel head for {processor}")
    with tempfile.TemporaryDirectory(prefix="verify-head-", dir=directory.parent) as folder:
        path = Path(folder) / "head.input"
        path.write_bytes(_DOMAIN + envelope[:-64])
        Path(f"{path}.sig").write_bytes(envelope[-64:])
        verifier(path)
    if envelope[16:19] == b"\xef\xbb\xbf":
        raise ValueError("The signed head contains a UTF-8 BOM")
    body = json.loads(envelope[16:-64].decode("utf-8"), object_pairs_hook=_unique)
    release_bytes = (directory / f"KryptonUpdate-v2-win-{processor}.json").read_bytes()
    release = json.loads(release_bytes)
    expected = {"channel": f"stable/win-{processor}", "version": release["version"],
                "release_sha256": hashlib.sha256(release_bytes).hexdigest()}
    expected.update((key, str(release[key])) for key in ("sequence", "issued", "expires"))
    if (not isinstance(body, dict) or any(body.get(key) != value for key, value in expected.items())
            or ("urgency" in body and not isinstance(body["urgency"], str))):
        raise ValueError(f"The signed channel head does not match the {processor} release")
