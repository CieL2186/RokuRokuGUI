"""GUI-thread scheduling for the shared KI2 save worker."""

from collections import OrderedDict, deque
from dataclasses import dataclass, replace
from enum import Enum, auto
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from source.gui.kifu_save_worker import KifuSaveWorker
from source.kifu.autosave import AutosaveEvent
from source.kifu.ki2_diagnostics import Ki2SaveError, Ki2SaveErrorKind as Error
from source.kifu.ki2_syntax import MAX_PLIES
from source.kifu.ki2_writer import Ki2OmissionApproval, Ki2SavePlan, Ki2SaveResult


AUTOSAVE_LIMIT = 8
REMATCH_BACKLOG = 7
FAILED_LIMIT = 3
RETRY_LIMIT = 2
SAVE_HISTORY_LIMIT = 30
_RETRYABLE = {Error.DESTINATION, Error.FILE_EXISTS, Error.TEMP_CREATE, Error.WRITE, Error.PUBLISH}


class AutoSaveState(Enum):
    WAITING = auto()
    SAVING = auto()
    SAVED = auto()
    FAILED = auto()
    UNACCEPTED = auto()
    CANCELLED = auto()


@dataclass(frozen=True, slots=True)
class ManualSave:
    plan: Ki2SavePlan
    approval: Ki2OmissionApproval | None


@dataclass(frozen=True, slots=True)
class AutoSave:
    event: AutosaveEvent
    directory: Path | None
    reserved: bool = False
    attempts: int = 0

    @property
    def label(self) -> str:
        series, match = self.event.key
        return f"シリーズ{series}・対局{match}（第{self.event.game_number}局・{self.event.plies}手）"


class KifuSaveManager(QObject):
    changed = Signal()
    manual_completed = Signal(object, object)
    auto_saved = Signal(object, object)  # Immutable event and publish result

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self.worker = KifuSaveWorker(self)
        self.worker.completed.connect(self._completed)
        self._queue: deque[AutoSave] = deque()
        self._manual: ManualSave | None = None
        self._active: ManualSave | AutoSave | None = None
        self._last_manual = False
        self._latest_key = (0, 0)
        self._observed_key: tuple[int, int] | None = None
        self._auto_outcomes: OrderedDict[tuple[int, int], AutoSaveState] = OrderedDict()
        self._sealed = False
        self._discarding = False
        self._pump = QTimer(self)
        self._pump.setSingleShot(True)
        self._pump.timeout.connect(self._dispatch)
        self.accepted = self.duplicates = self.unaccepted = 0
        self.succeeded = self.failed = self.cancelled = self.retries = 0
        self.latest: tuple[str, Path] | None = None
        self.history: deque[str] = deque(maxlen=SAVE_HISTORY_LIMIT)
        self.retryable: OrderedDict[tuple[int, int], AutoSave] = OrderedDict()

    @property
    def auto_running(self) -> int:
        return int(isinstance(self._active, AutoSave))

    @property
    def auto_waiting(self) -> int:
        return len(self._queue)

    @property
    def normal_count(self) -> int:
        active = isinstance(self._active, AutoSave) and not self._active.reserved
        return int(active) + sum(not job.reserved for job in self._queue)

    def backlogged(self) -> bool:
        return self.normal_count >= REMATCH_BACKLOG

    @property
    def manual_pending(self) -> bool:
        return self._manual is not None or isinstance(self._active, ManualSave)

    @property
    def busy(self) -> bool:
        return bool(self._active or self._manual or self._queue)

    @property
    def unsaved(self) -> int:
        return self.failed + self.unaccepted + self.cancelled

    def observe_auto(self, key: tuple[int, int] | None) -> None:
        # Keep the currently displayable outcome even if other jobs finish afterwards.
        self._observed_key = key

    def auto_state(self, key: tuple[int, int]) -> AutoSaveState | None:
        if isinstance(self._active, AutoSave) and self._active.event.key == key:
            return AutoSaveState.SAVING
        if any(job.event.key == key for job in self._queue):
            return AutoSaveState.WAITING
        if key in self.retryable:
            return AutoSaveState.FAILED
        return self._auto_outcomes.get(key)

    def _remember_auto(self, key: tuple[int, int], state: AutoSaveState) -> None:
        self._auto_outcomes[key] = state
        self._auto_outcomes.move_to_end(key)
        if len(self._auto_outcomes) > SAVE_HISTORY_LIMIT:
            oldest = next(item for item in self._auto_outcomes if item != self._observed_key)
            del self._auto_outcomes[oldest]

    def submit_auto(self, event: AutosaveEvent) -> bool:
        # End events are delivered synchronously by the single live controller.
        if event.key <= self._latest_key:
            self.duplicates += 1
            return False
        self._latest_key = event.key
        job = AutoSave(event, event.settings.directory, reserved=event.closing)
        if self._sealed:
            return self._reject(job, "保存要求の受付を終了しました。")
        if event.error is not None:
            return self._reject(job, f"{event.error.kind.value} / {event.error.detail}")
        if event.captured is None or event.plies > MAX_PLIES:
            return self._reject(job, "棋譜を取得できないか、対応する手数上限を超えています。")
        if job.reserved:
            if ((isinstance(self._active, AutoSave) and self._active.reserved)
                    or any(item.reserved for item in self._queue)):
                return self._reject(job, "終了用の保存枠を使用中です。")
        elif self.normal_count >= AUTOSAVE_LIMIT:
            return self._reject(job, "自動保存の待機枠が満杯です。")
        self._queue.append(job)
        self.accepted += 1
        self._pump.start()
        return True

    def _reject(self, job: AutoSave, reason: str) -> bool:
        self.unaccepted += 1
        self._remember_auto(job.event.key, AutoSaveState.UNACCEPTED)
        self.history.append(f"未受付 {job.label}\n{reason}")
        self._pump.start()
        return False

    def submit_manual(self, plan: Ki2SavePlan, approval: Ki2OmissionApproval | None, *, retry: bool = False) -> bool:
        if self.manual_pending or self._discarding or (self._sealed and not retry):
            return False
        self._manual = ManualSave(plan, approval)
        self._pump.start()
        return True

    def retry(self, key: tuple[int, int], directory: Path) -> bool:
        if self._discarding or self.normal_count >= AUTOSAVE_LIMIT:
            return False
        job = self.retryable.pop(key, None)
        if job is None:
            return False
        self._queue.append(replace(job, directory=directory, reserved=False, attempts=job.attempts + 1))
        self.retries += 1
        self.failed -= 1
        self._pump.start()
        return True

    def cancel_manual(self) -> None:
        if isinstance(self._active, ManualSave):
            self.worker.cancel()
        elif self._manual is not None:
            self._manual = None
            self.manual_completed.emit(None, self._cancel_error())
            self._pump.start()

    @staticmethod
    def _cancel_error() -> Ki2SaveError:
        return Ki2SaveError(Error.CANCELLED, "cancel", "棋譜の保存を取り消しました。")

    def seal(self, *, discard: bool = False) -> None:
        self._sealed = True
        if discard:
            self._discarding = True
            while self._queue:
                self._cancel_auto(self._queue.popleft())
            self.cancel_manual()
            if self._active is not None:
                self.worker.cancel()
        self._pump.start()

    def _dispatch(self) -> None:
        if self._active is None and not self._discarding:
            job = self._take_next()
            if job is not None:
                self._active = job
                try:
                    if isinstance(job, ManualSave):
                        submitted = self.worker.submit(job.plan, job.approval)
                    else:
                        submitted = self.worker.submit_auto(job.event, job.directory)
                    if not submitted:
                        raise RuntimeError("棋譜保存ワーカーを起動できません。")
                except Exception as exc:
                    self._completed(None, exc)
        self.changed.emit()

    def _take_next(self) -> AutoSave | ManualSave | None:
        if self._manual is not None and (not self._last_manual or not self._queue):
            job, self._manual = self._manual, None
            self._last_manual = True
            return job
        if self._queue:
            self._last_manual = False
            return self._queue.popleft()
        return None

    def _completed(self, result: Ki2SaveResult | None, error: Exception | None) -> None:
        job, self._active = self._active, None
        self._pump.start()
        if isinstance(job, ManualSave):
            self.manual_completed.emit(result, error)
        elif isinstance(job, AutoSave):
            if result is not None:
                self.succeeded += 1
                self._remember_auto(job.event.key, AutoSaveState.SAVED)
                self.latest = job.label, result.destination
                if result.cleanup_warning:
                    self.history.append(f"{job.label}\n{result.destination}\n{result.cleanup_warning}")
                self.auto_saved.emit(job.event, result)
            elif isinstance(error, Ki2SaveError) and error.kind is Error.CANCELLED:
                self._cancel_auto(job)
            else:
                self._fail_auto(job, error)

    def _cancel_auto(self, job: AutoSave) -> None:
        self.cancelled += 1
        self._remember_auto(job.event.key, AutoSaveState.CANCELLED)
        self.history.append(f"未保存 {job.label}\n保存を取り消しました。")

    def _fail_auto(self, job: AutoSave, error: Exception | None) -> None:
        self.failed += 1
        self._remember_auto(job.event.key, AutoSaveState.FAILED)
        detail = str(error) if error else "保存結果を取得できませんでした。"
        diagnostic = getattr(error, "diagnostic", None)
        if diagnostic is not None:
            path = diagnostic.destination or job.directory
            detail = f"{diagnostic.kind.value} / {detail}\n{path}"
            if diagnostic.field:
                detail += f"\n項目 {diagnostic.field}"
            if diagnostic.location.ply is not None:
                detail += f"\n{diagnostic.location.ply}手目"
        if error is not None and isinstance(error.__cause__, OSError):
            detail += f"\n{error.__cause__}"
        if notes := getattr(error, "__notes__", ()):
            detail += "\n" + "\n".join(notes)
        if diagnostic is None or diagnostic.kind not in _RETRYABLE:
            detail += "\n保存先を変更しても解決できないため再試行できません。"
        elif job.attempts >= RETRY_LIMIT:
            detail += "\n再試行の上限に達しました。"
        else:
            self.retryable[job.event.key] = job
            if len(self.retryable) > FAILED_LIMIT:
                _, oldest = self.retryable.popitem(last=False)
                self.history.append(f"{oldest.label}\n保持上限に達したため再試行用の棋譜を解放しました。")
        self.history.append(f"保存失敗 {job.label}\n{detail}")
