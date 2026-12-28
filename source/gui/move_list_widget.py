from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QListWidget, QListWidgetItem, QWidget


from source.gui.ui_style import RowDelegate, typography
class MoveListWidget(QListWidget):
    """棋譜や指し手の一覧を表示するウィジェット。"""

    def __init__(self, parent: QWidget | None = None, *, follow_selection_on_resize: bool = False) -> None:
        super().__init__(parent)

        self._follow_selection_on_resize = follow_selection_on_resize
        self._replay_ply_by_row: tuple[int | None, ...] = ()
        self._replay_row_by_ply: tuple[int, ...] = ()
        self.setAlternatingRowColors(True)
        self.setItemDelegate(RowDelegate(self))
        typography(self)
        self.setAccessibleName("棋譜・選択中の局面")
        self.setSelectionMode(QListWidget.SelectionMode.SingleSelection)

    def set_moves(self, moves: Iterable[tuple[str, str]]) -> None:
        """棋譜一覧をまとめて設定する。要素は (side, move) のタプル。"""
        self.clear()

        for index, (side, move) in enumerate(moves, start=1):
            self._add_move_item(index, side, move)

        self.select_last_move()

    def add_move(self, side: str, move: str) -> None:
        """指し手を末尾に1件追加する。side は 'black' または 'white'。"""
        move_number = self.count() + 1
        self._add_move_item(move_number, side, move)
        self.select_last_move()

    def clear_moves(self) -> None:
        self.clear()

    def select_last_move(self) -> None:
        if self.count() == 0:
            return

        last_row = self.count() - 1
        self.setCurrentRow(last_row)
        item = self.item(last_row)
        if item is not None:
            self.scrollToItem(item)

    def set_replay_moves(
        self, labels: tuple[str, ...], *, placement_plies: int | None = None, has_battle: bool = True,
    ) -> None:
        rows: list[tuple[int | None, str]] = []
        battle_offset = placement_plies or 0
        if placement_plies is None:
            rows.append((0, "0. 初期局面"))
        else:
            rows.extend(((None, "配置フェーズ"), (0, "0. 配置開始前")))
            rows.extend((ply, f"{ply}. {label}") for ply, label in enumerate(labels[:placement_plies], 1))
            if has_battle:
                rows.append((None, "対局フェーズ"))
        rows.extend((battle_offset + ply, f"{ply}. {label}")
                    for ply, label in enumerate(labels[battle_offset:], 1))
        with QSignalBlocker(self):
            self.clear()
            self._replay_ply_by_row = tuple(ply for ply, _ in rows)
            self._replay_row_by_ply = tuple(row for row, (ply, _) in enumerate(rows) if ply is not None)
            self.addItems([label for _, label in rows])
            for row, (ply, _) in enumerate(rows):
                if ply is None:
                    item = self.item(row)
                    item.setFlags(Qt.ItemFlag.NoItemFlags)
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                    item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, "フェーズの区切り")

    def replay_ply_at(self, row: int) -> int | None:
        return self._replay_ply_by_row[row] if 0 <= row < len(self._replay_ply_by_row) else None

    def select_replay_ply(self, ply: int) -> None:
        if not 0 <= ply < len(self._replay_row_by_ply):
            return
        row = self._replay_row_by_ply[ply]
        with QSignalBlocker(self):
            self.setCurrentRow(row)
            self.scrollToItem(self.item(row))

    def clear_replay_moves(self) -> None:
        self._replay_ply_by_row = ()
        self._replay_row_by_ply = ()
        with QSignalBlocker(self):
            self.clear()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._follow_selection_on_resize and self.currentItem() is not None:
            self.scrollToItem(self.currentItem())

    def _add_move_item(self, move_number: int, side: str, move: str) -> None:
        """一覧に表示する1件分のアイテムを追加する。"""
        prefix = "▲" if side == "black" else "△"
        text = f"{move_number}. {prefix} {move}"

        self.addItem(QListWidgetItem(text))


if __name__ == "__main__":
    from PySide6.QtWidgets import QApplication

    app = QApplication([])

    widget = MoveListWidget()
    widget.set_moves(
        [
            ("black", "2c2d"),
            ("white", "5e5d"),
            ("black", "3c3d"),
            ("white", "4e4d"),
        ]
    )
    widget.add_move("black", "2d2e")
    widget.resize(240, 320)
    widget.show()

    app.exec()
