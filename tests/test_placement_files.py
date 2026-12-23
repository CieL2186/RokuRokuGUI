from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from source.core.move import Move
from source.engine.search_limits import SearchMode, SearchSettings
from source.kifu.ki2_diagnostics import Ki2ReadCancelled, Ki2ReadError, Ki2SaveError, Ki2SaveErrorKind
from source.kifu.ki2_metadata import ResaveRestriction, metadata_payload
from source.kifu.ki2_reader import load_ki2, parse_ki2
from source.kifu.ki2_writer import (
    PLACEMENT_OMISSION, Ki2OutputFormat, Ki2SavePlan, PlacementOutputFormat, render_ki2, save_ki2, save_ki2_unique,
)
from source.kifu.live_record import CapturedGameRecord, CapturedPlacementRecord
from source.kifu.model import (
    STANDARD_PLACEMENT_ORIGIN, GameRecord, InitialPosition, PlacementHistory, PlacementOnlyRecord,
    PlayerKind, RecordedEndReason, RecordedPhaseSearch, RecordedPlayer, RecordedResult, RecordedSearchPhases,
    RecordMetadata, RecordOutcome, RecordState,
)
from source.kifu.placement_file import (
    MAX_PLACEMENT_FILE_BYTES, encode_placement_file, load_placement_file, parse_placement_file,
)
from test_ki2_reader import metadata, standard_document
from test_placement_record import standard_moves


def battle_capture(moves, *, advance=False):
    placement = PlacementHistory(STANDARD_PLACEMENT_ORIGIN, moves)
    position = placement.to_position()
    initial = InitialPosition.from_state(position.board, position.hands, position.side_to_move)
    battle = (Move("6e", "6d"),) if advance else ()
    for move in battle:
        assert position.do_move(move)
    record = GameRecord(initial, battle, black=RecordedPlayer("先手"), metadata=RecordMetadata(), placement=placement)
    return CapturedGameRecord(record, position.repetition_key(), 1, 1)


def placement_capture(moves, **fields):
    placement = PlacementHistory(STANDARD_PLACEMENT_ORIGIN, moves)
    return CapturedPlacementRecord(PlacementOnlyRecord(placement, **fields), placement.to_position().repetition_key(), 1, 1)


class PlacementFileTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_v2_preserves_battle_body_and_all_major_piece_choices(self):
        for black, white in product("RB", repeat=2):
            with self.subTest(black=black, white=white):
                source = battle_capture(standard_moves(black, white), advance=True)
                enriched = render_ki2(Ki2SavePlan(source, self.root / "enriched.ki2"))
                basic = Ki2SavePlan(source, self.root / "basic.ki2", Ki2OutputFormat.BASIC)
                plain = render_ki2(basic, approval=basic.approve_omissions())
                self.assertEqual(plain.splitlines(), [line for line in enriched.splitlines() if b" v=2 " not in line])
                loaded = parse_ki2(enriched.decode("cp932"))
                self.assertEqual(loaded.metadata_version, 2)
                self.assertEqual(loaded.record, source.record)
                self.assertEqual(loaded.facts.final_position_key, source.position_key)

    def test_v2_same_completed_board_retains_two_different_orders(self):
        moves = standard_moves()
        a = battle_capture(moves)
        b = battle_capture(moves[-2:] + moves[:-2])
        a_bytes = render_ki2(Ki2SavePlan(a, self.root / "a.ki2"))
        b_bytes = render_ki2(Ki2SavePlan(b, self.root / "b.ki2"))
        self.assertNotEqual(a_bytes, b_bytes)
        first, second = (parse_ki2(data.decode("cp932")).record for data in (a_bytes, b_bytes))
        self.assertEqual(first.initial_position, second.initial_position)
        self.assertEqual(first.placement, a.record.placement)
        self.assertEqual(second.placement, b.record.placement)

    def test_phase_search_roundtrips_ki2_v1_v2_and_rrkifu_without_inventing_common_settings(self):
        source = battle_capture(standard_moves(), advance=True)
        phase_search = RecordedPhaseSearch(
            black=RecordedSearchPhases(SearchSettings(SearchMode.NODES, 12000), SearchSettings(SearchMode.DEPTH, 4)),
            white=RecordedSearchPhases(SearchSettings(SearchMode.MOVETIME, 200), SearchSettings(SearchMode.CLOCK)),
            preset_id="test-preset", prescribed_opening=PlacementHistory(STANDARD_PLACEMENT_ORIGIN, standard_moves()[:4]),
        )
        players = {"black": RecordedPlayer(kind=PlayerKind.AI), "white": RecordedPlayer(kind=PlayerKind.AI)}
        record = replace(source.record, **players, metadata=RecordMetadata(phase_search=phase_search))
        self.assertNotEqual(phase_search.black, phase_search.white)
        for version in (1, 2):
            with self.subTest(version=version):
                expected = replace(record, placement=None) if version == 1 else record
                wrapped = replace(source, record=expected)
                enriched = Ki2SavePlan(wrapped, self.root / "enriched.ki2")
                loaded = parse_ki2(render_ki2(enriched).decode("cp932"))
                self.assertEqual(loaded.metadata_version, version)
                self.assertEqual(loaded.record, expected)
                basic = Ki2SavePlan(wrapped, self.root / "basic.ki2", Ki2OutputFormat.BASIC)
                self.assertTrue(basic.requires_new_destination)
                self.assertIn(PLACEMENT_OMISSION, basic.omissions)
                self.assertIn("players.black.search", basic.omissions)
                self.assertIn("players.white.search", basic.omissions)
                plain = parse_ki2(render_ki2(basic, approval=basic.approve_omissions()).decode("cp932"))
                self.assertIsNone(plain.record.metadata)
                self.assertIsNone(plain.record.black.search)
                self.assertIsNone(plain.record.white.search)
                self.assertEqual(plain.record.moves, expected.moves)

        partial = placement_capture(standard_moves()[:2], **players, metadata=record.metadata)
        data = encode_placement_file(partial.record)
        self.assertEqual(json.loads(data)["version"], 2)
        loaded = parse_placement_file(data)
        self.assertEqual(loaded.record, partial.record)
        self.assertEqual(loaded.position_key, partial.position_key)
        self.assertEqual(parse_placement_file(encode_placement_file(loaded.record)).record, loaded.record)

    def test_phase_search_rejects_conflicts_and_preserves_unknown_sibling_extras(self):
        source = battle_capture(standard_moves())
        seat = RecordedSearchPhases(SearchSettings(SearchMode.NODES, 12_000), SearchSettings(SearchMode.NODES, 50_000))
        phase_search = RecordedPhaseSearch(black=seat, prescribed_opening=PlacementHistory(
            STANDARD_PLACEMENT_ORIGIN, standard_moves()[:4],
        ))
        record = replace(source.record, black=RecordedPlayer(kind=PlayerKind.AI),
                         metadata=RecordMetadata(phase_search=phase_search))
        good = render_ki2(Ki2SavePlan(replace(source, record=record), self.root / "game.ki2")).decode("cp932")
        original = next(line for line in good.splitlines() if "v=2 scope=annotations" in line)
        for wrong in ("modes", "legacy", "prefix"):
            payload = metadata_payload(record)
            extra = payload["extras"]["phase_search"]
            if wrong == "modes":
                del extra["black"]["match"]
            elif wrong == "legacy":
                payload["players"]["black"]["search"] = {"mode": "nodes", "value": 12_000}
            else:
                prefix = extra["prescribed_opening"]["placements"]
                prefix[:4] = prefix[2:4] + prefix[:2]
            with self.subTest(wrong=wrong), self.assertRaises(Ki2ReadError):
                parse_ki2(good.replace(original, metadata(payload, version=2)))

        payload = metadata_payload(record)
        payload["extras"]["future"] = {"note": "保持"}
        line = metadata(payload, version=2)
        loaded = parse_ki2(good.replace(original, line))
        self.assertEqual(loaded.record.metadata.phase_search, phase_search)
        self.assertEqual(loaded.metadata_source.text, line)
        self.assertEqual(loaded.resave_restrictions, (ResaveRestriction.UNKNOWN_METADATA_EXTRAS,))

    def test_v2_refuses_placement_contradictions_noncanonical_payload_and_limits(self):
        source = battle_capture(standard_moves())
        good = render_ki2(Ki2SavePlan(source, self.root / "source.ki2")).decode("cp932")
        line = next(line for line in good.splitlines() if "v=2 scope=annotations" in line)
        for value, expected in (
            (metadata_payload(battle_capture(standard_moves("R", "B")).record), "position"),
            ({"plies": 0}, "metadata"),
            ({"plies": 0, "extras": {"placement_record": {"origin_id": "future", "placements": []}}}, "metadata"),
            ({"plies": 0, "extras": {"placement_record": {"moves": []}}}, "unsupported_metadata_field"),
            ({"plies": 0, "extras": {"note": "x" * (16 * 1024)}}, "metadata_size"),
        ):
            with self.subTest(expected=expected), self.assertRaises(Ki2ReadError) as caught:
                parse_ki2(good.replace(line, metadata(value, version=2)))
            self.assertEqual(caught.exception.kind.value, expected)
        with self.assertRaises(Ki2ReadError):
            parse_ki2(good.replace("先手番", "後手番"))
        with self.assertRaises(Ki2ReadError):
            parse_ki2(good.replace("*成り段=2", "*成り段=3"))

    def test_v2_unknown_documentary_extras_preserve_raw_line_and_restrict_copy(self):
        source = battle_capture(standard_moves())
        good = render_ki2(Ki2SavePlan(source, self.root / "source.ki2")).decode("cp932")
        old_line = next(line for line in good.splitlines() if "v=2 scope=annotations" in line)
        data = metadata_payload(source.record)
        data["extras"]["note"] = {"amount": 1}
        new_line = metadata(data, version=2)
        path = self.root / "source.ki2"
        path.write_bytes((good.replace(old_line, new_line) + "# 注釈\r\n").encode("cp932"))
        loaded = load_ki2(path)
        self.assertEqual(loaded.record.placement, source.record.placement)
        self.assertEqual(loaded.metadata_source.text, new_line)
        self.assertEqual(loaded.resave_restrictions, (ResaveRestriction.UNKNOWN_METADATA_EXTRAS,))
        basic = Ki2SavePlan(loaded, self.root / "copy.ki2", Ki2OutputFormat.BASIC)
        save_ki2(basic, approval=basic.approve_omissions())
        self.assertEqual(load_ki2(basic.destination).annotations[0].text, "# 注釈")

    def test_basic_export_is_approved_for_exact_plan_and_can_only_create_new_file(self):
        full = Ki2SavePlan(battle_capture(standard_moves()), self.root / "source.ki2")
        save_ki2(full)
        original = full.destination.read_bytes()
        source = load_ki2(full.destination)
        copy = Ki2SavePlan(source, self.root / "copy.ki2", Ki2OutputFormat.BASIC)
        self.assertIn(PLACEMENT_OMISSION, copy.omissions)
        same = Ki2SavePlan(source, full.destination, Ki2OutputFormat.BASIC, overwrite=True)
        for plan, approval in ((copy, None), (same, same.approve_omissions()),
                               (Ki2SavePlan(source, self.root / "other.ki2", Ki2OutputFormat.BASIC),
                                copy.approve_omissions())):
            with self.assertRaises(Ki2SaveError):
                save_ki2(plan, approval=approval)
        save_ki2(copy, approval=copy.approve_omissions())
        self.assertIsNone(load_ki2(copy.destination).record.placement)
        self.assertEqual(full.destination.read_bytes(), original)

    def test_rrkifu_roundtrip_all_boundaries_unicode_and_metadata(self):
        dt = datetime(2026, 12, 17, 4, 5, 6, 123456, timezone(timedelta(hours=9)))
        for count in range(12):
            with self.subTest(count=count):
                capture = placement_capture(
                    standard_moves("B", "R")[:count], black=RecordedPlayer("先手🙂"),
                    started_at=dt if count else None, metadata=RecordMetadata() if count else None,
                    result=RecordedResult(RecordState.INTERRUPTED, reason=RecordedEndReason.INTERRUPTED)
                    if count else RecordedResult(),
                )
                plan = Ki2SavePlan(capture, self.root / f"{count}.RRKIFU", PlacementOutputFormat.JSON)
                save_ki2(plan)
                loaded = load_placement_file(plan.destination)
                self.assertEqual(loaded.record, capture.record)
                self.assertEqual(loaded.position_key, capture.position_key)
                self.assertIn("🙂".encode(), plan.destination.read_bytes())
                root = json.loads(plan.destination.read_bytes())
                self.assertFalse({"initial_position", "moves", "plies"} & root.keys())
                if not count:
                    self.assertNotIn("started_at", root)
                    self.assertNotIn("outcome", root["result"])
                    self.assertNotIn("reason", root["result"])

    def test_rrkifu_rejects_invalid_encoding_keys_types_rules_and_scope(self):
        source = placement_capture(standard_moves()[:2]).record
        good = encode_placement_file(source)
        invalid_objects = (
            {"version": True}, {"version": 99}, {"format": "other"}, {"moves": []}, {"started_at": "2026-12-17"},
            {"result": {"state": "finished", "outcome": "black", "reason": "checkmate"}},
            {"players": {"black": {"name": 32}, "white": {}}},
            {"placement_record": {"origin_id": STANDARD_PLACEMENT_ORIGIN, "placements": [["white", "K", "1f"]]}},
            {"placement_record": {"origin_id": STANDARD_PLACEMENT_ORIGIN, "placements": [[1, "K", "1f"]]}},
            {"placement_record": metadata_payload(battle_capture(standard_moves()).record)["extras"]["placement_record"]},
            {"metadata": {"clock_settings": {"mode": "main_time", "lose_on_time": 0}}},
            {"metadata": {"clock_snapshot": {"kind": "save", "unknown": True}}},
        )
        for fields in invalid_objects:
            with self.subTest(fields=fields), self.assertRaises(Ki2ReadError):
                parse_placement_file(json.dumps(json.loads(good) | fields).encode())
        for data in (
            b"\xef\xbb\xbf" + good, b"\xff" + good,
            good.replace(b'"version": 1', b'"version": 1, "version": 1'),
            good.replace(b'"black": {}', b'"black": {"name": "\\ud800"}'),
            good.replace(b'"black": {}', b'"black": {"name": Infinity}'),
            good + b"x" * MAX_PLACEMENT_FILE_BYTES,
            b"[" * 9 + b"]" * 9,
        ):
            with self.subTest(data=data[:32]), self.assertRaises(Ki2ReadError):
                parse_placement_file(data)
        with self.assertRaises(Ki2ReadCancelled):
            parse_placement_file(good, cancelled=lambda: True)

    def test_rrkifu_charges_size_limit_and_never_falls_back_to_basic(self):
        source = placement_capture((), black=RecordedPlayer("x" * MAX_PLACEMENT_FILE_BYTES))
        plan = Ki2SavePlan(source, self.root / "large.rrkifu", PlacementOutputFormat.JSON)
        with self.assertRaises(Ki2SaveError) as caught:
            save_ki2(plan)
        self.assertIs(caught.exception.kind, Ki2SaveErrorKind.LIMIT)
        self.assertFalse(caught.exception.diagnostic.basic_available)
        self.assertFalse(plan.destination.exists())
        for fmt in Ki2OutputFormat:
            with self.assertRaises(Ki2SaveError):
                Ki2SavePlan(source, self.root / "unwanted.ki2", fmt)

    def test_rrkifu_collision_cancel_and_captured_position_mismatch(self):
        source = placement_capture(standard_moves()[:1])
        first, second = self.root / "existing.rrkifu", self.root / "new.rrkifu"
        first.write_bytes(b"original")
        result = save_ki2_unique(source, (first, second), PlacementOutputFormat.JSON, approved_omissions=())
        self.assertEqual(result.destination, second)
        self.assertEqual(first.read_bytes(), b"original")
        for capture, cancelled, kind in (
            (source, lambda: True, Ki2SaveErrorKind.CANCELLED),
            (replace(source, position_key=placement_capture(()).position_key), None, Ki2SaveErrorKind.FINAL_POSITION),
        ):
            plan = Ki2SavePlan(capture, self.root / "reject.rrkifu", PlacementOutputFormat.JSON)
            with self.assertRaises(Ki2SaveError) as caught:
                save_ki2(plan, cancelled=cancelled)
            self.assertIs(caught.exception.kind, kind)
            self.assertFalse(plan.destination.exists())
        self.assertFalse(list(self.root.glob("*.tmp")))
