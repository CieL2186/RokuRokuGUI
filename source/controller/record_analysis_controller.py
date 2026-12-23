"""Run one recorded-game position at a time on a dedicated analysis engine."""

from concurrent.futures import Future, ThreadPoolExecutor
from enum import Enum, auto
from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, Qt, Signal, Slot

from source.controller.analysis_controller import AnalysisController, AnalysisEngine, AnalysisResult, AnalysisState
from source.engine.ai_worker import EngineTimeouts
from source.engine.analysis_files import AnalysisFiles
from source.engine.analysis_target import AnalysisTarget
from source.engine.search_limits import AnalysisSearchSettings
from source.engine.search_request import AnalysisPositionId
from source.engine.usi_parser import USIIdentity
from source.kifu.analysis_session import AnalysisAvailability, AnalysisSession
from source.kifu.record_analysis import (
    PositionAnalysis, PositionAnalysisStatus, RecordAnalysis, RecordAnalysisRange, RecordEngineProfile,
)
from source.kifu.replay import PreparedReplay, ReplayCancelled, ReplaySession


class RecordAnalysisState(Enum):
    IDLE = auto()
    RUNNING = auto()
    STOPPING = auto()
    PAUSED = auto()
    COMPLETE = auto()
    FAILED = auto()
    CLOSING = auto()


def _prepare_target(
    prepared: PreparedReplay, session: AnalysisSession | None, ply: int, cancelled: Event,
) -> tuple[AnalysisSession, AnalysisAvailability | None]:
    if session is None:
        session = AnalysisSession(ReplaySession(prepared, ply))
    else:
        session.select_record_ply(ply)
    try:
        return session, session.availability(cancelled=cancelled.is_set)
    except ReplayCancelled:
        return session, None


class RecordAnalysisController(QObject):
    """Own the batch cursor and results on the UI thread, independent of the viewer."""

    changed = Signal()
    _target_prepared = Signal()

    def __init__(self, parent: QObject | None = None, *, timeouts: EngineTimeouts = EngineTimeouts()) -> None:
        super().__init__(parent)
        self._search = AnalysisController(self, timeouts=timeouts, debounce_ms=0, identify_files=True)
        self._search.state_changed.connect(self._search_state_changed)
        self._search.search_completed.connect(self._search_completed)
        self._search.engine_reaped.connect(self._resources_changed)
        self._target_prepared.connect(self._receive_target, Qt.ConnectionType.QueuedConnection)

        self._analysis: RecordAnalysis | None = None
        self._engine: AnalysisEngine | None = None
        self._engine_profile: tuple[USIIdentity, int] | None = None
        self._engine_files: AnalysisFiles | None = None
        self._wdl_enabled: bool | None = None
        self._engine_name = ""
        self._restored = False
        self._state = RecordAnalysisState.IDLE
        self._error: str | None = None
        self._next_ply = 0
        self._prepared_target: AnalysisTarget | None = None
        self._active_position: AnalysisPositionId | None = None

        self._executor: ThreadPoolExecutor | None = None
        self._session: AnalysisSession | None = None
        self._preparation: Future[tuple[AnalysisSession, AnalysisAvailability | None]] | None = None
        self._cancel_preparation: Event | None = None

    @property
    def analysis(self) -> RecordAnalysis | None:
        return self._analysis

    @property
    def state(self) -> RecordAnalysisState:
        return self._state

    @property
    def busy(self) -> bool:
        """Whether preparation or an engine still needs to be drained on close."""
        return self._preparation is not None or self._search.busy

    @property
    def error(self) -> str | None:
        return self._error

    @property
    def current_ply(self) -> int | None:
        if self._analysis is not None and self._next_ply in self._analysis.plies:
            return self._next_ply
        return None

    @property
    def engine_profile(self) -> tuple[USIIdentity, int] | None:
        """USI identity and effective MultiPV count negotiated for this analysis."""
        return self._engine_profile

    @property
    def archive_engine(self) -> RecordEngineProfile:
        identity, count = self._engine_profile or (None, None)
        return RecordEngineProfile(self._engine_name, identity, count, self._engine_files, self._wdl_enabled)

    @property
    def restored(self) -> bool:
        return self._restored

    @property
    def needs_engine_choice(self) -> bool:
        return self._restored and self._engine is None

    @property
    def can_resume(self) -> bool:
        if (self._state not in (RecordAnalysisState.PAUSED, RecordAnalysisState.FAILED)
                or self._preparation is not None or (self._search.busy and not self._search.is_open)):
            return False
        return (self._search.is_open or (self._engine_profile is None and not self._restored)
                or self.archive_engine.verifiable)

    def open(
        self, prepared: PreparedReplay, engine: AnalysisEngine, *,
        selection: RecordAnalysisRange = RecordAnalysisRange(),
        settings: AnalysisSearchSettings = AnalysisSearchSettings(),
    ) -> bool:
        if self._state is not RecordAnalysisState.IDLE:
            return False
        self._analysis = RecordAnalysis(prepared, selection, settings)
        self._engine = engine
        self._engine_name = Path(engine.path).name
        self._engine_profile = None
        self._error = None
        self._next_ply = self._analysis.plies.start
        self._state = RecordAnalysisState.RUNNING
        self._advance()
        self.changed.emit()
        return True

    def restore(self, analysis: RecordAnalysis, profile: RecordEngineProfile) -> bool:
        if self._state is not RecordAnalysisState.IDLE:
            return False
        self._analysis = analysis
        self._engine_name = profile.executable
        self._engine_files = profile.files
        self._wdl_enabled = profile.wdl_enabled
        if profile.identity is not None and profile.candidates is not None:
            self._engine_profile = profile.identity, profile.candidates
        self._restored = True
        self._next_ply = analysis.plies.start
        self._skip_committed()
        self._state = RecordAnalysisState.COMPLETE if self._next_ply == analysis.plies.stop else RecordAnalysisState.PAUSED
        self.changed.emit()
        return True

    def stop(self, *, release_engine: bool = False) -> None:
        """Preserve committed results and make the interrupted position eligible again."""
        if self._state is not RecordAnalysisState.RUNNING and not (
            release_engine and self._state in (RecordAnalysisState.STOPPING, RecordAnalysisState.PAUSED)
        ):
            return
        self._state = RecordAnalysisState.STOPPING
        self._cancel_target()
        if release_engine:
            self._release_resources()
        else:
            self._search.stop()
        self._resources_changed()

    def resume(self, engine: AnalysisEngine | None = None, *, settings: AnalysisSearchSettings | None = None) -> bool:
        if not self.can_resume or self._analysis is None or (settings is not None and settings != self._analysis.settings):
            return False
        if engine is not None and not self.needs_engine_choice:
            return False
        if engine is not None:
            self._engine = engine
        if self._engine is None:
            return False
        self._state = RecordAnalysisState.RUNNING
        self._error = None
        self._advance()
        self.changed.emit()
        return True

    def close(self) -> None:
        if self._state in (RecordAnalysisState.IDLE, RecordAnalysisState.CLOSING):
            return
        self._state = RecordAnalysisState.CLOSING
        self._cancel_target()
        self._release_resources()
        self._resources_changed()

    def _advance(self) -> None:
        analysis = self._analysis
        assert analysis is not None
        self._skip_committed()
        if self._next_ply == analysis.plies.stop:
            self._state = RecordAnalysisState.COMPLETE
            self._session = None
            self._release_resources()
            return

        assert self._preparation is None
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="record-analysis")
        self._cancel_preparation = Event()
        self._preparation = self._executor.submit(
            _prepare_target, analysis.prepared, self._session, self._next_ply, self._cancel_preparation,
        )
        self._preparation.add_done_callback(lambda _: self._target_prepared.emit())

    def _skip_committed(self) -> None:
        analysis = self._analysis
        assert analysis is not None
        while self._next_ply in analysis.plies and not analysis.needs_search(self._next_ply):
            self._next_ply += 1

    @Slot()
    def _receive_target(self) -> None:
        preparation = self._preparation
        assert preparation is not None
        self._preparation = self._cancel_preparation = None
        if self._state is not RecordAnalysisState.RUNNING:
            # The submitted session, if any, only advanced verified immutable history.
            self._resources_changed()
            return

        try:
            self._session, availability = preparation.result()
        except Exception as exc:
            self._fail(f"解析局面の準備に失敗しました。{exc}", mark_position=True)
            return
        assert availability is not None
        if availability.target is None:
            self._commit(PositionAnalysis(PositionAnalysisStatus.UNAVAILABLE, reason=availability.reason))
            return

        self._prepared_target = availability.target
        if self._search.is_open:
            self._dispatch()
        else:
            assert self._analysis is not None and self._engine is not None
            enable_wdl = self._wdl_enabled if self._wdl_enabled is not None else not self._restored
            if not self._search.open(self._engine, settings=self._analysis.settings,
                                     required_files=self._engine_files, enable_wdl=enable_wdl):
                self._fail("棋譜解析エンジンを起動できませんでした。")

    def _dispatch(self) -> None:
        target, self._prepared_target = self._prepared_target, None
        identity, capabilities = self._search.identity, self._search.capabilities
        assert target is not None and target.position_id is not None
        assert identity is not None and capabilities is not None
        profile = identity, capabilities.candidate_count
        if self._engine_profile is not None and self._engine_profile != profile:
            self._fail("エンジン識別情報または有効な候補数が変わったため、解析を再開できません。")
            return
        if self._wdl_enabled is not None and self._wdl_enabled != capabilities.wdl_enabled:
            self._fail("保存時と同じWDLの有効化状態を確認できないため、解析を再開できません。")
            return
        self._engine_profile = profile
        self._wdl_enabled = capabilities.wdl_enabled
        if self._engine_files is None:
            self._engine_files = capabilities.files
        self._active_position = target.position_id
        self._search.set_target(target)
        if not self._search.auto_search:
            self._search.start()

    @Slot(object)
    def _search_completed(self, result: AnalysisResult) -> None:
        if (self._state is RecordAnalysisState.RUNNING and self._active_position is not None
                and result.update.snapshot.context.analysis_position_id == self._active_position):
            self._active_position = None
            self._commit(PositionAnalysis.from_update(result.update))

    def _commit(self, result: PositionAnalysis) -> None:
        assert self._analysis is not None
        self._analysis.store_result(self._next_ply, result)
        self._next_ply += 1
        self._advance()
        self.changed.emit()

    @Slot(object)
    def _search_state_changed(self, state: AnalysisState) -> None:
        if (state is AnalysisState.READY and self._state is RecordAnalysisState.RUNNING
                and self._prepared_target is not None):
            self._dispatch()
        elif state is AnalysisState.FAILED and self._state in (RecordAnalysisState.RUNNING, RecordAnalysisState.STOPPING):
            self._fail(self._search.error or "棋譜解析エンジンが終了しました。",
                       mark_position=self._active_position is not None)
        elif state is AnalysisState.STOPPED and self._state is RecordAnalysisState.STOPPING:
            self._resources_changed()

    def _fail(self, message: str, *, mark_position: bool = False) -> None:
        assert self._analysis is not None
        if mark_position:
            self._analysis.store_result(self._next_ply, PositionAnalysis(PositionAnalysisStatus.FAILED, reason=message))
        self._error = message
        self._state = RecordAnalysisState.FAILED
        if self._restored and self._active_position is None:
            self._engine = None
        self._cancel_target()
        self._release_resources()
        self.changed.emit()

    def _cancel_target(self) -> None:
        if self._cancel_preparation is not None:
            self._cancel_preparation.set()
        self._prepared_target = None
        self._active_position = None

    def _release_resources(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        self._search.close()

    @Slot()
    def _resources_changed(self) -> None:
        if self._state is RecordAnalysisState.STOPPING and self._preparation is None and (
            not self._search.busy or self._search.state is AnalysisState.STOPPED
        ):
            self._state = RecordAnalysisState.PAUSED
        elif self._state is RecordAnalysisState.CLOSING and not self.busy:
            self._analysis = self._engine = self._engine_profile = self._session = None
            self._engine_files = None
            self._wdl_enabled = None
            self._engine_name = ""
            self._restored = False
            self._error = None
            self._state = RecordAnalysisState.IDLE
        self.changed.emit()
