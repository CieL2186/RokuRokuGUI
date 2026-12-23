"""Identify resources used by a locally selected analysis engine."""

from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
from threading import Event

from source.engine.usi_parser import USIIdentity


_VERIFIED_MATERIAL = "94cce6c68c64a63265d6dbdec74a797d0d392364a4af3a0c731e3b4fc557b98e"
_DEFAULT_OPTION = re.compile(r"name (\S+) type (\S+) default (.*)")


@dataclass(frozen=True, slots=True)
class EvaluationFiles:
    kind: str
    name: str | None = None
    sha256: str | None = None


@dataclass(frozen=True, slots=True)
class AnalysisFiles:
    executable: str = field(compare=False)
    executable_sha256: str | None
    arguments_sha256: str
    options_sha256: str | None
    evaluation: EvaluationFiles | None

    @property
    def verifiable(self) -> bool:
        return self.executable_sha256 is not None and self.options_sha256 is not None and self.evaluation is not None


def analysis_digest(items: object) -> str:
    return sha256(json.dumps(items, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode("ascii")).hexdigest()


def file_sha256(path: Path, cancelled: Event | None) -> str | None:
    def stamp(stat):
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    try:
        if not S_ISREG(path.stat().st_mode):
            return None
        with path.open("rb") as source:
            before = stamp(os.fstat(source.fileno()))
            digest = sha256()
            while not (cancelled is not None and cancelled.is_set()):
                chunk = source.read(1024 * 1024)
                if not chunk:
                    after = stamp(os.fstat(source.fileno()))
                    return digest.hexdigest() if before == after == stamp(path.stat()) else None
                digest.update(chunk)
    except (OSError, ValueError):
        pass
    return None


def identify_analysis_files(
    engine: Path, binary_hash: str | None, arguments: tuple[str, ...], identity: USIIdentity,
    options: tuple[str, ...] | None, cancelled: Event | None,
) -> AnalysisFiles:
    evaluation = None
    options_hash = None
    if options is not None:
        defaults = {}
        for option in options:
            match = _DEFAULT_OPTION.fullmatch(option)
            if match is not None:
                name, kind, value = match.groups()
                defaults[name.casefold()] = kind, value
        evaluation = _evaluation_files(engine.parent, identity, binary_hash, defaults, cancelled)
        # This engine family can override options from a local file. Record the effective
        # declarations and the override bytes, including whether the override exists.
        assets = [engine.parent / "engine_options.txt"]
        book_kind, book = defaults.get("bookfile", (None, ""))
        directory_kind, directory = defaults.get("bookdir", (None, ""))
        if defaults.get("usi_ownbook") == ("check", "true") and directory_kind == "string":
            book = book.partition(" var ")[0] if book_kind == "combo" else book
            if book and book != "no_book":
                assets.append(engine.parent / directory / book)
        monitored = [_optional_file_state(asset, cancelled) for asset in assets]
        if None not in monitored:
            options_hash = analysis_digest([sorted(options), monitored])
    return AnalysisFiles(engine.name, binary_hash, analysis_digest(arguments), options_hash, evaluation)


def _optional_file_state(path: Path, cancelled: Event | None) -> str | None:
    try:
        path.stat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return None
    return file_sha256(path, cancelled)


def _evaluation_files(directory, identity, binary_hash, defaults, cancelled) -> EvaluationFiles | None:
    if binary_hash == _VERIFIED_MATERIAL:
        return EvaluationFiles("embedded")
    kind, value = defaults.get("evalfile", (None, ""))
    if kind == "string" and value:
        file = directory / value
    elif identity.name and (identity.name.startswith("YaneuraOu") and "NNUE" in identity.name
                            or identity.name == "RokuRokuShogi WDL Experimental M5500k (Stage 3)"):
        kind, value = defaults.get("evaldir", (None, ""))
        if kind != "string" or not value:
            return None
        file = directory / value / "nn.bin"
    else:
        return None
    if (digest := file_sha256(file, cancelled)) is not None:
        return EvaluationFiles("file", file.name, digest)
    return None
