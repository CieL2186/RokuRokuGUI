from collections import Counter
from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from source.controller.match_clock import MatchClock
from source.controller.match_controller import GameState, MatchController
from source.core.move import Move
from source.core.position import Position
from source.kifu.ki2_diagnostics import Ki2AnnotationKind, Ki2ErrorKind, Ki2ReadCancelled, Ki2ReadError
from source.kifu.ki2_metadata import MAX_JSON_DEPTH, MAX_METADATA_BYTES, METADATA_PREFIX, ResaveRestriction
from source.kifu.ki2_reader import load_ki2, parse_ki2
from source.kifu.ki2_syntax import MAX_FILE_BYTES, MAX_PLIES
from source.kifu.model import ClockMode, ClockSampleKind, RecordOutcome, RecordedEndReason, RecordState, SeatTimes


_TITLE = "開始日時：2026/03/05 14:30:00\n先手：先手例\n後手：後手例\n"
_PIECE_NAMES = dict(zip("KRBGSNLP", "玉飛角金銀桂香歩", strict=True))
_PIECE_NAMES.update({"+R": "龍", "+B": "馬", "+S": "全", "+N": "圭", "+L": "杏", "+P": "と"})
_COUNTS = ("", "", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二")


def document(board, hands, *, side="black", moves="", result="", headers=_TITLE, metadata=""):
    rows = []
    for rank, label in zip("abcdef", "一二三四五六", strict=True):
        cells = []
        for file in "654321":
            piece = board.get(file + rank)
            cells.append(" ・" if piece is None else (" " if piece.isupper() else "v") + _PIECE_NAMES[piece.upper()])
        rows.append("|" + "".join(cells) + "|" + label)
    hand = {
        seat: "　".join(_PIECE_NAMES[p] + _COUNTS[n] for p, n in pieces.items()) or "なし"
        for seat, pieces in hands.items()
    }
    turn = "先手番" if side == "black" else "後手番"
    lines = [
        headers.rstrip("\n"), f"後手の持駒：{hand['white']}", "  ６ ５ ４ ３ ２ １",
        "+------------------+", *rows, "+------------------+", f"先手の持駒：{hand['black']}",
        "*成り段=2", turn, metadata, moves, result,
    ]
    return "\n".join(line for line in lines if line) + "\n"


def standard_document(**kwargs):
    board = Position.create_empty_board()
    for file, black, white in zip("654321", "KGSNLR", "kgsnlb", strict=True):
        board.update({file + "a": white, file + "b": "p", file + "e": "P", file + "f": black})
    return document(board, {"black": {}, "white": {}}, **kwargs)


def artificial_document(pieces, *, side="black", reserve="white", hand=None, kings=("6f", "1a"), **kwargs):
    board = {kings[0]: "K", kings[1]: "k"} | pieces
    remaining = Counter(P=12, L=2, N=2, S=2, G=2, B=1, R=1)
    remaining.subtract(piece.upper().removeprefix("+") for piece in board.values())
    hands = {"black": {}, "white": {}}
    hands[side].update(hand or {})
    remaining.subtract(hands[side])
    hands[reserve].update({piece: hands[reserve].get(piece, 0) + n for piece, n in remaining.items() if n > 0})
    return document(board, hands, side=side, **kwargs)


def metadata(data, *, version=1, scope="annotations"):
    return f"{METADATA_PREFIX} v={version} scope={scope} " + json.dumps(data, ensure_ascii=True)


def cycle_document(count):
    # Both kings shuttle after four normal moves from a complete placement.
    board = {
        "6a": "r", "5a": "k", "4a": "g", "3a": "s", "2a": "l", "1a": "n",
        "6b": "p", "5b": "p", "3b": "p", "2b": "p", "4c": "p", "1c": "p",
        "6d": "P", "6e": "K", "5e": "P", "4e": "P", "3e": "P", "2e": "P", "1e": "P",
        "6f": "B", "4f": "G", "3f": "S", "2f": "L", "1f": "N",
    }
    cycle = ("▲５四玉", "△４二玉", "▲６五玉", "△５一玉")
    return document(board, {"black": {}, "white": {}}, moves=" ".join(cycle[i % 4] for i in range(count)))


class Ki2ReaderTest(unittest.TestCase):
    def assert_error(self, text, kind, *, ply=None):
        with self.assertRaises(Ki2ReadError) as raised:
            parse_ki2(text, source_name="人工.KI2")
        error = raised.exception
        self.assertEqual(error.kind, kind)
        self.assertEqual(error.source_name, "人工.KI2")
        if ply is not None:
            self.assertEqual(error.location.ply, ply)
            self.assertIsNotNone(error.location.line)
            self.assertIsNotNone(error.location.column)
            self.assertIsNotNone(error.location.token)
        return error

    def test_file_entry_accepts_cp932_crlf_lf_and_extension_case(self):
        with TemporaryDirectory() as temp:
            for extension, newline in ((".KI2", "\r\n"), (".ki2", "\n"), (".Ki2", "\r\n")):
                path = Path(temp, "人工" + extension)
                path.write_bytes(standard_document(moves="▲６四歩 △１三歩").replace("\n", newline).encode("cp932"))
                with self.subTest(path=path.name):
                    result = load_ki2(path)
                    self.assertEqual(result.record.black.name, "先手例")
                    self.assertEqual(result.record.started_at, datetime(2026, 3, 5, 14, 30))
                    self.assertEqual(result.record.moves, (Move("6e", "6d"), Move("1b", "1c")))

    def test_file_entry_reports_missing_file_and_bad_extension(self):
        with TemporaryDirectory() as temp:
            for name, kind in (("none.ki2", Ki2ErrorKind.IO), ("none.txt", Ki2ErrorKind.EXTENSION),
                               ("bad\0.ki2", Ki2ErrorKind.IO)):
                with self.subTest(name=name), self.assertRaises(Ki2ReadError) as raised:
                    load_ki2(Path(temp, name))
                self.assertEqual(raised.exception.kind, kind)
                self.assertEqual(raised.exception.source_name, name)

    def test_file_entry_reports_decode_position_and_read_failure(self):
        with TemporaryDirectory() as temp:
            path = Path(temp, "bad.ki2")
            data = "開始日時：\r\n先手：".encode("cp932")
            path.write_bytes(data + b"\x81")
            with self.assertRaises(Ki2ReadError) as raised:
                load_ki2(path)
            error = raised.exception
            self.assertEqual((error.kind, error.byte_offset), (Ki2ErrorKind.DECODE, len(data)))
            self.assertEqual((error.location.line, error.location.column), (2, 4))
            with patch.object(Path, "open", side_effect=PermissionError("denied")):
                with self.assertRaises(Ki2ReadError) as raised:
                    load_ki2(path)
                self.assertEqual(raised.exception.kind, Ki2ErrorKind.IO)

    def test_empty_controls_and_non_cp932_direct_input(self):
        for text in ("", "  \n\t　"):
            self.assert_error(text, Ki2ErrorKind.EMPTY)
        for text in ("\r", "\x00", "\x0b", "\x7f", "\x80"):
            self.assert_error(standard_document() + text, Ki2ErrorKind.SYNTAX)
        self.assert_error(standard_document() + "#😀", Ki2ErrorKind.ENCODE)

    def test_file_and_direct_size_boundaries_are_cp932_bytes(self):
        prefix = standard_document() + "# "
        remaining = MAX_FILE_BYTES - len(prefix.encode("cp932"))
        exact = prefix + "あ" * (remaining // 2) + "x" * (remaining % 2)
        with TemporaryDirectory() as temp:
            path = Path(temp, "size.ki2")
            path.write_bytes(exact.encode("cp932"))
            self.assertEqual(load_ki2(path).record.plies, 0)
            self.assertEqual(parse_ki2(exact).record.plies, 0)
            path.write_bytes((exact + "x").encode("cp932"))
            with self.assertRaises(Ki2ReadError) as raised:
                load_ki2(path)
            self.assertEqual(raised.exception.kind, Ki2ErrorKind.FILE_SIZE)
        self.assert_error(exact + "x", Ki2ErrorKind.FILE_SIZE)
        self.assert_error(" " * (MAX_FILE_BYTES + 1), Ki2ErrorKind.FILE_SIZE)

    def test_header_order_comments_and_unrecorded_names(self):
        text = standard_document(headers="後手：\n棋戦：練習\n# 旧注釈")
        lines = text.splitlines()
        turn = lines.pop()
        lines.insert(0, turn)
        loaded = parse_ki2("\n".join(lines) + "\n*終了後の注釈\n*メモ=追加")
        self.assertIsNone(loaded.record.started_at)
        self.assertIsNone(loaded.record.black.name)
        self.assertEqual(loaded.record.white.name, "")
        self.assertEqual([(a.text, a.location.line) for a in loaded.annotations[:2]], [("棋戦：練習", 3), ("# 旧注釈", 4)])
        self.assertEqual([a.text for a in loaded.annotations[-2:]], ["*終了後の注釈", "*メモ=追加"])
        self.assertEqual([a.kind for a in loaded.annotations],
                         [Ki2AnnotationKind.HEADER, Ki2AnnotationKind.COMMENT, Ki2AnnotationKind.COMMENT,
                          Ki2AnnotationKind.COMMENT])
        self.assertTrue(loaded.can_resave)

    def test_missing_and_duplicate_required_headers(self):
        base = standard_document()
        for field in ("先手番\n", "先手の持駒：なし\n", "後手の持駒：なし\n", "*成り段=2\n"):
            with self.subTest(field=field):
                self.assert_error(base.replace(field, ""), Ki2ErrorKind.MISSING_FIELD)
                self.assert_error(base + field, Ki2ErrorKind.DUPLICATE_FIELD)
        self.assert_error(base + "先手：先手例\n", Ki2ErrorKind.DUPLICATE_FIELD)
        self.assert_error(base.replace("2026/03/05", "2026/02/30"), Ki2ErrorKind.SYNTAX)
        self.assert_error(base.replace("*成り段=2", "*成り段=3"), Ki2ErrorKind.POSITION)
        self.assert_error(base.replace("先手番", "別の手番"), Ki2ErrorKind.SYNTAX)

    def test_board_requires_order_all_squares_valid_pieces_and_inventory(self):
        base = standard_document()
        for before, after in (
            ("６ ５", "５ ６"), ("|v玉", "|x玉"), ("|v玉", "| 玉"), ("v玉", "v猫"),
            ("| ・ ・ ・ ・ ・ ・|三\n", ""), ("| ・ ・ ・ ・ ・ ・|三\n", "| ・ ・ ・ ・ ・ ・|三\n" * 2),
            ("| ・ ・ ・ ・ ・ ・|三", "| ・ ・ ・ ・ ・|三"),
            ("| ・ ・ ・ ・ ・ ・|三", "| ・ ・ ・ ・ ・ ・|三\n| ・ ・ ・ ・ ・ ・|三"),
            ("後手の持駒：なし", "後手の持駒：歩二"),
        ):
            with self.subTest(after=after):
                self.assert_error(base.replace(before, after, 1), Ki2ErrorKind.POSITION)
        self.assert_error(base[:base.index("|三") + 2], Ki2ErrorKind.POSITION)

    def test_initial_nonmoving_king_cannot_already_be_in_check(self):
        self.assert_error(artificial_document({"1b": "R"}), Ki2ErrorKind.POSITION)
        allowed = artificial_document({"1b": "R"}, side="white", reserve="black")
        self.assertEqual(parse_ki2(allowed).record.initial_position.side_to_move, "white")

    def test_hands_and_white_starting_move(self):
        text = artificial_document({}, side="white", reserve="black", hand={"P": 2, "B": 1}, moves="△２二角")
        record = parse_ki2(text).record
        self.assertEqual(dict(record.initial_position.white_hand), {"P": 2, "B": 1})
        self.assertEqual(record.moves, (Move(None, "2b", drop_piece="B"),))
        self.assertEqual(parse_ki2(text).facts.final_position_key[-1], "black")
        for invalid in ("歩一 歩一", "歩零", "飛十三", "馬", "玉", "なし 歩", ""):
            with self.subTest(invalid=invalid):
                self.assert_error(text.replace("後手の持駒：歩二　角", "後手の持駒：" + invalid), Ki2ErrorKind.POSITION)

    def test_all_footer_types_and_reason_unknown(self):
        for description, state, outcome in (
            ("先手の勝ち", RecordState.FINISHED, RecordOutcome.BLACK_WIN),
            ("後手の勝ち", RecordState.FINISHED, RecordOutcome.WHITE_WIN),
            ("引き分け", RecordState.FINISHED, RecordOutcome.DRAW),
            ("中断", RecordState.INTERRUPTED, None),
            ("勝敗なし", RecordState.FINISHED, RecordOutcome.NO_OUTCOME),
        ):
            with self.subTest(description=description):
                loaded = parse_ki2(standard_document(result=f"まで0手で{description}").rstrip("\n"))
                self.assertEqual(loaded.record.plies, 0)
                self.assertEqual((loaded.record.result.state, loaded.record.result.outcome), (state, outcome))
                self.assertIsNone(loaded.record.result.reason)
        self.assertEqual(parse_ki2(standard_document()).record.result.state, RecordState.UNKNOWN)

    def test_footer_hand_count_duplicate_and_later_moves_are_rejected(self):
        for text, kind in (
            (standard_document(result="まで1手で先手の勝ち"), Ki2ErrorKind.RESULT),
            (standard_document(result="まで手で引き分け"), Ki2ErrorKind.RESULT),
            (standard_document(result="まで0手で中断\nまで0手で中断"), Ki2ErrorKind.DUPLICATE_FIELD),
            (standard_document(result="まで0手で後手の勝ち\n▲６四歩"), Ki2ErrorKind.RESULT),
        ):
            self.assert_error(text, kind)

    def test_same_whitespace_and_adjacent_markers_and_nonpromotion(self):
        text = artificial_document({"2c": "P", "2b": "p", "3a": "s"}, moves="▲２二歩不成\t△同　銀")
        record = parse_ki2(text).record
        self.assertEqual(record.moves, (Move("2c", "2b"), Move("3a", "2b")))
        self.assertEqual(parse_ki2(text.replace("不成\t△同　", "△同")).record.moves, record.moves)

    def test_direction_and_promotion_can_be_resolved_in_a_document(self):
        text = artificial_document({"3c": "S", "5c": "S"}, moves="▲４二銀右成")
        self.assertEqual(parse_ki2(text).record.moves, (Move("3c", "4b", True),))

    def test_malformed_wrong_side_illegal_and_ambiguous_moves_report_positions(self):
        for token, kind in (
            ("▲同歩", Ki2ErrorKind.SYNTAX),
            ("▲６四歩 余分", Ki2ErrorKind.SYNTAX),
            ("△１三歩", Ki2ErrorKind.TURN),
            ("▲６三歩", Ki2ErrorKind.NO_LEGAL_MOVE),
        ):
            with self.subTest(token=token):
                error = self.assert_error(standard_document(moves="　" + token), kind, ply=1)
                self.assertEqual((error.location.column, error.location.token), (2, token))
        self.assert_error(standard_document(moves="未解釈 ▲６四歩"), Ki2ErrorKind.SYNTAX)
        self.assert_error(artificial_document({"3c": "S", "5c": "S"}, moves="▲４二銀"), Ki2ErrorKind.AMBIGUOUS_MOVE, ply=1)
        self.assert_error(standard_document(moves="▲６四歩 △１"), Ki2ErrorKind.SYNTAX, ply=2)

    def test_checkmate_facts_and_record_reason_are_separate(self):
        pieces = {"2b": "R", "3b": "G", "2c": "G"}
        text = artificial_document(pieces, moves="▲１二飛", result="まで1手で先手の勝ち")
        loaded = parse_ki2(text)
        self.assertEqual(loaded.facts.checkmate_winner, RecordOutcome.BLACK_WIN)
        self.assertIsNone(loaded.record.result.reason)
        no_footer = parse_ki2(artificial_document(pieces, moves="▲１二飛"))
        self.assertEqual(no_footer.record.result.state, RecordState.UNKNOWN)
        self.assertEqual(no_footer.facts.checkmate_winner, RecordOutcome.BLACK_WIN)
        explicit = metadata({"result": {"reason": "checkmate"}})
        self.assertEqual(parse_ki2(artificial_document(
            pieces, moves="▲１二飛", result="まで1手で先手の勝ち", metadata=explicit,
        )).record.result.reason, RecordedEndReason.CHECKMATE)

    def test_move_after_mate_and_contradictory_mate_results(self):
        pieces = {"2b": "R", "3b": "G", "2c": "G"}
        self.assert_error(artificial_document(pieces, moves="▲１二飛 △２一玉"), Ki2ErrorKind.MOVE_AFTER_MATE, ply=2)
        for footer in ("まで1手で後手の勝ち", "まで1手で引き分け", "まで1手で中断", "まで1手で勝敗なし"):
            self.assert_error(artificial_document(pieces, moves="▲１二飛", result=footer), Ki2ErrorKind.RESULT)
        self.assert_error(artificial_document(
            pieces, moves="▲１二飛", metadata=metadata({"result": {"state": "in_progress"}}),
        ), Ki2ErrorKind.RESULT)
        self.assert_error(standard_document(
            result="まで0手で先手の勝ち", metadata=metadata({"result": {"reason": "checkmate"}}),
        ), Ki2ErrorKind.RESULT)

    def test_metadata_loads_typed_fields_and_preserves_false_zero_and_empty(self):
        info = {
            "plies": 0,
            "result": {"state": "interrupted", "reason": "interrupted"},
            "players": {"black": {"kind": "ai", "engine": {"name": "", "version": None},
                                  "search": {"mode": "depth", "value": 6}}, "white": {"kind": "human"}},
            "clock_settings": {"mode": "main_time", "main": {"black_ms": 0}, "lose_on_time": False},
            "clock_snapshot": {"kind": "end", "committed": {"black_ms": 0, "white_ms": None}},
            "end_settings": {"mutual_entry_enabled": False, "repetition_adjudication": "swap"},
        }
        line = metadata(info)
        loaded = parse_ki2(standard_document(result="まで0手で中断", metadata=line))
        self.assertEqual(loaded.metadata_source.text, line)
        self.assertEqual(loaded.metadata_version, 1)
        self.assertTrue(loaded.can_resave)
        self.assertEqual(loaded.record.result.reason, RecordedEndReason.INTERRUPTED)
        self.assertEqual(loaded.record.black.name, "先手例")
        self.assertEqual(loaded.record.black.engine.name, "")
        self.assertIsNone(loaded.record.black.engine.version)
        self.assertEqual(loaded.record.black.search.value, 6)
        self.assertEqual(loaded.record.metadata.clock_settings.mode, ClockMode.MAIN_TIME)
        self.assertIs(loaded.record.metadata.clock_settings.lose_on_time, False)
        self.assertEqual(loaded.record.metadata.clock_snapshot.kind, ClockSampleKind.END)
        self.assertEqual(loaded.record.metadata.clock_snapshot.committed, SeatTimes(0, None))
        self.assertIs(loaded.record.metadata.end_settings.mutual_entry_enabled, False)

    def test_metadata_only_progress_and_escaped_display_text(self):
        info = {"result": {"state": "in_progress"},
                "players": {"black": {"engine": {"name": "名\n続き\u0000"}}},
                "clock_snapshot": {"kind": "save", "visible_side": "black", "visible_remaining_ms": 0}}
        result = parse_ki2(standard_document(metadata=metadata(info)))
        self.assertEqual(result.record.result.state, RecordState.IN_PROGRESS)
        self.assertEqual(result.record.black.engine.name, "名\n続き\u0000")
        self.assertEqual(result.record.metadata.clock_snapshot.visible_remaining_ms, 0)

    def test_metadata_result_conflicts_and_impasse_board_score(self):
        for info in ({"plies": 2}, {"result": {"state": "in_progress"}},
                     {"result": {"state": "finished", "outcome": "white"}}):
            self.assert_error(standard_document(result="まで0手で先手の勝ち", metadata=metadata(info)), Ki2ErrorKind.RESULT)
        for expected, kind in ((15, None), (17, Ki2ErrorKind.RESULT)):
            text = standard_document(result="まで0手で引き分け", metadata=metadata(
                {"result": {"adjudication": "impasse", "impasse": {"black_points": expected}}},
            ))
            if kind is None:
                self.assertEqual(parse_ki2(text).facts.impasse_points.black, 15)
            else:
                self.assert_error(text, kind)

    def test_invalid_metadata_and_duplicates(self):
        for raw in ('{"plies":0,"plies":0}', '{"players":{"black":{"kind":"ai","kind":"ai"}}}',
                    '{"extras":{"f":NaN}}', '{"extras":{"f":1e999}}', '{"result":{',
                    r'{"players":{"black":{"engine":{"name":"\ud800"}}}}',
                    '{"clock_snapshot":{}}', '{"players":{"black":{"search":{}}}}',
                    '{"plies":false}', '{"clock_settings":{"lose_on_time":0}}', '[]'):
            with self.subTest(raw=raw):
                self.assert_error(standard_document(metadata=f"{METADATA_PREFIX} v=1 scope=annotations {raw}"),
                                  Ki2ErrorKind.METADATA)
        line = metadata({})
        self.assert_error(standard_document(metadata=line + "\n" + line), Ki2ErrorKind.DUPLICATE_FIELD)

    def test_unknown_version_and_extras_are_preserved_without_applying_opaque_data(self):
        for version, restriction in ((1, ResaveRestriction.UNKNOWN_METADATA_EXTRAS),
                                      (99, ResaveRestriction.UNKNOWN_METADATA_VERSION)):
            raw = metadata({"plies": 0, "result": {"state": "in_progress"}, "extras": {"未来": [0, False, ""]}},
                           version=version)
            loaded = parse_ki2(standard_document(metadata=raw))
            self.assertFalse(loaded.can_resave)
            self.assertEqual(loaded.metadata_source.text, raw)
            self.assertEqual(loaded.resave_restrictions, (restriction,))
            self.assertEqual(len(loaded.warnings), 1)
            self.assertEqual(loaded.record.result.state, RecordState.IN_PROGRESS if version == 1 else RecordState.UNKNOWN)
            self.assertEqual(loaded.record.metadata is None, version != 1)

    def test_unknown_operations_and_unrecognised_fields_fail_closed(self):
        for raw, kind in (
            (metadata({}, version=3, scope="rules"), Ki2ErrorKind.UNSUPPORTED_DIRECTIVE),
            (METADATA_PREFIX + " v=2 {}", Ki2ErrorKind.METADATA),
            (metadata({"new_field": True}), Ki2ErrorKind.UNSUPPORTED_METADATA_FIELD),
            (metadata({"players": {"black": {"name": "上書き"}}}), Ki2ErrorKind.UNSUPPORTED_METADATA_FIELD),
            (metadata({"extras": {"setup": "alternate"}}, version=3), Ki2ErrorKind.UNSUPPORTED_METADATA_FIELD),
            (metadata({"extras": {"starting_position": "unknown"}}, version=3), Ki2ErrorKind.UNSUPPORTED_METADATA_FIELD),
            ("*RokuRokuGUI.Future v=2", Ki2ErrorKind.UNSUPPORTED_DIRECTIVE),
            ("*盤サイズ=9", Ki2ErrorKind.UNSUPPORTED_DIRECTIVE),
            ("ルール：独自", Ki2ErrorKind.UNSUPPORTED_DIRECTIVE),
            ("先手の持ち駒：歩", Ki2ErrorKind.UNSUPPORTED_DIRECTIVE),
        ):
            with self.subTest(raw=raw):
                self.assert_error(standard_document(metadata=raw), kind)

    def test_metadata_byte_and_depth_limits_include_exterior_before_decoding(self):
        base = f'{METADATA_PREFIX} v=1 scope=annotations {{"extras":{{"note":""}}}}'
        padding = MAX_METADATA_BYTES - len(base.encode("cp932"))
        exact = base.replace('""', '"' + "あ" * (padding // 2) + "x" * (padding % 2) + '"')
        self.assertEqual(len(exact.encode("cp932")), MAX_METADATA_BYTES)
        self.assertFalse(parse_ki2(standard_document(metadata=exact)).can_resave)
        self.assert_error(standard_document(metadata=exact + " "), Ki2ErrorKind.METADATA_SIZE)
        nested = 0
        for _ in range(MAX_JSON_DEPTH - 2):
            nested = [nested]
        self.assertFalse(parse_ki2(standard_document(metadata=metadata({"extras": {"note": nested}}))).can_resave)
        self.assert_error(standard_document(metadata=metadata({"extras": {"note": [nested]}})), Ki2ErrorKind.METADATA_DEPTH)
        self.assertFalse(parse_ki2(standard_document(metadata=metadata(
            {"extras": {"note": '"[' * 100}},
        ))).can_resave)

    def test_move_limit_boundary_and_overflow_are_checked(self):
        text = cycle_document(MAX_PLIES)
        self.assertEqual(parse_ki2(text).record.plies, MAX_PLIES)
        self.assert_error(text + "▲５四玉", Ki2ErrorKind.MOVE_LIMIT, ply=MAX_PLIES + 1)

    def test_cancellation_is_distinct_and_stops_at_next_move_boundary(self):
        text = standard_document(moves="▲６四歩 △１三歩")
        with self.assertRaises(Ki2ReadCancelled):
            parse_ki2(text, cancelled=lambda: True)
        applied = []
        original = Position.do_move

        def observed(position, move):
            accepted = original(position, move)
            applied.append(move)
            return accepted

        with patch.object(Position, "do_move", observed), self.assertRaises(Ki2ReadCancelled) as raised:
            parse_ki2(text, cancelled=lambda: bool(applied))
        self.assertEqual(applied, [Move("6e", "6d")])
        self.assertEqual(raised.exception.location.ply, 2)

    def test_success_failure_and_cancellation_leave_live_match_untouched(self):
        notices = []
        match = MatchController(
            on_position_changed=lambda _: notices.append("position"),
            on_move_played=lambda *_: notices.append("move"),
            on_status_changed=lambda _: notices.append("status"),
            on_game_over=lambda _: notices.append("end"),
        )
        black, white = Mock(), Mock()
        black.is_human = white.is_human = False
        match.setup_players(black, white)
        clock = MatchClock({"time_mode": "main_time", "black_main_time_min": 10, "white_main_time_min": 10})
        match.set_match_clock(clock)
        match.new_game(parse_ki2(standard_document()).record.initial_position.to_position())
        self.assertEqual(match.state, GameState.WAIT_AI)
        before = (
            deepcopy(vars(match.position)), deepcopy(vars(clock)), match._active_search,
            deepcopy(vars(match.repetition_history)), tuple(notices), match.result,
            tuple(black.mock_calls), tuple(white.mock_calls),
        )
        parse_ki2(standard_document(moves="▲６四歩"))
        self.assert_error(standard_document(moves="▲６四歩 △１"), Ki2ErrorKind.SYNTAX)
        with self.assertRaises(Ki2ReadCancelled):
            parse_ki2(standard_document(moves="▲６四歩"), cancelled=lambda: True)
        after = (
            vars(match.position), vars(clock), match._active_search, vars(match.repetition_history),
            tuple(notices), match.result, tuple(black.mock_calls), tuple(white.mock_calls),
        )
        self.assertEqual(before, after)

    def test_undo_policy_survives_copy_reset_and_leaves_default_unchanged(self):
        initial = parse_ki2(standard_document()).record.initial_position
        with patch.object(Position, "_push_undo_state", side_effect=AssertionError("reader retained undo")):
            self.assertEqual(parse_ki2(standard_document(moves="▲６四歩")).record.plies, 1)
        replay = initial.to_position(keep_undo=False)
        self.assertTrue(replay.do_move(Move("6e", "6d")))
        copied = deepcopy(replay)
        self.assertTrue(copied.do_move(Move("1b", "1c")))
        before = deepcopy(vars(copied))
        self.assertFalse(copied.undo_move())
        self.assertEqual(vars(copied), before)
        self.assertEqual(copied._undo_stack, [])
        self.assertEqual(len(copied.move_history), 2)
        copied.new_game()
        self.assertTrue(copied.do_move(Move(None, "6f", drop_piece="K")))
        self.assertFalse(copied.undo_move())
        live = initial.to_position()
        self.assertTrue(live.do_move(Move("6e", "6d")))
        self.assertTrue(live.undo_move())
        self.assertEqual(live.move_history, [])
        with self.assertRaises(FrozenInstanceError):
            parse_ki2(standard_document()).facts.stalemate = True


if __name__ == "__main__":
    unittest.main()
