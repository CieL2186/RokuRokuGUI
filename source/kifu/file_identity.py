"""File versions used to identify KI2 inputs and approved overwrite targets."""

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
from stat import S_ISREG


@dataclass(frozen=True, slots=True)
class FileVersion:
    file_id: tuple[int, int]
    size: int
    modified_ns: int
    changed_ns: int | None

    @classmethod
    def from_stat(cls, stat: os.stat_result) -> "FileVersion":
        # On Windows, fstat and path stat can report different ctime for the same file.
        changed_ns = None if os.name == "nt" else stat.st_ctime_ns
        return cls((stat.st_dev, stat.st_ino), stat.st_size, stat.st_mtime_ns, changed_ns)


@dataclass(frozen=True, slots=True)
class OverwriteTarget:
    resolved: Path
    version: FileVersion


def inspect_target(path: Path) -> OverwriteTarget | None:
    """Inspect the name to be replaced. Missing files must use no-overwrite publication."""
    try:
        current = path.lstat()
    except FileNotFoundError:
        return None
    if not S_ISREG(current.st_mode) or not current.st_ino:
        raise OSError("通常ファイルとして保存先を確認できません。")
    resolved = path.resolve(strict=True)
    version = FileVersion.from_stat(current)
    if FileVersion.from_stat(resolved.stat()) != version:
        raise OSError("確認中に保存先が変更されました。")
    return OverwriteTarget(resolved, version)


def matches_digest(path: Path, version: FileVersion, digest: bytes) -> bool:
    """Compare the published bytes to a verified bounded input without retaining them."""
    with path.open("rb") as stream:
        if FileVersion.from_stat(os.fstat(stream.fileno())) != version:
            return False
        data = stream.read(version.size + 1)
        return (len(data) == version.size and FileVersion.from_stat(os.fstat(stream.fileno())) == version
                and sha256(data).digest() == digest)
