"""Coordinate manual KI2 requests with the current GUI and a frozen save target."""

from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QSettings, QTimer

from source.gui.kifu_dialogs import KifuDialogs, save_destination, suggested_filename
from source.gui.kifu_save_manager import KifuSaveManager
from source.kifu.file_identity import inspect_target
from source.kifu.ki2_diagnostics import Ki2ReadError, Ki2SaveError, Ki2SaveErrorKind
from source.kifu.ki2_reader import Ki2LoadResult
from source.kifu.ki2_writer import (
    PLACEMENT_OMISSION, Ki2OutputFormat, Ki2SavePlan, Ki2SaveResult, PlacementOutputFormat, SaveFormat, SaveSource,
    is_same_source,
)
from source.kifu.model import PlacementOnlyRecord, RecordState
from source.kifu.placement_file import PlacementLoadResult

if TYPE_CHECKING:
    from source.gui.main_window import MainWindow


_FORMATS = {
    Ki2OutputFormat.ENRICHED: "追加情報付きKI2", Ki2OutputFormat.BASIC: "基本KI2",
    PlacementOutputFormat.JSON: "配置棋譜（.rrkifu）",
}
_STATE = {
    RecordState.UNKNOWN: "結果未記録", RecordState.IN_PROGRESS: "対局途中",
    RecordState.INTERRUPTED: "中断", RecordState.FINISHED: "終局",
}
_OUTCOME = {"black": "先手勝ち", "white": "後手勝ち", "draw": "引き分け", "no_outcome": "勝敗なし"}
_OMISSIONS = {
    PLACEMENT_OMISSION: "配置手順（配置順序・配置前からの局面）",
    "clock_settings": "時計設定", "clock_snapshot": "時計残高", "end_settings": "終局条件",
    "result.state": "対局状態", "result.reason": "終局理由",
    "result.adjudication": "裁定", "result.impasse": "持将棋の採点",
    "metadata:unknown_metadata_version": "未対応バージョンの追加情報",
    "metadata:unknown_metadata_extras": "未解釈の追加情報",
}
_PLAYER_FIELDS = {"kind": "対局者の種類", "engine": "エンジン情報", "search": "探索条件"}


def describe_omissions(fields: tuple[str, ...]) -> str:
    labels = []
    for field in fields:
        parts = field.split(".")
        if len(parts) == 3 and parts[0] == "players":
            seat = "先手" if parts[1] == "black" else "後手"
            labels.append(f"{seat}の{_PLAYER_FIELDS.get(parts[2], parts[2])}")
        elif field.startswith("annotation:line:"):
            labels.append(f"保存先に再配置できない注釈（{field.rsplit(':', 1)[1]}行）")
        else:
            labels.append(_OMISSIONS.get(field, field))
    return "\n".join(f"・{label}" for label in labels)


def diagnostic_detail(error: Exception, path: Path | None = None) -> str:
    diagnostic = error.diagnostic if isinstance(error, Ki2SaveError) else error
    lines = [str(error)]
    if isinstance(error, (Ki2ReadError, Ki2SaveError)):
        lines.append(f"診断：{diagnostic.kind.value}")
        loc = diagnostic.location
        units = (("行", loc.line), ("列", loc.column), ("手目", loc.ply))
        if positions := " ".join(f"{value}{label}" for label, value in units if value is not None):
            lines.append(positions)
        if loc.token:
            lines.append(f"着手：{loc.token}")
        if isinstance(error, Ki2SaveError) and diagnostic.field:
            lines.append(f"項目：{diagnostic.field}")
        if isinstance(error, Ki2ReadError) and error.byte_offset is not None:
            lines.append(f"バイト位置：{error.byte_offset}")
    if path is not None:
        lines.append(f"ファイル：{path}")
    cause = error.__cause__
    if isinstance(cause, OSError):
        lines.append(f"OS：{cause}")
    lines.extend(getattr(error, "__notes__", ()))
    return "\n".join(lines)


def error_summary(error: Exception) -> str:
    cause = error.__cause__ or error
    if isinstance(cause, FileNotFoundError):
        return "ファイルまたは保存先が見つかりません。"
    if isinstance(cause, PermissionError):
        return "他のアプリで使用中か、ファイルへのアクセスが許可されていません。"
    if isinstance(error, Ki2ReadError):
        return error.detail
    if isinstance(error, (Ki2SaveError, ValueError)):
        return str(error)
    return "棋譜の処理を完了できませんでした。"


class KifuFileActions:
    def __init__(self, window: "MainWindow", settings: QSettings | None = None) -> None:
        self.window = window
        self.dialogs = KifuDialogs(window, settings)
        self.saves = KifuSaveManager(window)
        self.worker = self.saves.worker
        self.saves.manual_completed.connect(self._save_finished)
        self.dialog: str | None = None
        self.saving: Ki2SavePlan | None = None
        self._exit_mode: str | None = None
        self._deferred_save: tuple[Ki2SaveResult | None, Exception | None] | None = None
        self.exit_failed_plan: Ki2SavePlan | None = None

    @contextmanager
    def _using_dialog(self, kind: str):
        self.dialog = kind
        self.window._update_match_actions()
        try:
            yield
        finally:
            self.dialog = None
            self.window._update_match_actions()

    def _file_unavailable(self) -> str | None:
        if self._exit_mode is not None or self.window._closing_window:
            return "終了処理中です。"
        if self.dialog or self.window._match_dialog_active or self.window._rematch_dialog_active:
            return "ダイアログを閉じてからやり直してください。"
        if self.saving is not None:
            return "棋譜の保存中です。"
        return None

    def open_unavailable(self) -> str | None:
        return self._file_unavailable() or self.window._replay_unavailable(current_match=False)

    def save_unavailable(self, *, frozen: bool = False) -> str | None:
        unavailable = self._file_unavailable()
        if unavailable is not None:
            return unavailable
        w = self.window
        if w._replay_request is not None or w._replay_preparation.busy:
            return "棋譜の読み込み・準備が完了してから保存してください。"
        return None if frozen or w.replay_source() is not None else w.controller.save_unavailable()

    def open(self) -> bool:
        w = self.window
        if (reason := self.open_unavailable()) is not None:
            self._report_unavailable(reason)
            return False
        identity = w.open_identity()
        with self._using_dialog("open"):
            path = self.dialogs.choose_open()
        if path is None:
            w.resume_deferred_replay()
            return False
        if identity != w.open_identity() or self.open_unavailable() is not None:
            w._cancel_replay_request()
            w._show_replay_notice("対局や表示が変わりました。開く棋譜を選び直してください。")
            return False
        return w.request_file_replay(path)

    def opened(self, source: Ki2LoadResult | PlacementLoadResult, path: Path) -> None:
        self.dialogs.remember("open", path)
        if isinstance(source, PlacementLoadResult):
            self.window._show_replay_notice("配置棋譜を読み込みました。")
            return
        if source.warnings or source.resave_restrictions:
            text = f"棋譜を読み込みました。警告 {len(source.warnings)}件"
            if source.resave_restrictions:
                text += "・再保存制限あり"
            self.window._show_replay_notice(text, detail_action=self.window.replay_panel._show_details)
        else:
            self.window._show_replay_notice("棋譜を読み込みました。")

    def save(self) -> bool:
        w = self.window
        if (reason := self.save_unavailable()) is not None:
            self._report_unavailable(reason)
            return False
        identity = w.save_identity()
        source = w.replay_source()
        return self._select_save(source, expected=identity)

    def _report_unavailable(self, reason: str) -> None:
        if self.saving is None and self.window._replay_request is None and self.dialog is None:
            self.window._show_replay_notice(reason)

    def _select_save(self, source: SaveSource | None, *, expected: tuple | None = None,
                     basic_only: bool = False, exit_retry: bool = False) -> bool:
        w = self.window
        if not exit_retry and self.save_unavailable(frozen=expected is None) is not None:
            return False
        with self._using_dialog("save"):
            while True:
                placement_only = (w.controller.position.phase == "配置" if source is None
                                  else isinstance(source.record, PlacementOnlyRecord))
                suffix = PlacementOutputFormat.JSON.suffix if placement_only else Ki2OutputFormat.ENRICHED.suffix
                if source is None:
                    name = suggested_filename(*w.controller.save_name_parts(), suffix=suffix)
                else:
                    record = source.record
                    origin = source.file_source if isinstance(source, (Ki2LoadResult, PlacementLoadResult)) else None
                    name = suggested_filename(record.started_at, record.black.name, record.white.name,
                                              source=origin.path if origin else None, suffix=suffix)
                restricted = isinstance(source, Ki2LoadResult) and not source.can_resave
                choice = self.dialogs.choose_save(name, basic_only=basic_only or restricted, placement_only=placement_only)
                if choice is None or (w._closing_window and not exit_retry):
                    return False
                if expected is not None and expected != w.save_identity():
                    w._show_replay_notice("保存対象が変わりました。棋譜を選び直してください。")
                    return False
                try:
                    destination = save_destination(choice.path, choice.format)
                except (ValueError, OSError) as exc:
                    if self.dialogs.confirm("保存先を確認", str(exc), "選び直す"):
                        continue
                    return False
                if source is None:
                    if (unavailable := w.controller.save_unavailable()) is not None:
                        w._show_replay_notice(unavailable)
                        return False
                    try:
                        source = w.controller.capture_match_record()
                    except Ki2SaveError as exc:
                        self._error("棋譜を取得できません", exc, destination)
                        return False
                    expected = None
                    if isinstance(source.record, PlacementOnlyRecord) != (choice.format is PlacementOutputFormat.JSON):
                        w._show_replay_notice("棋譜を取得しました。取得時のフェーズに合う保存形式を選んでください。")
                        continue
                break
            assert source is not None
            try:
                return self._start_save(source, destination, choice.format, exit_retry=exit_retry)
            except (Ki2SaveError, OSError, RuntimeError) as exc:
                self._error("保存先を確認できません", exc, destination)
                return False

    def _start_save(self, source: SaveSource, destination: Path, mode: SaveFormat, *, exit_retry: bool = False) -> bool:
        origin = source.file_source if isinstance(source, (Ki2LoadResult, PlacementLoadResult)) else None
        target = inspect_target(destination)
        same_source = origin is not None and is_same_source(origin, destination)
        plan = Ki2SavePlan(source, destination, mode, target is not None, overwrite_target=target)
        if plan.requires_basic_copy:
            if origin is None or same_source or target is not None:
                self.window._show_replay_notice("再保存が制限されています。出典のある棋譜を、別の新規ファイルへ基本KI2で保存してください。")
                return False
            if mode is not Ki2OutputFormat.BASIC:
                self._offer_basic(source, "再保存が制限されています。基本KI2を選び直してください。",
                                  describe_omissions(plan.omissions))
                return False
        if plan.requires_new_destination and (same_source or target is not None):
            self.window._show_replay_notice("配置手順を省略する場合は、基本KI2を別の新規ファイルへ保存してください。")
            return False
        if same_source and (target is None or origin.version != target.version or origin.digest is None):
            self.window._show_replay_notice("読み込み元の変更を検出したか、安全に確認できません。別名で保存してください。")
            return False

        summary = self._describe_plan(plan)
        approval = None
        if plan.omissions:
            detail = describe_omissions(plan.omissions)
            if not self.dialogs.confirm("棋譜の情報省略", f"{summary}\n\n省略する情報\n{detail}",
                                        "省略して保存"):
                return False
            approval = plan.approve_omissions()
        if target is not None:
            subject = "読み込んだ元の棋譜を置き換えます。" if same_source else "既存のファイルを上書きします。"
            if not self.dialogs.confirm("上書きの確認", f"{subject}\n\n{summary}", "上書きする"):
                return False
        if (self.window._closing_window and not exit_retry) or not self.saves.submit_manual(plan, approval, retry=exit_retry):
            return False
        self.saving = plan
        self.window._show_replay_notice(f"棋譜を保存しています（取得時 {self._record_count(source)}）。",
                                        preparing=True, cancel_action=self._cancel_save, during_close=exit_retry)
        return True

    @staticmethod
    def _record_count(source: SaveSource) -> str:
        record = source.record
        return f"配置{record.placement.plies}手" if isinstance(record, PlacementOnlyRecord) else f"{record.plies}手"

    @staticmethod
    def _describe_plan(plan: Ki2SavePlan) -> str:
        record = plan.source.record
        players = f"先手 {record.black.name or '未記録'} ／ 後手 {record.white.name or '未記録'}"
        result = _OUTCOME[record.result.outcome.value] if record.result.outcome else _STATE[record.result.state]
        return f"{players}\n取得時 {KifuFileActions._record_count(plan.source)}・{result}\n{_FORMATS[plan.format]}\n{plan.destination}"

    def _cancel_save(self) -> None:
        self.window._show_replay_notice("保存の取り消しを待っています。", preparing=True,
                                        cancel_action=self._cancel_save, during_close=True)
        self.saves.cancel_manual()

    def _error(self, title: str, error: Exception, path: Path | None = None) -> None:
        detail = diagnostic_detail(error, path)
        self.window._show_replay_notice(f"{title}\n{error_summary(error)}",
                                        detail_action=lambda: self.dialogs.show_details(title, detail), during_close=True)

    def _offer_basic(self, source: SaveSource, message: str, detail: str) -> None:
        self.window._show_replay_notice(message, button_text="基本KI2を選ぶ",
                                        cancel_action=lambda: self._select_save(source, basic_only=True),
                                        detail_action=lambda: self.dialogs.show_details("保存の詳細", detail))

    def _save_finished(self, result: Ki2SaveResult | None, error: Exception | None) -> None:
        if self.dialog == "exit":
            self._deferred_save = result, error
            return
        plan, self.saving = self.saving, None
        if plan is None:
            return
        w = self.window
        waiting = self._exit_mode == "wait"
        if result is not None:
            # An exit retry uses the same frozen source as the failed plan.
            if self.exit_failed_plan is not None and self.exit_failed_plan.source is plan.source:
                self.exit_failed_plan = None
            self.dialogs.remember("save", result.destination)
            details = [self._describe_plan(plan)]
            if result.omissions:
                details.extend(("", "省略した情報", describe_omissions(result.omissions)))
            details.extend(warning.detail for warning in result.source_warnings)
            if result.cleanup_warning:
                details.append(result.cleanup_warning)
            w._show_replay_notice(f"保存しました（取得時 {self._record_count(plan.source)}・{_FORMATS[plan.format]}）\n"
                                  f"{result.destination.name}",
                                  detail_action=lambda: self.dialogs.show_details("保存結果", "\n".join(details)),
                                  during_close=True)
            if waiting:
                self._exit_mode = "ready"
                QTimer.singleShot(0, w, w.close)
        elif error is not None:
            if waiting:
                self._exit_mode = None
            cancelled = isinstance(error, Ki2SaveError) and error.kind is Ki2SaveErrorKind.CANCELLED
            if (w._closing_window or self._exit_mode == "wait_committed") and not cancelled:
                self.exit_failed_plan = plan
            if cancelled:
                w._show_replay_notice("棋譜の保存を取り消しました。", during_close=True)
            elif isinstance(error, Ki2SaveError) and error.diagnostic.basic_available and not w._closing_window:
                self._offer_basic(plan.source, f"{error}\n基本KI2で保存先を選び直せます。",
                                  diagnostic_detail(error, plan.destination))
            else:
                self._error("棋譜を保存できません", error, plan.destination)
        w._update_match_actions()

    def may_close(self) -> bool:
        if self._exit_mode in ("ready", "cancel"):
            return True
        if self._exit_mode == "wait" or self.dialog is not None:
            return False
        while True:
            before = self.window.autosave_exit_state()
            if self.saving is None and not before:
                return True
            with self._using_dialog("exit"):
                if before:
                    choice = self.dialogs.choose_exit(self.window.autosave_exit_message())
                else:
                    choice = self.dialogs.choose_exit()
            after = self.window.autosave_exit_state()
            if choice != "cancel" or after == before or not after:
                break
        if choice == "wait":
            # Preserve the handoff for a manual-only wait. When an autosave is
            # present (or closing would create one), commit the close first.
            self._exit_mode = "wait" if not after and self.saving is not None else "wait_committed"
        elif choice == "cancel":
            self._exit_mode = "cancel"
        if self._deferred_save is not None:
            completion, self._deferred_save = self._deferred_save, None
            self._save_finished(*completion)
        elif self._exit_mode == "wait":
            self.window._show_replay_notice("棋譜の保存完了を待って終了します。", preparing=True, button_text="")
        self.window._update_match_actions()
        return self._exit_mode in ("cancel", "wait_committed")

    def retry_exit_save(self) -> bool:
        if self.exit_failed_plan is None or self.dialog is not None or self.saving is not None:
            return False
        return self._select_save(self.exit_failed_plan.source, exit_retry=True)
