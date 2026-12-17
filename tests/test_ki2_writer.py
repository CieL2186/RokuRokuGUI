from dataclasses import replace
from datetime import datetime, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from source.core.move import Move
from source.kifu import ki2_writer as writer
from source.kifu.ki2_diagnostics import Ki2AnnotationSection, Ki2SaveError, Ki2SaveErrorKind as Error
from source.kifu.ki2_metadata import MAX_METADATA_BYTES, format_metadata
from source.kifu.ki2_reader import load_ki2, parse_ki2
from source.kifu.ki2_syntax import MAX_FILE_BYTES, MAX_PLIES
from source.kifu.ki2_writer import Ki2OutputFormat as Format, Ki2SavePlan, render_ki2, save_ki2
from source.kifu.live_record import CapturedGameRecord
from source.kifu.model import EngineIdentity, RecordedResult, RecordOutcome, RecordState
from source.kifu.notation import Ki2AmbiguousMoveError
from test_ki2_reader import artificial_document, cycle_document, metadata, standard_document


class Ki2WriterTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.destination = self.directory / "output.KI2"

    def from_file(self, text):
        source = self.directory / "source.ki2"
        source.write_bytes(text.encode("cp932"))
        return source, load_ki2(source)

    def plan(self, source=None, style=Format.ENRICHED, overwrite=False):
        if source is None:
            source = parse_ki2(standard_document())
        return Ki2SavePlan(source, self.destination, style, overwrite)

    def assert_error(self, kind, operation, *args, **kwargs):
        with self.assertRaises(Ki2SaveError) as caught:
            operation(*args, **kwargs)
        self.assertEqual(caught.exception.kind, kind)
        return caught.exception.diagnostic

    def test_both_formats_keep_initial_promoted_pieces_and_hands_and_white_starts(self):
        text = artificial_document({"4d": "+S", "5c": "+b"}, side="white",
                                   hand={"P": 2}, moves="△２二歩", result="まで1手で後手の勝ち")
        loaded = parse_ki2(text)
        expected = loaded.record.initial_position.to_position(keep_undo=False)
        self.assertTrue(expected.do_move(Move(None, "2b", drop_piece="P")))
        for style in Format:
            with self.subTest(style=style):
                data = render_ki2(self.plan(loaded, style))
                self.assertIn("v馬".encode("cp932"), data)
                self.assertIn(" 全".encode("cp932"), data)
                self.assertIn("後手番\r\n".encode("cp932"), data)
                self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
                reopened = parse_ki2(data.decode("cp932"))
                self.assertEqual(reopened.record.initial_position, loaded.record.initial_position)
                self.assertEqual(reopened.record.moves, (Move(None, "2b", drop_piece="P"),))
                self.assertEqual(reopened.facts.final_position_key, expected.repetition_key())

    def test_empty_names_optional_date_zero_moves_and_all_footers(self):
        expected = ("先手の勝ち", "後手の勝ち", "引き分け", "中断", "勝敗なし", None)
        for footer in expected:
            with self.subTest(footer=footer):
                result = f"まで0手で{footer}" if footer is not None else ""
                source = parse_ki2(standard_document(headers="後手：\n", result=result))
                data = render_ki2(self.plan(source)).decode("cp932")
                self.assertIn("後手：\r\n", data)
                self.assertNotIn("開始日時", data)
                self.assertNotIn("先手：", data)
                self.assertEqual("まで0手" in data, footer is not None)
                self.assertEqual(parse_ki2(data).record.result, source.record.result)
                self.assertIsNone(parse_ki2(data).record.result.reason)

    def test_same_square_and_independent_expected_moves(self):
        text = artificial_document({"2c": "P", "3a": "s"}, moves="▲２二歩不成\t△同　銀")
        source = parse_ki2(text)
        data = render_ki2(self.plan(source)).decode("cp932")
        self.assertIn("▲２二歩 △同　銀", data)
        self.assertEqual(parse_ki2(data).record.moves, (Move("2c", "2b"), Move("3a", "2b")))

    def test_rich_metadata_preserves_empty_zero_false_and_escaped_unicode(self):
        data = {
            "result": {"state": "interrupted", "reason": "interrupted"},
            "players": {"black": {"kind": "human"}, "white": {
                "kind": "ai", "engine": {"name": "", "author": "棋譜😀\n続き", "version": None},
                "search": {"mode": "depth", "value": 6, "response_limit_ms": 60000},
            }},
            "clock_settings": {"mode": "increment", "lose_on_time": False, "main": {"black_ms": 0}},
            "clock_snapshot": {"kind": "end", "committed": {"black_ms": 0, "white_ms": None}},
            "end_settings": {"mutual_entry_enabled": False, "restart_limit": 3},
        }
        source = parse_ki2(standard_document(metadata=metadata(data), result="まで0手で中断"))
        plan = self.plan(source)
        saved = save_ki2(plan)
        actual = saved.destination.read_bytes()
        self.assertEqual(saved.byte_count, len(actual))
        self.assertIn(b'"plies":0', actual)
        self.assertIn(b'"name":""', actual)
        self.assertIn(b'"lose_on_time":false', actual)
        self.assertIn(br"\ud83d\ude00\n", actual)
        self.assertEqual(load_ki2(saved.destination).record, source.record)

    def test_impasse_score_and_adjudication_are_preserved(self):
        data = {"result": {"reason": "repetition", "adjudication": "impasse",
                           "impasse": {"threshold": 15, "black_points": 15, "white_points": 15, "valid": True}}}
        source = parse_ki2(standard_document(metadata=metadata(data), result="まで0手で引き分け"))
        loaded = parse_ki2(render_ki2(self.plan(source)).decode("cp932"))
        self.assertEqual(loaded.record.result, source.record.result)
        self.assertEqual(loaded.facts.impasse_points.black, 15)

    def test_annotations_preserve_raw_text_order_and_move_boundaries_in_both_formats(self):
        start = standard_document(headers="# 初め\n後手：例\n棋戦：例\n先手：\n* 名前の後\n",
                                  metadata=metadata({"plies": 2}))
        text = start + "* 追加情報の後\n▲６四歩\n# 1手の後　\n△１三歩\n* 2手の後\nまで2手で中断\n* 結果後\n"
        source = parse_ki2(text)
        for style in Format:
            with self.subTest(style=style):
                encoded = render_ki2(self.plan(source, style)).decode("cp932")
                actual = parse_ki2(encoded)
                self.assertEqual([a.text for a in actual.annotations], [a.text for a in source.annotations])
                self.assertLess(encoded.index("棋戦：例"), encoded.index("先手：\r\n"))
                self.assertIn("▲６四歩\r\n# 1手の後　\r\n△１三歩", encoded)
                self.assertEqual(
                    [(a.anchor.section, a.anchor.after_ply) for a in actual.annotations[-3:]],
                    [(Ki2AnnotationSection.MOVES, 1), (Ki2AnnotationSection.MOVES, 2),
                     (Ki2AnnotationSection.RESULT, None)],
                )
        rewritten = parse_ki2(render_ki2(self.plan(source)).decode("cp932"))
        self.assertEqual([a.anchor for a in rewritten.annotations], [a.anchor for a in source.annotations])

    def test_omissions_are_bound_to_source_format_and_destination_plan(self):
        source = parse_ki2(standard_document(metadata=metadata({"result": {"state": "in_progress"}})))
        plan = self.plan(source, Format.BASIC)
        self.assertEqual(plan.omissions, ("result.state",))
        self.assert_error(Error.OMISSIONS_UNAPPROVED, save_ki2, plan)
        other = replace(plan, destination=self.directory / "different.ki2")
        self.assert_error(Error.OMISSIONS_UNAPPROVED, save_ki2, other, approval=plan.approve_omissions())
        saved = save_ki2(plan, approval=plan.approve_omissions())
        self.assertEqual(saved.omissions, plan.omissions)
        self.assertEqual(load_ki2(self.destination).record.result.state, RecordState.UNKNOWN)
        self.assert_error(Error.RECORD, self.plan, source.record)

    def test_unknown_version_and_extras_restrict_save_and_require_file_provenance(self):
        for version, data in ((99, {"players": {"note": "future"}}), (1, {"extras": {"note": "future"}})):
            with self.subTest(version=version):
                text = standard_document(metadata=metadata(data, version=version)) + "# keep\n"
                original, source = self.from_file(text)
                self.assert_error(Error.RESAVE_RESTRICTED, save_ki2, self.plan(source))
                self.assert_error(Error.RESAVE_RESTRICTED, save_ki2, self.plan(source, Format.BASIC, overwrite=True))
                from_string = self.plan(parse_ki2(text), Format.BASIC)
                self.assert_error(Error.RESAVE_RESTRICTED, save_ki2, from_string,
                                  approval=from_string.approve_omissions())
                plan = self.plan(source, Format.BASIC)
                self.assert_error(Error.OMISSIONS_UNAPPROVED, save_ki2, plan)
                self.destination.unlink(missing_ok=True)
                saved = save_ki2(plan, approval=plan.approve_omissions())
                self.assertTrue(saved.omissions and saved.source_warnings)
                self.assertEqual(original.read_bytes(), text.encode("cp932"))
                self.assertEqual(load_ki2(self.destination).annotations[0].text, "# keep")

    def test_restricted_basic_refuses_source_case_hardlink_and_existing_file(self):
        path, source = self.from_file(standard_document(metadata=metadata({"extras": {"note": 1}})))
        hardlink = self.directory / "linked.ki2"
        os.link(path, hardlink)
        targets = [path.parent / ".." / path.parent.name / path.name, hardlink]
        if os.name == "nt":
            targets.append(path.with_name("SOURCE.KI2"))
        symlink = self.directory / "symbolic.ki2"
        try:
            symlink.symlink_to(path)
        except OSError:
            pass  # Windows may prohibit creating symbolic links for this user.
        else:
            targets.append(symlink)
        for target in targets:
            with self.subTest(target=target.name):
                plan = Ki2SavePlan(source, target, Format.BASIC)
                self.assert_error(Error.SAME_SOURCE, save_ki2, plan, approval=plan.approve_omissions())
        self.destination.write_bytes(b"unrelated")
        plan = self.plan(source, Format.BASIC)
        self.assert_error(Error.FILE_EXISTS, save_ki2, plan, approval=plan.approve_omissions())
        self.assertEqual(self.destination.read_bytes(), b"unrelated")

    def test_unanchored_annotations_are_reported_before_output(self):
        _, source = self.from_file(standard_document() + "# info\n")
        unanchored = replace(source, annotations=(replace(source.annotations[0], anchor=None),))
        self.assert_error(Error.RESAVE_RESTRICTED, render_ki2, self.plan(unanchored))
        plan = self.plan(unanchored, Format.BASIC)
        self.assertEqual(plan.omissions, (f"annotation:line:{source.annotations[0].location.line}",))
        saved = save_ki2(plan, approval=plan.approve_omissions())
        self.assertFalse(load_ki2(saved.destination).annotations)

    def test_header_values_that_would_change_are_rejected(self):
        record = parse_ki2(standard_document()).record
        key = record.initial_position.to_position().repetition_key()
        bad = (("😀", Error.ENCODE), ("〜", Error.ENCODE), ("−", Error.ENCODE), ("a\n後手：b", Error.HEADER),
               ("a\r", Error.HEADER), ("a\x00b", Error.HEADER), (" a", Error.HEADER), ("b　", Error.HEADER))
        for name, kind in bad:
            with self.subTest(name=name):
                source = CapturedGameRecord(replace(record, black=replace(record.black, name=name)), key, 1, 2)
                error = self.assert_error(kind, render_ki2, self.plan(source))
                self.assertEqual(error.field, "先手")
        for stamp in (datetime(2026, 1, 1, microsecond=1), datetime(2026, 1, 1, tzinfo=timezone.utc)):
            source = CapturedGameRecord(replace(record, started_at=stamp), key, 1, 2)
            self.assertEqual(self.assert_error(Error.HEADER, render_ki2, self.plan(source)).field, "開始日時")

    def test_invalid_replay_final_position_and_result_errors_are_distinct(self):
        source = parse_ki2(standard_document())
        invalid = replace(source, record=replace(source.record, moves=(Move("6e", "6c"),)))
        self.assertEqual(self.assert_error(Error.ILLEGAL_MOVE, render_ki2, self.plan(invalid)).location.ply, 1)
        final_mismatch = replace(source, record=replace(source.record, moves=(Move("6e", "6d"),)))
        self.assert_error(Error.FINAL_POSITION, render_ki2, self.plan(final_mismatch))
        mate = parse_ki2(artificial_document({"2b": "R", "3b": "G", "2c": "G"},
                                            moves="▲１二飛", result="まで1手で先手の勝ち"))
        bad_result = replace(mate.record, result=RecordedResult(RecordState.FINISHED, RecordOutcome.WHITE_WIN))
        self.assert_error(Error.RESULT, render_ki2, self.plan(replace(mate, record=bad_result)))
        with patch.object(writer, "format_move", side_effect=Ki2AmbiguousMoveError("cannot format")):
            self.assert_error(Error.NOTATION, render_ki2, self.plan(mate))

    def test_invalid_metadata_string_rejects_enriched_before_touching_destination(self):
        source = parse_ki2(standard_document())
        record = replace(source.record, black=replace(source.record.black, engine=EngineIdentity(name="\ud800")))
        self.destination.write_bytes(b"existing")
        plan = self.plan(replace(source, record=record), overwrite=True)
        self.assert_error(Error.METADATA, save_ki2, plan)
        self.assertEqual(self.destination.read_bytes(), b"existing")
        self.assertFalse(list(self.directory.glob("*.tmp")))

    def test_size_boundaries_include_crlf_and_metadata_prefix(self):
        base = standard_document().replace("\n", "\r\n")
        text = base + "#" + "a" * (MAX_FILE_BYTES - len(base.encode("cp932")) - 3) + "\r\n"
        source = parse_ki2(text)
        error = self.assert_error(Error.LIMIT, render_ki2, self.plan(source))
        self.assertTrue(error.basic_available)
        self.assertEqual(len(render_ki2(self.plan(source, Format.BASIC))), MAX_FILE_BYTES)
        original = parse_ki2(standard_document())
        def with_name(value):
            record = replace(original.record, black=replace(original.record.black, engine=EngineIdentity(name=value)))
            return replace(original, record=record)
        empty_line_length = len(format_metadata({"plies": 0, "players": {"black": {"engine": {"name": ""}}}}))
        source = with_name("a" * (MAX_METADATA_BYTES - empty_line_length))
        self.assertEqual(len(next(line for line in render_ki2(self.plan(source)).splitlines()
                                  if line.startswith(b"*RokuRokuGUI"))), MAX_METADATA_BYTES)
        source = with_name("a" * (MAX_METADATA_BYTES - empty_line_length + 1))
        error = self.assert_error(Error.LIMIT, render_ki2, self.plan(source))
        self.assertTrue(error.basic_available)
        plan = self.plan(source, Format.BASIC)
        self.assertIn("players.black.engine", plan.omissions)
        save_ki2(plan, approval=plan.approve_omissions())

    def test_move_boundary_and_overflow_for_both_formats(self):
        source = parse_ki2(cycle_document(MAX_PLIES))
        self.assertEqual(parse_ki2(render_ki2(self.plan(source)).decode("cp932")).record.plies, MAX_PLIES)
        over = replace(source, record=replace(source.record, moves=(*source.record.moves, Move("6e", "6d"))))
        for style in Format:
            self.assertEqual(self.assert_error(Error.LIMIT, render_ki2, self.plan(over, style)).field, "plies")

    def test_temporary_file_is_cleaned_and_destination_intact_after_failures(self):
        self.destination.write_bytes(b"original")
        plan = self.plan(overwrite=True)
        for target, error in (("NamedTemporaryFile", Error.TEMP_CREATE), ("os.fsync", Error.WRITE),
                              ("os.replace", Error.PUBLISH)):
            with self.subTest(target=target), patch(f"source.kifu.ki2_writer.{target}", side_effect=PermissionError):
                self.assert_error(error, save_ki2, plan)
                self.assertEqual(self.destination.read_bytes(), b"original")
                self.assertFalse(list(self.directory.glob("*.tmp")))
        factory = writer.NamedTemporaryFile
        for operation in ("write_short", "write", "flush"):
            def fail(*args, **kwargs):
                stream = factory(*args, **kwargs)
                if operation == "write_short":
                    stream.write = lambda data: 1
                else:
                    def failed(*_args):
                        raise OSError("simulated failure")
                    setattr(stream, operation, failed)
                return stream
            with self.subTest(operation=operation), patch.object(writer, "NamedTemporaryFile", side_effect=fail):
                self.assert_error(Error.WRITE, save_ki2, plan)
                self.assertEqual(self.destination.read_bytes(), b"original")
                self.assertFalse(list(self.directory.glob("*.tmp")))

    def test_overwrite_policies_under_race(self):
        plan = self.plan()
        name = "rename" if os.name == "nt" else "link"
        publish = getattr(os, name)
        def racer(temporary, destination):
            self.destination.write_bytes(b"new by another writer")
            publish(temporary, destination)
        with patch.object(os, name, side_effect=racer):
            self.assert_error(Error.FILE_EXISTS, save_ki2, plan)
        self.assertEqual(self.destination.read_bytes(), b"new by another writer")
        self.assertFalse(list(self.directory.glob("*.tmp")))
        save_ki2(replace(plan, overwrite=True))
        self.assertEqual(load_ki2(self.destination).record.plies, 0)

    @unittest.skipUnless(os.name == "nt", "Windows file-sharing behavior")
    def test_windows_open_destination_blocks_replacement(self):
        self.destination.write_bytes(b"locked")
        with self.destination.open("rb") as reader:
            self.assert_error(Error.PUBLISH, save_ki2, self.plan(overwrite=True))
            self.assertEqual(reader.read(), b"locked")
        self.assertEqual(self.destination.read_bytes(), b"locked")
        self.assertFalse(list(self.directory.glob("*.tmp")))

    def test_cancel_before_publish_keeps_original_and_after_publish_is_success(self):
        self.destination.write_bytes(b"original")
        plan = self.plan(overwrite=True)
        self.assert_error(Error.CANCELLED, save_ki2, plan, cancelled=lambda: True)
        self.assert_error(Error.CANCELLED, save_ki2, plan,
                          cancelled=lambda: bool(list(self.directory.glob("*.tmp"))))
        self.assertEqual(self.destination.read_bytes(), b"original")
        self.assertFalse(list(self.directory.glob("*.tmp")))
        self.assertGreater(save_ki2(plan, cancelled=lambda: self.destination.read_bytes() != b"original").byte_count, 0)
        self.assertFalse(list(self.directory.glob("*.tmp")))
