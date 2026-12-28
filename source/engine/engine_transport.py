"""USI initialization and file verification shared by all engine roles."""

from threading import Event

from source.engine.analysis_files import AnalysisFiles, analysis_digest, file_sha256, identify_analysis_files
from source.engine.usi_handshake import Handshake
from source.engine.usi_parser import USIParser, move_from_usi
from source.engine.usi_transport import Timeouts, UsiTransport


class EngineTransport(UsiTransport):
    def __init__(self, path, arguments, *, generation: int, side: str, timeouts: Timeouts, cancelled: Event,
                 identify_files: bool, multipv: bool, required_files: AnalysisFiles | None = None):
        super().__init__(path, arguments, timeouts=timeouts, generation=generation)
        self.side = side
        self.cancelled = cancelled
        self.handshake = Handshake(collect_options=identify_files, multipv=multipv)
        self.candidate_count = 1
        self.identify_files = identify_files
        self.required_files = required_files
        self._hash = None
        self.files = None

    def _prepare(self):
        if self.identify_files:
            self._hash = file_sha256(self._path, self.cancelled)
            required = self.required_files
            if required is not None and not self.cancelled.is_set() and (
                    required.executable_sha256 != self._hash or
                    required.arguments_sha256 != analysis_digest(self._arguments)):
                raise ValueError("実行ファイルまたは起動条件が保存時のエンジンと一致しません。")

    def _identify(self, digest):
        return identify_analysis_files(self._path, digest, self._arguments, self.handshake.identity,
                                       self.handshake.declarations, self.cancelled)

    def _check_handshake(self, declarations):
        for line in declarations:
            self.handshake.receive(USIParser.parse(line))
        if self.identify_files and not self.cancelled.is_set():
            self.files = self._identify(self._hash)
            if (self.required_files is not None and not self.cancelled.is_set()
                    and self.files != self.required_files):
                raise ValueError("評価ファイルまたはUSI設定を保存時と同一と確認できません。")

    def _check_ready(self):
        if self.identify_files and not self.cancelled.is_set():
            files = self._identify(file_sha256(self._path, self.cancelled))
            if not self.cancelled.is_set() and files != self.files:
                raise ValueError("初期化中にエンジン・評価ファイル・設定が変更されました。")

    def take_messages(self):
        return ()


class AnalysisTransport(EngineTransport):
    """Only the writer and reader use the legal moves of the current root."""

    def _prepare_search(self, active):
        root = active.context.position.to_position()
        active.legal_moves = frozenset(root.iter_legal_moves())

    def _accept_first_move(self, active, token):
        if token in ("resign", "win"):
            return True
        try:
            return move_from_usi(token) in active.legal_moves
        except ValueError:
            return False

    def _accept_info(self, active, info):
        return info.rank <= self.candidate_count and (
            not info.pv or self._accept_first_move(active, info.pv[0]))

    def _reply_problem(self, active, reply):
        if reply.move is not None and reply.move not in active.legal_moves:
            return "エンジンが検討局面の合法手を返しませんでした。"
        return None
