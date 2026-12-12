"""Diagnostics shared by the KI2 reader and its parsers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Ki2ErrorKind(StrEnum):
    IO = "io"
    EXTENSION = "extension"
    EMPTY = "empty"
    FILE_SIZE = "file_size"
    MOVE_LIMIT = "move_limit"
    DECODE = "decode"
    ENCODE = "encode"
    SYNTAX = "syntax"
    MISSING_FIELD = "missing_field"
    DUPLICATE_FIELD = "duplicate_field"
    POSITION = "position"
    TURN = "turn"
    NO_LEGAL_MOVE = "no_legal_move"
    AMBIGUOUS_MOVE = "ambiguous_move"
    MOVE_AFTER_MATE = "move_after_mate"
    RESULT = "result"
    METADATA = "metadata"
    METADATA_SIZE = "metadata_size"
    METADATA_DEPTH = "metadata_depth"
    UNSUPPORTED_METADATA_VERSION = "unsupported_metadata_version"
    UNSUPPORTED_METADATA_FIELD = "unsupported_metadata_field"
    UNSUPPORTED_DIRECTIVE = "unsupported_directive"


@dataclass(frozen=True, slots=True)
class Ki2Location:
    """One-based coordinates in the original file."""

    line: int | None = None
    column: int | None = None
    ply: int | None = None
    token: str | None = None


class Ki2ReadError(ValueError):
    def __init__(
        self, kind: Ki2ErrorKind, detail: str, *, source_name: str | None = None,
        location: Ki2Location = Ki2Location(), byte_offset: int | None = None,
    ) -> None:
        self.kind = kind
        self.detail = detail
        self.source_name = source_name
        self.location = location
        self.byte_offset = byte_offset  # Zero-based byte offset, when available.
        context = []
        if source_name is not None:
            context.append(source_name)
        if location.line is not None:
            context.append(f"{location.line}行")
        if location.column is not None:
            context.append(f"{location.column}列")
        if location.ply is not None:
            context.append(f"{location.ply}手目")
        super().__init__(f"{' '.join(context)}: {detail}" if context else detail)


class Ki2ReadCancelled(Exception):
    """Cancellation requested by the caller."""

    def __init__(self, source_name: str | None, location: Ki2Location = Ki2Location()) -> None:
        self.source_name = source_name
        self.location = location
        super().__init__("棋譜の読み込みを取り消しました。")


def check_cancel(
    cancelled: Callable[[], bool] | None, source_name: str | None,
    location: Ki2Location = Ki2Location(),
) -> None:
    if cancelled is not None and cancelled():
        raise Ki2ReadCancelled(source_name, location)


@dataclass(frozen=True, slots=True)
class Ki2Warning:
    kind: Ki2ErrorKind
    detail: str
    location: Ki2Location


class Ki2AnnotationKind(StrEnum):
    COMMENT = "comment"
    HEADER = "header"
    METADATA = "metadata"


class Ki2AnnotationSection(StrEnum):
    HEADER = "header"
    MOVES = "moves"
    RESULT = "result"


@dataclass(frozen=True, slots=True)
class Ki2AnnotationAnchor:
    section: Ki2AnnotationSection
    after_header: str | None = None
    after_ply: int | None = None


@dataclass(frozen=True, slots=True)
class Ki2Annotation:
    text: str
    location: Ki2Location
    kind: Ki2AnnotationKind
    anchor: Ki2AnnotationAnchor | None = None


class Ki2SaveErrorKind(StrEnum):
    PLACEMENT_INCOMPLETE = "placement_incomplete"
    CAPTURE_BUSY = "capture_busy"
    RECORD = "record"
    ILLEGAL_MOVE = "illegal_move"
    NOTATION = "notation"
    FINAL_POSITION = "final_position"
    RESULT = "result"
    METADATA = "metadata"
    RESAVE_RESTRICTED = "resave_restricted"
    OMISSIONS_UNAPPROVED = "omissions_unapproved"
    SAME_SOURCE = "same_source"
    LIMIT = "limit"
    HEADER = "header"
    ENCODE = "encode"
    DESTINATION = "destination"
    FILE_EXISTS = "file_exists"
    DESTINATION_CHANGED = "destination_changed"
    SOURCE_CHANGED = "source_changed"
    TEMP_CREATE = "temp_create"
    WRITE = "write"
    PUBLISH = "publish"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class Ki2SaveDiagnostic:
    kind: Ki2SaveErrorKind
    stage: str
    detail: str
    field: str | None = None
    location: Ki2Location = Ki2Location()
    destination: Path | None = None
    basic_available: bool = False


class Ki2SaveError(ValueError):
    def __init__(
        self, kind: Ki2SaveErrorKind, stage: str, detail: str, *,
        field: str | None = None, location: Ki2Location = Ki2Location(),
        destination: Path | None = None, basic_available: bool = False,
    ) -> None:
        self.diagnostic = Ki2SaveDiagnostic(kind, stage, detail, field, location, destination, basic_available)
        super().__init__(detail)

    @property
    def kind(self) -> Ki2SaveErrorKind:
        return self.diagnostic.kind
