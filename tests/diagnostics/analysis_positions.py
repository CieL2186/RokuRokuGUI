"""Compare every GAT2026 analysis position with the 66-shogi engine's SFEN."""

from argparse import ArgumentParser
from hashlib import file_digest
from pathlib import Path
from time import monotonic
from zipfile import ZipFile

from stage4_usi import Engine
from source.engine.sfen import encode_sfen
from source.kifu.analysis_session import AnalysisSession
from source.kifu.ki2_reader import parse_ki2
from source.kifu.replay import ReplaySession, prepare_replay


def verify_gat(archive: Path, executable: Path) -> None:
    with archive.open("rb") as stream:
        print("GAT2026 SHA-256", file_digest(stream, "sha256").hexdigest())
    engine = Engine(executable.resolve(), lambda *_args, **_fields: None)
    cases = plies = frames = terminal = 0
    started = monotonic()
    try:
        engine.prepare()
        with ZipFile(archive) as source:
            for entry in source.infolist():
                if entry.is_dir() or not entry.filename.casefold().endswith(".ki2"):
                    continue
                loaded = parse_ki2(source.read(entry).decode("cp932"), source_name=entry.filename)
                assert loaded.record.placement is None, entry.filename
                replay = ReplaySession(prepare_replay(loaded))
                session = AnalysisSession(replay)
                for ply in range(replay.total_plies + 1):
                    replay.seek(ply)
                    session.select_record_ply(ply)
                    available = session.availability()
                    command = available.position_command
                    assert command is not None and command.startswith("position sfen "), (entry.filename, ply, available)
                    assert command.partition(" moves ")[2].split() == [move.to_usi() for move in loaded.record.moves[:ply]]
                    view = session.current
                    assert (view.confirmed_plies, view.phase_ply) == (ply + 12, ply)
                    assert dict(view.position.board) == replay.frame.board_for_display()
                    assert view.position.to_position().hands == replay.frame.hands_for_display()
                    assert view.position.side_to_move == replay.frame.side_to_move
                    assert view.position.previous_move == replay.last_move
                    if not view.has_legal_moves:
                        assert available.target is None and available.reason is not None
                        terminal += 1
                    else:
                        assert available.target is not None and available.reason is None
                    engine.send(command)
                    engine.send("d")
                    actual = engine.receive("sfen").removeprefix("sfen ")
                    expected = encode_sfen(view.position.to_position(), view.confirmed_plies + 1)
                    assert actual == expected, (entry.filename, ply, actual, expected)
                    frames += 1
                cases += 1
                plies += replay.total_plies
    finally:
        engine.shutdown()

    assert (cases, plies, frames, terminal) == (17, 741, 758, 15)
    assert engine.process.returncode == 0
    print(f"GAT2026 {cases}局 {plies}手 {frames}局面一致、合法手なし{terminal}局面、{monotonic() - started:.2f}秒")


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("engine", type=Path)
    args = parser.parse_args()
    verify_gat(args.archive, args.engine)
