from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from source.kifu import ki2_writer as writer
from source.kifu.file_identity import FileVersion, inspect_target, matches_digest
from source.kifu.ki2_diagnostics import Ki2SaveError, Ki2SaveErrorKind
from source.kifu.ki2_reader import load_ki2
from test_ki2_reader import standard_document


class KifuOverwriteTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.original = self.root / "source.KI2"
        self.original.write_bytes(standard_document().encode("cp932"))
        self.source = load_ki2(self.original)

    def assert_save_error(self, plan, kind, **kwargs):
        with self.assertRaises(Ki2SaveError) as caught:
            writer.save_ki2(plan, **kwargs)
        self.assertEqual(caught.exception.kind, kind)
        self.assertEqual(list(self.root.glob(".roku-ki2-*")), [])

    def approve_target(self, target):
        return writer.Ki2SavePlan(self.source, target, overwrite=True, overwrite_target=inspect_target(target))

    def test_verified_source_overwrite_and_new_provenance(self):
        plan = self.approve_target(self.original)
        self.assertEqual(self.source.file_source.version, plan.overwrite_target.version)
        self.assertTrue(matches_digest(self.original, plan.overwrite_target.version, self.source.file_source.digest))
        result = writer.save_ki2(plan)
        again = load_ki2(result.destination)
        self.assertEqual(again.record.moves, self.source.record.moves)
        self.assertNotEqual(again.file_source.digest, self.source.file_source.digest)
        self.assert_save_error(self.approve_target(self.original), Ki2SaveErrorKind.SOURCE_CHANGED)

    @unittest.skipUnless(os.name == "nt", "Windows ctime semantics")
    def test_handle_and_path_ctime_difference_keeps_same_windows_version(self):
        fields = dict(st_dev=1, st_ino=2, st_size=256, st_mtime_ns=10)
        handle = SimpleNamespace(**fields, st_ctime_ns=10)
        path = SimpleNamespace(**fields, st_ctime_ns=5)
        self.assertEqual(FileVersion.from_stat(handle), FileVersion.from_stat(path))
        path.st_mtime_ns = 11
        self.assertNotEqual(FileVersion.from_stat(handle), FileVersion.from_stat(path))

    def test_source_modified_with_before_save_approval_refused(self):
        self.original.write_bytes(standard_document(moves="▲６四歩").encode("cp932"))
        changed = self.original.read_bytes()
        self.assert_save_error(self.approve_target(self.original), Ki2SaveErrorKind.SOURCE_CHANGED)
        self.assertEqual(self.original.read_bytes(), changed)

    def test_missing_or_wrong_read_digest_refuses_source_overwrite(self):
        for digest in (None, b"not-current"):
            with self.subTest(digest=digest):
                source = replace(self.source, file_source=replace(self.source.file_source, digest=digest))
                plan = replace(self.approve_target(self.original), source=source)
                before = self.original.read_bytes()
                self.assert_save_error(plan, Ki2SaveErrorKind.SOURCE_CHANGED)
                self.assertEqual(self.original.read_bytes(), before)

    def test_source_hardlink_and_windows_case_are_identified(self):
        alias = self.root / "alias.ki2"
        os.link(self.original, alias)
        self.assertTrue(writer.is_same_source(self.source.file_source, alias))
        if os.name == "nt":
            self.assertTrue(writer.is_same_source(self.source.file_source, self.root / "SOURCE.ki2"))
        alias.write_bytes(b"externally edited")
        self.assert_save_error(self.approve_target(alias), Ki2SaveErrorKind.SOURCE_CHANGED)
        self.assertEqual(self.original.read_bytes(), b"externally edited")

    def test_approval_rechecked_after_render_for_change_replacement_and_disappearance(self):
        target = self.root / "destination.ki2"
        replacement = self.root / "replacement"
        for operation in ("edit", "replace", "delete"):
            with self.subTest(operation=operation):
                target.write_bytes(b"before")
                plan = self.approve_target(target)
                original_render = writer.render_ki2

                def render(*args, **kwargs):
                    data = original_render(*args, **kwargs)
                    if operation == "edit":
                        target.write_bytes(b"externally edited")
                    elif operation == "replace":
                        replacement.write_bytes(b"replacement")
                        replacement.replace(target)
                    else:
                        target.unlink()
                    return data

                with patch.object(writer, "render_ki2", new=render):
                    self.assert_save_error(plan, Ki2SaveErrorKind.DESTINATION_CHANGED)
                expected = {"edit": b"externally edited", "replace": b"replacement", "delete": None}[operation]
                self.assertEqual(target.read_bytes() if target.exists() else None, expected)

    def test_new_target_collision_preserves_competing_file(self):
        target = self.root / "competing.ki2"
        plan = writer.Ki2SavePlan(self.source, target)
        fsync = os.fsync

        def sync(fd):
            fsync(fd)
            target.write_bytes(b"created by another writer")

        with patch.object(writer.os, "fsync", new=sync):
            self.assert_save_error(plan, Ki2SaveErrorKind.FILE_EXISTS)
        self.assertEqual(target.read_bytes(), b"created by another writer")

    def test_write_or_publish_error_preserves_existing_and_cleans_up(self):
        target = self.root / "locked.ki2"
        target.write_bytes(b"old")
        plan = self.approve_target(target)
        for method, kind in (("fsync", Ki2SaveErrorKind.WRITE), ("replace", Ki2SaveErrorKind.PUBLISH)):
            with self.subTest(method=method), patch.object(writer.os, method, side_effect=PermissionError("in use")):
                self.assert_save_error(plan, kind)
                self.assertEqual(target.read_bytes(), b"old")

    def test_cancellation_after_fsync_preserves_old_and_after_replace_reports_success(self):
        target = self.root / "boundary.ki2"
        target.write_bytes(b"old")
        plan = self.approve_target(target)
        cancel = Event()
        real_fsync, real_replace = os.fsync, os.replace

        def sync(fd):
            real_fsync(fd)
            cancel.set()

        with patch.object(writer.os, "fsync", new=sync):
            self.assert_save_error(plan, Ki2SaveErrorKind.CANCELLED, cancelled=cancel.is_set)
        self.assertEqual(target.read_bytes(), b"old")

        def publish(src, dst):
            real_replace(src, dst)
            cancel.set()

        cancel.clear()
        with patch.object(writer.os, "replace", new=publish):
            result = writer.save_ki2(plan, cancelled=cancel.is_set)
        self.assertTrue(cancel.is_set())
        self.assertEqual(load_ki2(result.destination).record.moves, self.source.record.moves)
        self.assertEqual(list(self.root.glob(".roku-ki2-*")), [])
