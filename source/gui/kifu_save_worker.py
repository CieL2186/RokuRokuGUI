"""Publish a frozen KI2 plan and deliver its outcome on the GUI thread."""

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, QTimer, Signal

from source.gui.kifu_dialogs import filename_part
from source.kifu.autosave import AutosaveEvent
from source.kifu.ki2_diagnostics import Ki2SaveError, Ki2SaveErrorKind
from source.kifu.ki2_writer import Ki2OmissionApproval, Ki2SavePlan, Ki2SaveResult, save_ki2, save_ki2_unique


AUTOSAVE_NAME_ATTEMPTS = 32


def autosave_destinations(event: AutosaveEvent, directory: Path):
    record = event.captured.record
    black = filename_part(record.black.name or "", "先手", 36)
    white = filename_part(record.white.name or "", "後手", 36)
    stem = f"{event.ended_at:%Y%m%d_%H%M%S}_{black}_vs_{white}_g{event.game_number:03}"
    # The numeric prefix prevents reserved Windows base names.
    suffix = event.output_format.suffix
    yield directory / f"{stem}{suffix}"
    for number in range(2, AUTOSAVE_NAME_ATTEMPTS + 1):
        yield directory / f"{stem}-{number:03}{suffix}"


def save_autosave(event: AutosaveEvent, directory: Path | None, *, cancelled) -> Ki2SaveResult:
    if directory is None or not directory.is_absolute():
        raise Ki2SaveError(Ki2SaveErrorKind.DESTINATION, "plan", "自動保存先が指定されていません。")
    return save_ki2_unique(event.captured, autosave_destinations(event, directory), event.output_format,
                           approved_omissions=event.settings.approved_omissions, cancelled=cancelled)


class KifuSaveWorker(QObject):
    completed = Signal(object, object)  # result, error

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ki2-save")
        self._future: Future[Ki2SaveResult] | None = None
        self._cancel = Event()
        self._closed = False
        self._timer = QTimer(self)
        self._timer.setInterval(15)
        self._timer.timeout.connect(self._poll)

    @property
    def busy(self) -> bool:
        return self._future is not None

    def submit(self, plan: Ki2SavePlan, approval: Ki2OmissionApproval | None) -> bool:
        return self._submit(save_ki2, plan, approval=approval)

    def submit_auto(self, event: AutosaveEvent, directory: Path | None) -> bool:
        return self._submit(save_autosave, event, directory)

    def _submit(self, save, *args, **kwargs) -> bool:
        if self.busy or self._closed:
            return False
        self._cancel.clear()
        self._future = self._executor.submit(save, *args, **kwargs, cancelled=self._cancel.is_set)
        self._timer.start()
        return True

    def cancel(self) -> None:
        self._cancel.set()

    def shutdown(self) -> None:
        if not self._closed:
            self._closed = True
            self.cancel()
            self._executor.shutdown(wait=False)

    def _poll(self) -> None:
        future = self._future
        if future is None or not future.done():
            return
        self._future = None
        self._timer.stop()
        # A request that published successfully stays successful even if cancelled afterwards.
        try:
            result = future.result()
        except Exception as exc:
            self.completed.emit(None, exc)
        else:
            self.completed.emit(result, None)
