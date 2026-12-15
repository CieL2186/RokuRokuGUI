from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QRect, QSettings


MODES = (
    ("上下分割", "vertical"), ("左右分割", "horizontal"), ("先手のみ", "black"),
    ("後手のみ", "white"), ("全体時系列", "chronological"), ("システムログのみ", "system"),
)
RETAINED_ROW_CHOICES = (1_000, 5_000, 10_000, 50_000)
DEFAULT_RETAINED_ROWS = 10_000
SPLIT_SCALE = 1_000


@dataclass(frozen=True, slots=True)
class DebugLogPreferences:
    mode: str = "vertical"
    geometry: QRect | None = None
    vertical_split: int = 500
    horizontal_split: int = 500
    sync: bool = True
    follow: bool = True
    recording: bool = True
    wrap: bool = False
    details: bool = False
    retained_rows: int = DEFAULT_RETAINED_ROWS
    last_directory: str = ""


def write_preference(settings: QSettings | None, key: str, value) -> None:
    if settings is not None:
        settings.setValue(f"debugLog/{key}", value)


def load_preferences(settings: QSettings | None) -> DebugLogPreferences:
    if settings is None:
        return DebugLogPreferences()

    def read(key: str):
        return settings.value(f"debugLog/{key}")

    def boolean(key: str, default: bool) -> bool:
        value = read(key)
        if type(value) is bool:
            return value
        if type(value) is str and value in ("true", "false"):
            return value == "true"
        return default

    def integer(key: str) -> int | None:
        value = read(key)
        if type(value) is int:
            return value
        if type(value) is str and 1 <= len(value) <= 5 and value.isascii() and value.isdecimal():
            return int(value)
        return None

    def split(key: str) -> int:
        value = integer(key)
        return value if value is not None and 0 < value < SPLIT_SCALE else 500

    mode = read("mode")
    rect = read("geometry")
    rect_valid = (isinstance(rect, QRect) and 1 <= rect.width() <= 32768 and 1 <= rect.height() <= 32768
                  and abs(rect.x()) < 1_000_000 and abs(rect.y()) < 1_000_000)
    rows = integer("retainedRows")
    directory = read("lastSaveDirectory")
    directory_valid = type(directory) is str and bool(directory) and "\0" not in directory and Path(directory).is_absolute()
    return DebugLogPreferences(
        mode=mode if type(mode) is str and any(mode == value for _, value in MODES) else "vertical",
        geometry=rect if rect_valid else None,
        vertical_split=split("verticalSplit"), horizontal_split=split("horizontalSplit"),
        sync=boolean("sync", True), follow=boolean("follow", True), recording=boolean("recording", True),
        wrap=boolean("wrap", False), details=boolean("details", False),
        retained_rows=rows if rows in RETAINED_ROW_CHOICES else DEFAULT_RETAINED_ROWS,
        last_directory=directory if directory_valid else "",
    )


def fit_geometry(rect: QRect, screens: list[QRect]) -> QRect:
    """Clamp saved logical coordinates to a current screen. The primary screen is first."""
    if not screens:
        return rect
    overlaps = [area.intersected(rect) for area in screens]
    largest = max(range(len(screens)), key=lambda index: overlaps[index].width() * overlaps[index].height())
    area = screens[largest]
    width, height = min(rect.width(), area.width()), min(rect.height(), area.height())
    if overlaps[largest].isEmpty():
        return QRect(area.x() + (area.width() - width) // 2,
                     area.y() + (area.height() - height) // 2, width, height)
    left = min(max(rect.x(), area.x()), area.x() + area.width() - width)
    top = min(max(rect.y(), area.y()), area.y() + area.height() - height)
    return QRect(left, top, width, height)
