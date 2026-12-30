"""Stage 6 pause ordering probe. Runs solely inside a stability-owned worker."""
import json
from pathlib import Path
import sys
from threading import Event
from time import perf_counter_ns
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/diagnostics"))
import stability
import stability_worker
run_standard = stability_worker.run


def monitor(task, out):
    from source.controller.game_controller import GameController
    from source.controller.match_controller import GameState
    from source.engine.match_transport import MatchTransport
    from source.engine.usi_transport import Kind
    from PySide6.QtWidgets import QApplication, QMainWindow

    original = GameController.pause_match
    events = []
    case = "clock"
    arrived = Event()
    emit = MatchTransport._emit
    def observe(transport, kind, *args, **kwargs):
        emit(transport, kind, *args, **kwargs)
        if kind is Kind.BESTMOVE:
            arrived.set()

    poll = MatchTransport.poll
    postponing = False
    def poll_until_pause(transport, limit):
        if postponing and arrived.is_set():
            return ()
        return poll(transport, limit)

    def snapshot(game):
        m = game.match_controller
        a = m._active_search
        if m.stopping_search:
            a = m.stopping_search.request
        if m._pending_ai_move:
            a = m._pending_ai_move.request
        c = m.match_clock
        windows = [w for w in QApplication.topLevelWidgets() if isinstance(w, QMainWindow)
                   and getattr(w, "controller", None) is game]
        w, = windows
        workers = {}
        for side, player in game._engines.items():
            worker = player._worker
            if worker is None:
                continue
            transport = worker._transport
            pending = transport.pending_result(worker._key(a)) if a and side == a.side else None
            workers[side] = dict(worker=worker.state.name, process=transport.state.name,
                                 generation=transport.generation, pid=transport.process_id,
                                 queued_ns=pending.at_ns if pending else None,
                                 received_ns=worker.result_clock_ns)
        return dict(ns=perf_counter_ns(), state=m.state.name, phase=game.position.phase,
                    ply=len(game.position.move_history), turn=m.turn_id, revision=m.revision,
                    last_move=str(game.position.move_history[-1]) if game.position.move_history else None,
                    match=m.match_id, search=a.search_id if a else None, side=m.current_side(),
                    pending_move=str(m._pending_ai_move.move) if m._pending_ai_move else None,
                    ended=m.result.reason.name if m.result else None, capture=m.capture_busy,
                    can_pause=game.can_pause_match(), can_resume=game.can_resume_match(),
                    blocked=w._pause_action_blocked(), refresh_scheduled=w._match_action_refresh.isActive(),
                    button=w.pause_button.isEnabled(),
                    menu=w.pause_match_action.isEnabled(), label=w.pause_match_action.text(),
                    clock=dict(side=c.current_side, elapsed=c.elapsed_ms(), paused=c._paused,
                               frozen=c._frozen_elapsed_ms, balance=c.snapshot_remaining(),
                               budget=c.turn_budget_ms(c.current_side) if c.current_side else None) if c else None,
                    workers=workers)

    def record(game, stage, **kw):
        item = dict(case=case, stage=stage, **snapshot(game), **kw)
        print(json.dumps(item, ensure_ascii=False), file=log, flush=True)
        events.append(item)
        return item

    def pause(game):
        record(game, "request")
        accepted = original(game)
        record(game, "returned", accepted=accepted)
        return accepted

    def check(test):
        game, m, w = test.game, test.match, test.window
        def sync():
            from qt_test_support import wait_for_qt
            assert wait_for_qt(lambda: test.pause.isEnabled() == w.pause_button.isEnabled() ==
                               ((game.can_pause_match() or game.can_resume_match()) and not w._pause_action_blocked())
                               and not w._match_action_refresh.isActive(), seconds=6)
            row = record(game, "settled")
            assert row["menu"] == row["button"]
            assert row["menu"] == ((row["can_pause"] or row["can_resume"]) and not row["blocked"])
            assert w.pause_button.defaultAction() is test.pause

        def paused():
            test.wait(lambda: m.state is GameState.PAUSED)
            sync()
            assert not game.pause_match()
            assert game.can_resume_match()
            assert not m.position.move_history

        phase, point = case.split("/")
        from test_ki2_reader import standard_document
        from source.kifu.ki2_reader import parse_ki2
        pos = parse_ki2(standard_document()).record.initial_position.to_position() if phase == "battle" else None
        mode = "battle_first_move" if pos else "normal"
        options = dict(time_mode="main_time", main_time_min=5, show_game_result=False)
        if point == "before":
            gate = test.gate()
            test.start_ai("gated_stop", position=pos, release=gate, **options)
            test.wait_for_go()
            sync()
            w.pause_button.click()
            assert m.state is GameState.PAUSING
            sync()
            assert not game.pause_match() and not game.resume_match()
            gate.touch()
            paused()
        elif point == "queued":
            nonlocal postponing
            postponing = True
            with patch.object(MatchTransport, "poll", poll_until_pause):
                test.start_ai(mode, position=pos, **options)
                test.wait_for_go()
                assert arrived.wait(3)
            postponing = False
            req = m._active_search
            worker = game._engines[req.side]._worker
            assert worker._transport.pending_result(worker._key(req)) is not None
            assert game.pause_match()
            paused()
            from source.engine.usi_parser import move_from_usi
            assert not m.submit_ai_move(req, move_from_usi("6e6d" if pos else "K*6f"))
        elif point == "waiting":
            from test_ai_move_pacing import ManualTimer
            timer = ManualTimer()
            clock = [0.0]
            m._now = lambda: clock[0]
            m._schedule_ai_move = timer.arm
            test.start_ai(mode, position=pos, ai_move_min_ms=1000, **options)
            test.wait(lambda: m.state is GameState.WAIT_AI_MOVE)
            stale = timer.active
            clock[0] = .5
            sync()
            test.pause.trigger()
            paused()
            clock[0] = 2.0
            w.pause_button.click()
            assert m.state is GameState.WAIT_AI_MOVE
            stale()
            assert not m.position.move_history
            clock[0] = 2.5
            timer.active()
            assert len(m.position.move_history) == 1
            sync()
        elif point == "committed":
            test.start_ai(mode, position=pos, **options)
            test.wait(lambda: m.state is GameState.WAIT_HUMAN and len(m.position.move_history) == 1)
            sync()
            for i in range(3):
                w.pause_button.click()
                assert m.state is GameState.PAUSED and len(m.position.move_history) == 1
                assert not game.pause_match()
                test.pause.trigger()
                assert m.state is GameState.WAIT_HUMAN and not game.resume_match()
                sync()
        elif point == "resign":
            test.start_ai("resign", position=pos, **options)
            test.wait(m.is_ended)
            sync()
            assert not game.pause_match() and not test.pause.isEnabled()
            assert m.result.reason.name == "RESIGNATION"
        elif point == "flood":
            from source.engine.ai_worker import AIWorker
            from functools import partial
            args = ("-u", str(ROOT / "tests/fixtures/search_info_engine.py"), "wdl_flood")
            settings = dict(black_player="AI", black_engine_path=sys.executable, white_player="Human", **options)
            reached, release = Event(), Event()
            info = MatchTransport._info
            def gated_info(transport, search, text, stamp):
                info(transport, search, text, stamp)
                if transport.info_count == 100:
                    reached.set()
                    release.wait(4)
            with patch.object(MatchTransport, "_info", gated_info), patch(
                    "source.controller.game_controller.AIWorker", partial(AIWorker, arguments=args)):
                try:
                    game.new_game_from_settings(settings)
                    test.wait(reached.is_set)
                    sync()
                    w.pause_button.click()
                    assert m.state is GameState.PAUSING
                finally:
                    release.set()
                paused()
        else:
            from source.controller.match_controller import EndReason
            ms = int(point)
            clock = [0.0]
            m._now = lambda: clock[0]
            test.start_ai("hold", position=pos, ai_move_min_ms=1000, time_mode="byoyomi",
                          byoyomi_ms=500, lose_on_time=True, show_game_result=False)
            test.wait_for_go()
            sync()
            clock[0] = ms / 1000
            assert game.pause_match() == (ms <= 500)
            if ms <= 500:
                paused()
                assert game.match_clock.elapsed_ms() == ms
            else:
                assert m.result.reason is EndReason.TIMEOUT
                sync()
        record(game, "verified")

    with (out / "pause.jsonl").open("x", encoding="utf8") as log, patch.object(GameController, "pause_match", pause):
        if task["kind"] == "clock":
            result = run_standard(task, out)
        else:
            from test_pause_resume_gui import PauseResumeGuiTest
            PauseResumeGuiTest.setUpClass()
            cases = [phase + "/" + point for phase in ("placement", "battle")
                     for point in ("before", "queued", "waiting", "committed", "resign", "499", "500", "501")]
            cases.append("placement/flood")
            result = dict(cases=cases, rounds=task["rounds"])
            with patch.object(MatchTransport, "_emit", observe):
                for trial in range(task["rounds"]):
                    for case in cases:
                        arrived.clear()
                        test = PauseResumeGuiTest()
                        try:
                            test.setUp()
                            check(test)
                        except BaseException:
                            record(test.game, "failed")
                            raise
                        finally:
                            test.doCleanups()
        result["requests"] = sum(e["stage"] == "request" for e in events)
        result.setdefault("required", []).append("pause.jsonl")
        return result


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions must be enabled")
    if len(sys.argv) == 2:
        stability_worker.run = monitor
        stability_worker.main()
    else:
        label, platform, count, engine = sys.argv[1:]
        if label not in ("pause", "clock") or platform not in ("windows", "offscreen") or int(count) < 1:
            raise SystemExit("Invalid platform or trial count")
        stability.WORKER = Path(__file__).resolve()
        if label == "clock":
            plan = {f"clock-{i}": stability.task("clock", engine=engine, platform=platform) for i in range(int(count))}
        else:
            plan = {"pause": stability.task("pause", rounds=int(count), platform=platform)}
        for task in plan.values():
            task["probe_sha256"] = stability.sha(stability.WORKER)
        folder, passed = stability.run(plan, label + "-" + platform, ROOT / "artifacts" / "stability")
        sys.exit(0 if passed else 1)
