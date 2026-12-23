"""Bound WDL history and exercise the real canvas cache at its retention limit."""

from dataclasses import replace
import json
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from PySide6.QtWidgets import QApplication

from source.controller.match_search_info import MAX_EVALUATION_POINTS, MatchSearchInfo
from source.core.position import Position
from source.engine.search_info import SearchContext, SearchEngine, SearchInfoAccumulator, SearchPosition, SearchUpdate
from source.engine.search_request import SearchRequest
from source.engine.usi_parser import USIIdentity, USIParser
from source.gui.evaluation_graph import EvaluationGraph, WinRateGraphData, WinRatePerspective


def main():
    app = QApplication([])
    root = SearchPosition.capture(Position(keep_undo=False))
    engine = SearchEngine(1, USIIdentity(name="capacity fixture"))
    store = MatchSearchInfo()
    store.reset(1)
    reply = USIParser.parse_bestmove("N*1f")
    for ply in range(MAX_EVALUATION_POINTS + 3):
        black = ply % 2 == 0
        side = "black" if black else "white"
        context = SearchContext(ply + 1, engine, replace(root, side_to_move=side, phase="配置" if ply < 12 else "対局"),
                                ply, match_id=1, turn_id=ply + 1)
        mailbox = store.begin(context)
        accumulator = SearchInfoAccumulator(context, wdl_enabled=True)
        phase = "placement" if ply < 12 else "match"
        info = USIParser.parse_info(f"depth 1 score cp 75 rrwdl v1 bounded {phase} 532 28 440 pv N*1f")
        accumulator.update(info)
        mailbox.publish(SearchUpdate(accumulator.snapshot(reply), reply))
        store.commit(SearchRequest(1, ply + 1, side), reply.move, ply + 1)

    history = store.win_rate_history()
    assert len(history.points) == len(store.history().points) == MAX_EVALUATION_POINTS
    assert history.points[0].ply == 3 and history.evicted_through_ply == 2
    assert not history.points[9].follows(history.points[7])
    graph = EvaluationGraph(expanded=True)
    graph.resize(760, 500)
    graph.show()
    app.processEvents()
    data = WinRateGraphData(history, history.points[-1].ply + 1, 12, ("black", "white"))
    canvas = graph.canvas
    with patch.object(canvas, "_render", wraps=canvas._render) as render:
        graph.set_data(data)
        canvas.grab()
        canvas.grab()
        assert render.call_count == 1
        assert len(canvas._hits) == MAX_EVALUATION_POINTS
        selected = history.points[0]
        graph.set_selection(selected)
        canvas.grab()
        assert render.call_count == 1
        graph.set_data(replace(data, perspective=WinRatePerspective.OWN))
        canvas.grab()
        canvas.grab()
        assert render.call_count == 2
        assert "後手AI自身の勝率 53.2%" in graph.details.text()
        assert canvas.selected_point is selected
    store.undo(1, 5)
    assert [p.ply for p in store.win_rate_history().points] == [3, 4]
    store.reset(2)
    assert not store.win_rate_history().points
    graph.close()
    print(json.dumps({"retention": MAX_EVALUATION_POINTS, "first_retained_root": 3, "evicted_through": 2,
                      "cache_renders": 2, "selected_root": 3, "undo_remaining": [3, 4],
                      "phase_boundary_cut": True, "reset_points": 0}))


if __name__ == "__main__":
    main()
