"""Open an external KI2 in the product viewer, or verify the GAT2026 corpus."""

from argparse import ArgumentParser
from pathlib import Path, PurePosixPath
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from source.core.move import Move
from source.kifu.ki2_reader import load_ki2
from source.kifu.model import RecordOutcome
from source.kifu.replay import ReplaySession, prepare_replay


def verify_gat(path: Path) -> None:
    cases = plies = frames = comparisons = 0
    representative = set()
    with ZipFile(path) as archive, TemporaryDirectory() as temp:
        for index, entry in enumerate(archive.infolist()):
            name = PurePosixPath(entry.filename).name
            if entry.is_dir() or not name.casefold().endswith(".ki2"):
                continue
            file = Path(temp, f"{index}.ki2")
            file.write_bytes(archive.read(entry))
            loaded = load_ki2(file)
            session = ReplaySession(prepare_replay(loaded))
            reference = loaded.record.initial_position.to_position(keep_undo=False)
            expected = [(reference.get_board(), reference.get_hands(), reference.side_to_move, None)]
            for move in loaded.record.moves:
                assert reference.do_move(move), (name, move)
                expected.append((reference.get_board(), reference.get_hands(), reference.side_to_move, move))
            assert reference.repetition_key() == loaded.facts.final_position_key, name
            assert session.prepared.source is loaded and loaded.record.result.reason is None, name
            for direction in (range(len(expected)), reversed(range(len(expected)))):
                for ply in direction:
                    session.seek(ply)
                    frame = session.frame
                    actual = (frame.board_for_display(), frame.hands_for_display(), frame.side_to_move, session.last_move)
                    assert actual == expected[ply], (name, ply)
                    comparisons += 1
            if check_representative(name, session):
                representative.add(name)
            frames += len(expected)
            plies += session.total_plies
            cases += 1
    assert (cases, plies, frames, comparisons, len(representative)) == (17, 741, 758, 1516, 3)
    print(f"GAT2026 {cases}局 {plies}手 {frames}局面 順逆{comparisons}回 代表{len(representative)}局一致")


def check_representative(name: str, session: ReplaySession) -> bool:
    # Values obtained from the original board diagrams and moves, as in the stage 3 record.
    record = session.prepared.record
    if name == "Iwa-mini_Phi6_demo.KI2":
        assert session.total_plies == 0 and session.last_move is None
        assert record.result.outcome is RecordOutcome.WHITE_WIN
        assert session.frame.hands_for_display() == {"black": {}, "white": {}}
        assert session.frame.side_to_move == "black"
    elif name == "Phi6_Iwa-mini.KI2":
        assert session.total_plies == 5 and record.result.outcome is RecordOutcome.BLACK_WIN
        session.seek(1)
        assert session.last_move == Move("4e", "4d")
        session.last()
        board = session.frame.board_for_display()
        assert {square: board[square] for square in ("5b", "5c", "2d", "4d", "1d", "6a", "4e", "1f")} == {
            "5b": "b", "5c": "p", "2d": "N", "4d": "P", "1d": "P", "6a": None, "4e": None, "1f": None,
        }
        assert session.frame.hands_for_display() == {"black": {}, "white": {}}
        assert session.frame.side_to_move == "white"
    elif name == "KNG_AI_Phi6.KI2":
        session.seek(22)
        assert session.last_move == Move("6f", "2b", promote=True)
        assert session.prepared.move_labels[21] == "△２二角引成"
        assert session.frame.board_for_display()["2b"] == "+b"
        assert session.frame.side_to_move == "black"
    else:
        return False
    return True


def show_ki2(path: Path) -> int:
    from PySide6.QtWidgets import QApplication
    from source.gui.main_window import MainWindow

    source = load_ki2(path)
    app = QApplication([sys.argv[0]])
    window = MainWindow()
    window.show()
    window.request_replay(source)
    return app.exec()


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--ki2", type=Path, help="外部棋譜をメインウィンドウで閲覧する")
    source.add_argument("--gat-archive", type=Path, help="外部GAT2026 ZIPで読み込みと全局面を照合する")
    args = parser.parse_args()
    if args.gat_archive is not None:
        verify_gat(args.gat_archive)
        return 0
    return show_ki2(args.ki2)


if __name__ == "__main__":
    raise SystemExit(main())
