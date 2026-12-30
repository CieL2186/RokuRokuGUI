"""Connect a detached study to the analysis engine without editing the match."""

from __future__ import annotations

from weakref import ref

from source.controller.analysis_controller import AnalysisController, AnalysisEngine, AnalysisResult
from source.engine.search_info import SearchSnapshot
from source.engine.search_limits import AnalysisSearchSettings
from source.kifu.analysis_session import AnalysisSession
from source.kifu.pv import PVReplay, prepare_pv_replay
from source.kifu.replay import ReplaySession


class AnalysisStudy:
    def __init__(self, controller: AnalysisController, replay: ReplaySession | None = None) -> None:
        self._controller = controller
        self._engine_session_id: int | None = None
        # The session can outlive the study. Its callback must not retain the replay owner.
        owner = ref(self)

        def position_changed() -> None:
            if (study := owner()) is not None:
                study._on_position_changed()

        self.session = AnalysisSession(replay, on_change=position_changed)
        self._preview: PVReplay | None = None
        self._preview_ply = 0
        self._resume_after_preview = False

    @property
    def preview(self) -> PVReplay | None:
        return self._preview

    @property
    def preview_ply(self) -> int:
        return self._preview_ply

    def open(self, engine: AnalysisEngine, settings: AnalysisSearchSettings = AnalysisSearchSettings()) -> bool:
        if not self._controller.open(engine, self.session.availability().target, settings=settings):
            return False
        self._engine_session_id = self._controller.session_id
        self._clear_preview()
        return True

    def start(self) -> bool:
        if not self._owns_engine():
            return False
        self._clear_preview()
        return self._controller.start()

    def stop(self) -> None:
        self._resume_after_preview = False
        if self._owns_engine():
            self._controller.stop()

    def close(self) -> None:
        self._clear_preview()
        if self._owns_engine():
            self._controller.close()
        self._engine_session_id = None

    def result(self) -> AnalysisResult | None:
        if not self._owns_engine() or self._preview_ply != 0:
            return None
        result = self._controller.result()
        if result is not None and result.update.snapshot.context.analysis_position_id == self.session.current.identity:
            return result
        return None

    def select_pv(self, rank: int, *, displayed: SearchSnapshot | None = None) -> bool:
        result = self.result()
        if result is None:
            return False
        snapshot = result.update.snapshot
        if displayed is not None:
            if snapshot.context is not displayed.context:
                return False
            snapshot = displayed
        candidate = next((item for item in snapshot.candidates if item.rank == rank), None)
        sample = candidate.analysis_sample if candidate is not None else None
        if sample is None or not sample.info.pv:
            return False
        info = sample.info
        preview = prepare_pv_replay(snapshot.context, info.pv, truncated=info.pv_truncated)
        if preview is None:
            return False
        was_previewing = self._preview is not None
        if not was_previewing:
            self._resume_after_preview = self._controller.auto_search
        self._preview = preview
        self._preview_ply = 0
        if not was_previewing:
            self._controller.stop()
        return True

    def seek_preview(self, ply: int) -> bool:
        if (self._preview is None or type(ply) is not int
                or not 0 <= ply <= len(self._preview.steps) or ply == self._preview_ply):
            return False
        self._preview_ply = ply
        return True

    def leave_preview(self) -> None:
        if self._clear_preview() and self._owns_engine() and self._controller.error is None:
            self._controller.start()

    def adopt_preview_position(self) -> bool:
        return self._preview is not None and self.session.import_pv(self._preview, self._preview_ply)

    def _clear_preview(self) -> bool:
        resume = self._resume_after_preview
        self._preview = None
        self._preview_ply = 0
        self._resume_after_preview = False
        return resume

    def _on_position_changed(self) -> None:
        resume = self._clear_preview()
        if self._owns_engine():
            self._controller.set_target(self.session.availability().target)
            if resume and self._controller.error is None:
                self._controller.start()

    def _owns_engine(self) -> bool:
        return self._engine_session_id is not None and self._engine_session_id == self._controller.session_id
