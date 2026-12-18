"""Protocol checks for the analysis GUI's deterministic USI fixture."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ENGINE = Path(__file__).resolve().with_name("fixtures") / "analysis_gui_engine.py"


class AnalysisGuiEngineTest(unittest.TestCase):
    def test_late_and_repeated_stop_do_not_emit_extra_bestmoves(self):
        # The fixture finishes a fixed search before reading the next command.
        # A stop immediately queued after go therefore arrives after completion.
        commands = (
            "usi", "isready", "position startpos", "go depth 3", "stop",
            "position startpos moves N*1f", "go infinite", "stop", "stop", "quit",
        )
        with TemporaryDirectory(prefix="roku-analysis-fixture-") as directory:
            root = Path(directory)
            completed = subprocess.run(
                [sys._base_executable, "-u", str(ENGINE), str(root / "usi.txt"), str(root / "gate"), "normal"],
                input="\n".join(commands) + "\n", encoding="utf-8", capture_output=True, timeout=10, check=True,
            )

        replies = completed.stdout.splitlines()
        self.assertEqual([line for line in replies if line.startswith("bestmove ")],
                         ["bestmove N*1f", "bestmove K*5a"])
        self.assertEqual([line for line in replies if line.startswith("info depth 99 ")],
                         ["info depth 99 score cp 999 pv K*5a"])
