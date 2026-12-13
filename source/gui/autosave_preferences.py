from pathlib import Path

from PySide6.QtCore import QSettings

from source.kifu.autosave import BASIC_APPROVAL_VERSION, AutosaveSettings
from source.kifu.ki2_writer import Ki2OutputFormat


_PREFIX = "kifu/autosave/"


def load_autosave_preferences(settings: QSettings) -> AutosaveSettings:
    try:
        mode = Ki2OutputFormat(settings.value(_PREFIX + "format", "enriched", type=str))
    except ValueError:
        return AutosaveSettings()
    directory = settings.value(_PREFIX + "directory", "", type=str)
    approved = settings.value(_PREFIX + "basicApprovalVersion", "0", type=str)
    return AutosaveSettings(
        enabled=settings.value(_PREFIX + "enabled", False, type=bool),
        directory=Path(directory) if directory else None,
        format=mode,
        interrupted=settings.value(_PREFIX + "interrupted", False, type=bool),
        basic_approval_version=BASIC_APPROVAL_VERSION if approved == str(BASIC_APPROVAL_VERSION) else 0,
    )


def store_autosave_preferences(settings: QSettings, value: AutosaveSettings) -> None:
    settings.setValue(_PREFIX + "enabled", value.enabled)
    settings.setValue(_PREFIX + "directory", str(value.directory) if value.directory else "")
    settings.setValue(_PREFIX + "format", value.format.value)
    settings.setValue(_PREFIX + "interrupted", value.interrupted)
    settings.setValue(_PREFIX + "basicApprovalVersion", value.basic_approval_version)
