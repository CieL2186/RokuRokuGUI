from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
import weakref

from PySide6.QtWidgets import QApplication

from qt_test_support import run_events_for, wait_for_qt
from source.controller.analysis_controller import AnalysisController, AnalysisEngine, AnalysisState
from source.controller.analysis_study import AnalysisStudy
from source.core.move import Move
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from test_analysis_controller import FIXTURE, MULTIPV
from test_analysis_session import HISTORY, MATE_HISTORY, history_replay


INFINITE = AnalysisSearchSettings(AnalysisSearchMode.INFINITE)
DEPTH = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 2)


class AnalysisStudyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = TemporaryDirectory(prefix="roku-analysis-study-")
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.log = folder / "usi.txt"
        self.gate = folder / "gate"
        self.engine = AnalysisEngine(sys._base_executable, ("-u", str(FIXTURE), str(self.log), str(self.gate),
                                                            "normal", MULTIPV))
        self.controller = AnalysisController(debounce_ms=40)
        self.addCleanup(self.cleanup_controller)

    def commands(self):
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=6), (self.controller.state, self.controller.error, self.commands()))

    def cleanup_controller(self):
        self.controller.close()
        self.wait(lambda: not self.controller.busy)

    def wait_for_candidate(self, study):
        self.wait(lambda: (result := study.result()) is not None and result.update.snapshot.candidates)

    def test_closed_study_is_not_kept_alive_by_the_session_callback(self):
        replay = history_replay()
        study = AnalysisStudy(self.controller, replay)
        self.assertTrue(study.open(self.engine, INFINITE))
        self.wait_for_candidate(study)
        session = study.session
        study.close()
        self.wait(lambda: not self.controller.busy)
        reference = weakref.ref(study)
        del study
        self.assertIsNone(reference())
        self.assertTrue(session.select_record_ply(1))
        self.assertFalse(self.controller.is_open)
        self.assertEqual(replay.ply, 0)

    def test_latest_position_and_explicit_stop_leave_the_original_replay_intact(self):
        replay = history_replay()
        study = AnalysisStudy(self.controller, replay)
        self.assertTrue(study.open(self.engine, INFINITE))
        self.wait_for_candidate(study)
        pid = self.controller.pid
        for ply in (1, 4, 11, 12, 13):
            study.session.select_record_ply(ply)
            self.assertIsNone(study.result())
        self.wait_for_candidate(study)
        result = study.result()
        self.assertEqual(result.update.snapshot.context.analysis_position_id, study.session.current.identity)
        self.assertEqual(result.update.snapshot.context.confirmed_plies, 13)
        self.assertEqual(result.update.snapshot.progress.depth, 4)
        self.assertIsNone(result.update.reply)
        self.assertEqual([command for command in self.commands() if command.startswith("position ")],
                         ["position startpos", "position startpos moves " + " ".join(HISTORY[:13])])
        self.assertEqual(self.controller.pid, pid)

        study.stop()
        self.wait(lambda: self.controller.state is AnalysisState.STOPPED)
        self.assertTrue(study.session.select_record_ply(12))
        self.assertIsNone(study.result())
        run_events_for(75)
        self.assertEqual(self.commands().count("go infinite"), 2)
        self.assertTrue(study.start())
        self.wait_for_candidate(study)
        self.assertEqual(self.commands().count("go infinite"), 3)
        self.assertEqual(self.controller.pid, pid)
        self.assertEqual(replay.ply, 0)
        self.assertIs(study.session.record, replay.prepared.record)

    def test_preview_freezes_selected_pv_pauses_search_and_adopts_the_shown_position(self):
        replay = history_replay(11)
        study = AnalysisStudy(self.controller, replay)
        self.assertTrue(study.open(self.engine, INFINITE))
        self.wait_for_candidate(study)
        root = study.session.current
        self.assertTrue(study.select_pv(1))
        preview = study.preview
        self.wait(lambda: self.controller.state is AnalysisState.STOPPED)
        self.assertEqual(self.commands().count("stop"), 1)
        self.assertTrue(study.seek_preview(1))
        self.assertIs(study.preview, preview)
        self.assertEqual(preview.position_at(1).phase, "対局")
        self.assertIs(study.session.current, root)
        self.assertIsNone(study.result())
        self.assertEqual(self.commands().count("go infinite"), 1)
        self.assertTrue(study.adopt_preview_position())
        self.assertIsNone(study.preview)
        self.assertEqual(study.session.current.position, preview.position_at(1))
        self.wait_for_candidate(study)
        self.assertEqual(study.result().update.snapshot.context.confirmed_plies, 12)
        self.assertEqual(self.commands().count("go infinite"), 2)
        self.assertEqual(replay.ply, 11)

    def test_preview_does_not_resume_after_explicit_stop_and_bestmove_does_not_play(self):
        study = AnalysisStudy(self.controller, history_replay(12))
        self.assertTrue(study.open(self.engine, DEPTH))
        self.wait(lambda: self.controller.state is AnalysisState.COMPLETE)
        root = study.session.current
        self.assertEqual(study.result().update.reply.move, Move("6e", "6d"))
        self.assertEqual(study.session.variation, ())
        self.assertTrue(study.select_pv(1))
        self.assertTrue(study.seek_preview(1))
        study.stop()
        study.leave_preview()
        run_events_for(75)
        self.assertEqual(self.commands().count("go depth 2"), 1)
        self.assertIs(study.session.current, root)
        self.assertFalse(self.controller.auto_search)

    def test_terminal_position_opens_study_without_sending_a_search(self):
        total = len(MATE_HISTORY)
        study = AnalysisStudy(self.controller, history_replay(total, history=MATE_HISTORY, games_plies=total))
        self.assertTrue(study.open(self.engine, DEPTH))
        self.wait(lambda: self.controller.state is AnalysisState.READY)
        self.assertIn("合法手", study.session.availability().reason)
        self.assertIsNone(study.result())
        self.assertFalse(any(command.startswith(("position ", "go ")) for command in self.commands()))

    def test_unopened_study_cannot_change_another_studys_engine_position(self):
        first = AnalysisStudy(self.controller, history_replay())
        other = AnalysisStudy(self.controller, history_replay(12))
        self.assertTrue(first.open(self.engine, DEPTH))
        self.assertFalse(other.open(self.engine, DEPTH))
        self.wait(lambda: self.controller.state is AnalysisState.COMPLETE)
        self.assertTrue(other.session.apply_move(Move("6e", "6d")))
        other.close()
        self.assertEqual(self.commands().count("go depth 2"), 1)
        self.assertEqual(first.result().update.snapshot.context.confirmed_plies, 0)
