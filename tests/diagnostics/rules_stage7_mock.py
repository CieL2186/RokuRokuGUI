"""Repeat selected integration paths using the existing USI fixture."""

import argparse
from contextlib import ExitStack
import json
import os
import sys
import time
from weakref import ref
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from test_engine_communication import (
    AIWorker, Adjudication, EndReason, EngineCommunicationTest, GameState, MatchOutcome,
    Move, PYTHON, SearchMode, SearchRequest, SearchSettings,
)
from stage4_runtime import process_memory, same_process


class Trial(EngineCommunicationTest):
    def tracked(self):
        from source.engine.match_transport import MatchTransport
        previous = MatchTransport._wire
        processes = {}

        def observe(transport, direction, line, stamp):
            if direction == ">" and line == "usi":
                pid = transport.process_id
                sample = process_memory(pid)
                assert sample is not None
                processes[pid] = sample["created_100ns"]
            previous(transport, direction, line, stamp)

        hook = patch.object(MatchTransport, "_wire", observe)
        hook.start()
        self.addCleanup(hook.stop)
        self.addCleanup(lambda: self.assertFalse([pid for pid, created in processes.items()
                                                  if same_process(pid, created)]))
        return processes

    def cycle(self, operation):
        if operation in ("stop", "force"):
            if operation == "stop":
                self.test_stop_drains_old_bestmove_before_reusing_process()
            else:
                self.test_quit_timeout_kills_process_before_thread_exits()
            return
        old_processes = self.tracked()
        white = "resign_after_two" if operation in ("end", "undo") else "normal"
        window, controller, logs = self.start_gui_match(None, white, time_mode="none")
        match = controller.match_controller
        player = controller.white_player
        endings = []
        end = match.on_game_over

        def ended(result):
            endings.append((match._match_id, result))
            end(result)

        match.on_game_over = ended
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        if operation in ("end", "undo"):
            for piece, square in (("K", "6f"), ("G", "5f")):
                self.assertTrue(controller.submit_human_move(Move(None, square, drop_piece=piece)))
                self.wait_until(lambda: match.is_ended() or match.state == GameState.WAIT_HUMAN)
            self.assertEqual(match.result.reason, EndReason.RESIGNATION)
        if operation == "new":
            controller.new_game_from_settings({})
        elif operation == "interrupt":
            controller.interrupt_match()
        elif operation == "undo":
            old_id = match._match_id
            controller.undo_move()
            self.wait_until(lambda: match._match_id > old_id and match.state == GameState.WAIT_HUMAN)
            # The scripted AI replays its response after the two-ply undo.
            self.assertEqual(len(match.position.move_history), 2)
            controller.interrupt_match()
        self.wait_until(lambda: not controller._engines)
        self.assertFalse(player.is_busy)
        self.assertTrue(old_processes)
        self.assertEqual(len(endings), 2 if operation == "undo" else 1)
        expected = ["[white] > gameover lose"] if operation in ("end", "undo") else []
        self.assertEqual([line for line in logs if "> gameover " in line], expected)
        history = list(match.position.move_history)
        result = match.result
        request = SearchRequest(endings[0][0], 1, "white")
        self.assertFalse(match.submit_ai_move(request, Move(None, "1a", drop_piece="K")))
        self.assertEqual(match.position.move_history, history)
        self.assertIs(match.result, result)

    def rematches(self, limit):
        processes = self.tracked()
        _, controller, logs = self.start_gui_match(
            "repetition", "repetition", time_mode="main_time", automatic_restart=True,
            restart_limit=limit, repetition_adjudication=Adjudication.SWAP,
            black_name="A", white_name="B", black_main_time_min=2, white_main_time_min=5,
            black_engine_path=PYTHON, white_engine_path=os.path.dirname(PYTHON) + os.sep + "." + os.sep
            + os.path.basename(PYTHON),
            black_search_settings=SearchSettings(SearchMode.NODES, 12000),
            white_search_settings=SearchSettings(SearchMode.MOVETIME, 300),
        )
        match = controller.match_controller
        begin = controller._begin_new_game
        end = match.on_game_over
        players, snapshots, series_samples = [], [], []
        engine_paths = (controller.black_player.engine_path, controller.white_player.engine_path)
        move_refs = []
        started = [match._match_id]
        series = controller._series_id

        def inspect_end(result):
            players[:] = controller._engines.values()
            if match.result.reason is EndReason.REPETITION:
                self.assertEqual(result, "draw")
            end(result)

        def inspect_begin(settings, *args, **kwargs):
            if kwargs.get("rematch"):
                self.assertTrue(all(not player.is_busy for player in players))
                self.assertFalse(controller._engines)
                index = len(started)
                seats = ("B", "A") if index % 2 else ("A", "B")
                banks = (300000, 120000) if index % 2 else (120000, 300000)
                searches = (300, 12000) if index % 2 else (12000, 300)
                paths = engine_paths[::-1] if index % 2 else engine_paths
                self.assertEqual(tuple(settings[f"{side}_name"] for side in ("black", "white")), seats)
                self.assertEqual(tuple(settings[f"{side}_search_settings"].value
                                       for side in ("black", "white")), searches)
                self.assertEqual(tuple(settings[f"{side}_engine_path"] for side in ("black", "white")), paths)
                self.assertEqual(tuple(kwargs["match_clock"].snapshot_remaining().values()), banks)
                record = controller.finished_matches[-1]
                self.assertEqual(record.plies, 28)
                self.assertEqual(record.result.reason, EndReason.REPETITION)
                self.assertEqual(record.result.outcome, MatchOutcome.DRAW)
                self.assertEqual(record.series_id, series)
                snapshots.append((record, repr(record)))
                move_refs.extend(ref(move) for move in record.moves)
                if index == 1 or index % 10 == 0:
                    series_samples.append((index, process_memory(os.getpid())))
            begin(settings, *args, **kwargs)
            started.append(match._match_id)

        match.on_game_over = inspect_end
        self.addCleanup(setattr, match, "on_game_over", end)
        deadline = time.monotonic() + 600
        with patch.object(controller, "_begin_new_game", inspect_begin):
            while time.monotonic() < deadline:
                self.app.processEvents()
                if match.is_ended() and not controller.rematch_pending and not controller._engines:
                    break
                time.sleep(.001)
        self.assertEqual(len(set(started)), limit + 1)
        self.assertEqual(controller._automatic_restarts, limit)
        self.assertEqual(len(controller.finished_matches), limit)
        self.assertIn("上限", controller._status_text)
        self.assertEqual(match.result.outcome, MatchOutcome.DRAW)
        self.assertTrue(all(not player.is_busy for player in players))
        self.assertFalse([pid for pid, created in processes.items() if same_process(pid, created)])
        for side in ("black", "white"):
            self.assertEqual(logs.count(f"[{side}] > gameover draw"), limit + 1)
            self.assertEqual(logs.count(f"[{side}] > quit"), limit + 1)
        self.assertTrue(all(repr(record) == saved for record, saved in snapshots))
        self.assertEqual(sum(move() is not None for move in move_refs), limit * 28)
        before_reset = process_memory(os.getpid())
        snapshots.clear()
        del inspect_begin
        controller.new_game_from_settings({})
        self.assertNotEqual(controller._series_id, series)
        self.assertEqual(controller.finished_matches, ())
        self.assertEqual(controller._automatic_restarts, 0)
        old_moves_after_reset = sum(move() is not None for move in move_refs)
        self.assertEqual(old_moves_after_reset, 0)
        return dict(started=len(started), records=limit, observed_pids=len(processes),
                    archived_moves_released=len(move_refs) - old_moves_after_reset,
                    samples=series_samples, before_reset=before_reset,
                    after_reset=process_memory(os.getpid()))


def run_operation(operation, rematch_limit):
    case = Trial()
    try:
        if operation == "rematch":
            return case.rematches(rematch_limit)
        if operation in ("cancel", "race_undo", "race_new", "close"):
            case.tracked()
            case.test_rematch_cannot_start_during_reaping_and_user_actions_win(
                operations=({"race_undo": "undo", "race_new": "new"}.get(operation, operation),))
        else:
            case.cycle(operation)
        return {}
    finally:
        with ExitStack() as cleanups:
            for callback, args, kwargs in case._cleanups:
                cleanups.callback(callback, *args, **kwargs)


SCHEDULE = (
    ("new", 40), ("end", 40), ("undo", 40), ("interrupt", 40),
    ("stop", 20), ("force", 10), ("race_new", 3), ("race_undo", 3), ("cancel", 2), ("close", 2),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("pilot", "cycles", "rematch"))
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    Trial.setUpClass()
    schedule = (("rematch", 1),) if args.mode == "rematch" else SCHEDULE
    with args.log.open("w", encoding="utf-8") as stream:
        for block in range(1, 6 if args.mode == "cycles" else 2):
            for operation, count in schedule:
                for cycle in range(1, (1 if args.mode == "pilot" else count) + 1):
                    started = time.monotonic()
                    stats = run_operation(operation, 100)
                    print(json.dumps(dict(block=block, operation=operation, cycle=cycle,
                                          seconds=time.monotonic()-started, **stats)), file=stream, flush=True)


if __name__ == "__main__":
    main()
