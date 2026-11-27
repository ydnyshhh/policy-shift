"""Archive only explicit reviewer paths and verify an actual unpacked copy."""

from collections.abc import Mapping
from io import BytesIO
from pathlib import Path
from stat import S_IFMT, S_IFREG
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

from policyshift.dataset import PackError, _relative_path

REVIEW_TASK_FIELDS = frozenset(
    {
        "schema_version",
        "task_id",
        "pair_id",
        "selection",
        "variant",
        "split",
        "generator_version",
        "review_status",
        "qa_state",
        "instruction",
        "records",
        "updates",
        "expected_rows",
        "expected_decision",
    }
)


def make_archive(content: Mapping[str, bytes]) -> bytes:
    stream = BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
        for name, data in sorted(content.items()):
            _relative_path(name)
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = (S_IFREG | 0o644) << 16
            entry.compress_type = ZIP_DEFLATED
            archive.writestr(entry, data)
    return stream.getvalue()


def verify_archive(raw: bytes, content: Mapping[str, bytes], scratch: Path) -> None:
    try:
        with TemporaryDirectory(dir=scratch) as directory, ZipFile(BytesIO(raw)) as archive:
            root = Path(directory)
            entries = archive.infolist()
            if len(entries) != len(content) or {entry.filename for entry in entries} != set(
                content
            ):
                raise PackError("The review archive does not match the explicit allowlist.")
            for entry in entries:
                relative = _relative_path(entry.filename)
                if S_IFMT(entry.external_attr >> 16) != S_IFREG:
                    raise PackError("The review archive must contain only regular files.")
                expected = content[entry.filename]
                if entry.file_size != len(expected):
                    raise PackError("The archive entry size disagrees with the allowlist.")
                target = root.joinpath(*relative.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(entry))
                if target.read_bytes() != expected:
                    raise PackError("The unpacked review archive failed byte verification.")
    except (BadZipFile, RuntimeError) as exc:
        raise PackError("The reviewer archive could not be decoded.") from exc
