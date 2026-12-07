from __future__ import annotations

from enum import Enum
from collections.abc import Callable
from dataclasses import dataclass

from source.core.move import Move
from source.core.position import Position
from source.controller.match_clock import MatchClock


class GameState(Enum):
    PREPARING = "preparing"
    READY = "ready"
    WAIT_HUMAN = "wait_human"
    WAIT_AI = "wait_ai"
    ENDED = "ended"


@dataclass(frozen=True)
class SearchRequest:
    match_id: int
    search_id: int
    side: str


class MatchController:
    def __init__(
        self,
        on_position_changed: Callable[[Position], None] | None = None,
        on_move_played: Callable[[str, Move], None] | None = None,
        on_status_changed: Callable[[str], None] | None = None,
        on_game_over: Callable[[str | None], None] | None = None,
    ) -> None:
        self.position = Position()
        self.state = GameState.READY

        self.black_player = None
        self.white_player = None

        self.on_position_changed = on_position_changed
        self.on_move_played = on_move_played
        self.on_status_changed = on_status_changed
        self.on_game_over = on_game_over
        self.match_clock: MatchClock | None = None
        self._match_id = 0
        self._search_id = 0
        self._active_search: SearchRequest | None = None
        self._clock_history: list[dict[str, int] | None] = []

    def setup_players(self, black_player, white_player) -> None:
        self._active_search = None
        self.black_player = black_player
        self.white_player = white_player

        self.black_player.set_match_controller(self)
        self.white_player.set_match_controller(self)

    def new_game(self, position: Position | None = None, *, defer_start: bool = False) -> None:
        self._match_id += 1
        self._active_search = None
        if self.match_clock is not None:
            self.match_clock.stop_current_turn()
        self.position = position if position is not None else Position()
        self._clock_history.clear()
        self.state = GameState.PREPARING if defer_start else GameState.READY
        self._notify_position()
        if not defer_start:
            self._set_status("新規対局を開始しました。")
            self.start_current_turn()

    def complete_preparation(self) -> None:
        if self.state == GameState.PREPARING:
            self.state = GameState.READY
            self.start_current_turn()

    def interrupt(self, message: str) -> None:
        self._end_game(None, message)

    def engine_failed(self, side: str, message: str) -> None:
        if not self.is_ended() and not self.check_timeout():
            self._end_game(None, f"{self._side_label(side)} AIエラー: {message}")

    def current_side(self) -> str:
        return self.position.get_side_to_move()

    def current_player(self):
        return self.black_player if self.current_side() == "black" else self.white_player

    def start_current_turn(self) -> None:
        if self.state != GameState.READY:
            return

        if self.position.is_game_over():
            self._finish_game()
            return

        player = self.current_player()
        if player is None:
            self._set_status("プレイヤーが設定されていません。")
            return

        side = self.position.get_side_to_move()

        if self.match_clock is not None:
            self.match_clock.start_turn(side)

        if player.is_human:
            self.state = GameState.WAIT_HUMAN
            player.start_turn(self.position)
        else:
            self.state = GameState.WAIT_AI
            self._search_id += 1
            request = SearchRequest(self._match_id, self._search_id, side)
            self._active_search = request
            self._set_status(f"{self._side_label(side)} AIの手番です。")
            player.start_turn(request)

    def is_current_search(self, request: SearchRequest) -> bool:
        return (
            self.state == GameState.WAIT_AI
            and self._active_search == request
            and self.current_side() == request.side
        )

    def submit_move(self, move: Move) -> bool:
        if self.state != GameState.WAIT_HUMAN:
            return False
        return self._apply_move(move)

    def submit_ai_move(self, request: SearchRequest, move: Move) -> bool:
        if not self.is_current_search(request):
            return False

        return self._apply_move(move)

    def submit_ai_error(self, request: SearchRequest, message: str) -> bool:
        if not self.is_current_search(request) or self.check_timeout():
            return False

        self._end_game(None, f"{self._side_label(request.side)} AIエラー: {message}")
        return True

    def _apply_move(self, move: Move) -> bool:
        if self.check_timeout():
            return False

        moving_side = self.current_side()

        if not self.position.do_move(move):
            if self._active_search is not None:
                self.submit_ai_error(self._active_search, "不正な手です。")
            else:
                self._set_status("不正な手です。")
            return False

        self._active_search = None
        clock_snapshot = None
        clock_result = None
        if self.match_clock is not None:
            clock_snapshot = self.match_clock.snapshot_remaining()
            clock_result = self.match_clock.finish_turn(moving_side)

        if clock_result is not None and clock_result.timed_out:
            # 合法手判定中に期限を迎えた場合も、着手を確定しない。
            self.position.undo_move()
            self._finish_timeout(moving_side)
            return False

        self._clock_history.append(clock_snapshot)
        if self.on_move_played is not None:
            self.on_move_played(moving_side, move)

        self._notify_position()

        next_side = self.current_side()

        if self.position.is_checkmate(next_side):
            self._finish_game()
            return True

        self.state = GameState.READY
        self.start_current_turn()
        return True
    
    def _side_label(self, side: str) -> str:
        return "先手" if side == "black" else "後手"
        
    def undo_move(self) -> bool:
        return self.undo_moves(1) > 0


    def undo_moves(self, count: int, *, defer_start: bool = False) -> int:
        if self.state == GameState.PREPARING:
            return 0

        if self.state == GameState.WAIT_AI:
            self._set_status("AI思考中は待ったできません。")
            return 0

        if count <= 0:
            return 0

        undone_count = 0
        was_ended = self.is_ended()
        oldest_snapshot = None

        for _ in range(count):
            if not self.position.undo_move():
                break

            undone_count += 1
            if self._clock_history:
                clock_snapshot = self._clock_history.pop()
                if clock_snapshot is not None:
                    oldest_snapshot = clock_snapshot

        if undone_count <= 0:
            self._set_status("これ以上戻せません。")
            return 0

        self._active_search = None
        if self.match_clock is not None:
            if oldest_snapshot is None:
                self.match_clock.stop_current_turn()
            else:
                self.match_clock.restore_remaining(oldest_snapshot)
        if was_ended:
            self._match_id += 1
        self.state = GameState.PREPARING if defer_start else GameState.READY

        self._notify_position()

        if undone_count == 1:
            self._set_status("1手戻しました。")
        else:
            self._set_status(f"{undone_count}手戻しました。")

        if not defer_start:
            self.start_current_turn()
        return undone_count

    def get_position_command(self) -> str:
        history = self.position.get_move_history()
        if not history:
            return "position startpos"

        moves = " ".join(move.to_usi() for move in history)
        return f"position startpos moves {moves}"

    def _finish_game(self) -> None:
        result = self.position.get_game_result()

        if result == "black":
            message = "先手の勝ちです。"
        elif result == "white":
            message = "後手の勝ちです。"
        elif result == "draw":
            message = "引き分けです。"
        else:
            message = "対局終了です。"

        self._end_game(result, message)

    def _end_game(self, result: str | None, message: str) -> None:
        if self.is_ended():
            return

        self._active_search = None
        self.state = GameState.ENDED
        if self.match_clock is not None:
            self.match_clock.stop_current_turn()
        self._set_status(message)

        if self.on_game_over is not None:
            self.on_game_over(result)

    def _notify_position(self) -> None:
        if self.on_position_changed is not None:
            self.on_position_changed(self.position)

    def _set_status(self, text: str) -> None:
        if self.on_status_changed is not None:
            self.on_status_changed(text)

    def set_match_clock(self, match_clock: MatchClock | None) -> None:
        self.match_clock = match_clock

    def is_ended(self) -> bool:
        return self.state == GameState.ENDED

    def check_timeout(self) -> bool:
        if self.state not in (GameState.WAIT_HUMAN, GameState.WAIT_AI) or self.match_clock is None:
            return False

        if not self.match_clock.is_current_turn_timeout():
            return False

        self._finish_timeout(self.match_clock.current_side or self.current_side())
        return True

    def _finish_timeout(self, loser: str) -> None:
        if self.match_clock is not None:
            self.match_clock.mark_timeout(loser)
        winner = "white" if loser == "black" else "black"
        self._end_game(
            winner,
            f"{self._side_label(loser)} 時間切れ。"
            f"{self._side_label(winner)} の勝ちです。",
        )
