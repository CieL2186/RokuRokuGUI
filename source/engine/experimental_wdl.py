"""Verify the distributed conditions for the placement experiment."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
from stat import S_ISREG
from threading import Event

from PySide6.QtCore import QObject, Signal, Slot

from source.controller.end_settings import Adjudication, EndSettings
from source.core.move import Move
from source.engine.analysis_files import AnalysisFiles, analysis_digest, file_sha256
from source.engine.search_limits import SearchMode, SearchSettings
from source.engine.usi_parser import (
    EXPERIMENTAL_MODEL_ID, EXPERIMENTAL_NODES, ExperimentalWDLSource, USIIdentity, move_from_usi,
)


_HASH = re.compile(r"[0-9a-f]{64}")
_MAX_MANIFEST_BYTES = 32 * 1024
_STAGE3_MANIFEST = "0dd389b0f66b19e3e61024290bb5134b0fe021f06166af3708cc7cb41c3f5f1e"
STAGE3_ENGINE_NAME = "RokuRokuShogi WDL Experimental M5500k (Stage 3)"
PROFILE = "M5500k+PlacementMoveOrder"
EXPERIMENTAL_CONDITIONS = (
    "M5500k＋PlacementMoveOrder同士・固定12,000ノード・MultiPV 1。"
    "配置5〜12手目の完了PV1に限ります。正式な推定の合格条件は未達です。"
)
REFERENCE_CONDITIONS = (
    "配布プリセット C0001｜先後とも配置12,000・対局50,000ノード、MultiPV 1、時間制限なし。"
    "最初の4手は指定配置。千日手は引き分け、通算800手の未決着は打ち切り。"
)


def adjudication_digest(settings: EndSettings) -> str:
    return analysis_digest({key: value.name if isinstance(value, Adjudication) else value
                            for key, value in asdict(settings).items()})


@dataclass(frozen=True, slots=True)
class ReferenceWDLPreset:
    prefix: tuple[Move, ...]
    files: tuple[tuple[str, int, str], ...]
    required_options: tuple[tuple[str, str], ...]
    optional_options: tuple[tuple[str, str], ...]
    placement_nodes: int
    match_nodes: int
    censor_at: int = 800

    def search_settings(self, phase: str) -> SearchSettings:
        return SearchSettings(SearchMode.NODES, self.placement_nodes if phase == "配置" else self.match_nodes)

    def package_problem(self, engine: Path, declarations: tuple[str, ...], cancelled: Event | None) -> str:
        if engine.name != "RokuRokuShogi-WDL-Experimental.exe":
            return "実行ファイル名を配布物と照合できません。"
        for relative, size, digest in self.files:
            path = engine.parent / relative
            try:
                matches = path.stat().st_size == size and file_sha256(path, cancelled) == digest
            except OSError:
                matches = False
            if not matches:
                return f"配布ファイルが一致しません（{relative}）。"
        advertised: dict[str, list[str]] = {}
        for text in declarations:
            items = text.split()
            if len(items) >= 6 and items[0] == "name" and items[2] == "type" and items[4] == "default":
                advertised.setdefault(items[1], []).append(items[5])
        for name, expected in self.required_options:
            if advertised.get(name) != [expected]:
                return f"配布仕様のUSI設定を確認できません（{name}）。"
        for name, expected in self.optional_options:
            if name in advertised and advertised[name] != [expected]:
                return f"配布仕様のUSI設定を確認できません（{name}）。"
        return ""


@dataclass(frozen=True, slots=True)
class ExperimentalWDLManifest:
    source: ExperimentalWDLSource
    identity: USIIdentity
    executable_sha256: str
    arguments_sha256: str
    options_sha256: str
    evaluation_sha256: str
    continuation_nodes: int
    time_mode: str
    adjudication_sha256: str
    reference: ReferenceWDLPreset | None = None

    def match_problem(self, settings: dict, end_settings: EndSettings) -> str:
        if any(settings.get(f"{side}_player") != "AI" for side in ("black", "white")):
            return "対応するAI同士の対局が必要です。"
        if settings.get("start_position_mode", "initial") != "initial":
            return "配置開始前の標準局面から始めてください。"
        if self.reference is None and self.continuation_nodes != EXPERIMENTAL_NODES:
            return "現行GUIは配置と通常対局で固定ノード数を分けられません。"
        if self.time_mode != "none" or settings.get("time_mode", "none") != "none":
            return "照合できる継続対局は時間制限なしに限ります。"
        if (settings.get("max_moves_enabled") or settings.get("continuous_enabled")
                or settings.get("swap_side_each_position")):
            return "手数制限・連続対局・開始局面ごとの先後交換の条件を照合できません。"
        if self.reference is not None:
            return ""
        if self.adjudication_sha256 != adjudication_digest(end_settings):
            return "千日手・相入玉・指し直しの裁定条件がマニフェストと一致しません。"
        for side in ("black", "white"):
            search = settings.get(f"{side}_search_settings")
            if not isinstance(search, SearchSettings) or search.mode is not SearchMode.NODES or search.value != EXPERIMENTAL_NODES:
                return "先後両方の探索を固定12,000ノードに設定してください。"
        return ""

    def engine_problem(self, identity: USIIdentity, files: AnalysisFiles | None) -> str:
        if self.reference is None and identity.name == STAGE3_ENGINE_NAME:
            return "Stage 3には配布原本のマニフェストが必要です。"
        if files is None or not files.verifiable:
            return "エンジン・評価ファイル・USI設定を確認できません。"
        if identity != self.identity or files.executable_sha256 != self.executable_sha256:
            return "エンジンの識別情報または実行ファイルがマニフェストと一致しません。"
        if files.evaluation is None or files.evaluation.sha256 != self.evaluation_sha256:
            return "評価ファイルがマニフェストと一致しません。"
        if (files.arguments_sha256 != self.arguments_sha256
                or self.reference is None and files.options_sha256 != self.options_sha256):
            return "起動引数またはUSI設定がマニフェストと一致しません。"
        return ""


def _object(value, keys):
    if type(value) is not dict or value.keys() != set(keys):
        raise ValueError("試験用マニフェストの項目構成が不正です。")
    return value


def _no_duplicates(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("試験用マニフェストに重複した項目があります。")
    return result


def _hash(value):
    if type(value) is not str or _HASH.fullmatch(value) is None:
        raise ValueError("試験用マニフェストの照合値が不正です。")
    return value


def _reference_manifest(root: dict, digest: str) -> ExperimentalWDLManifest:
    # This adapter covers the supplied Stage 3 package. A revised distribution needs review.
    if digest != _STAGE3_MANIFEST:
        raise ValueError("未確認の配布マニフェストです。Stage 3の配布原本と一致しません。")
    profile, = root["experimental_profiles"]
    rules = profile["eligible_root"]
    options = {
        "Threads": rules["threads"], "USI_Hash": rules["hash_mib"], "USI_OwnBook": rules["book"],
        "USI_Ponder": rules["ponder"], "PlacementMoveOrder": rules["placement_move_order"],
        "PlacementQVerify": rules["placement_q_verify"], "PlacementLMR": rules["placement_lmr"],
        "PlacementBoundaryExtension": rules["placement_boundary_extension"],
        "ConsiderationMode": rules["consideration_mode"], "EvalDir": "eval", "MultiPV": rules["multipv"],
        **rules["additional_usi_options"],
    }
    def declarations(items):
        return tuple((name, str(value).lower() if type(value) is bool else str(value)) for name, value in items.items())

    files = tuple((name, item["bytes"], item["sha256"]) for name, item in root["files"].items())
    continuation = profile["reference_continuation"]
    preset = ReferenceWDLPreset(tuple(map(move_from_usi, ("R*1f", "S*3a", "K*4f", "K*5a"))), files,
                                declarations(options), declarations(rules["additional_usi_options_if_advertised"]),
                                continuation["placement_nodes"], continuation["match_nodes"])
    return ExperimentalWDLManifest(
        ExperimentalWDLSource(digest, "AI側の保存局面では3,930件中1,220件（31.0%）で出力。"
                              "引き分け率の誤差区間が正式要件を満たしていません。"
                              "GUIでは配布資料のC0001を固定して再現します。"),
        USIIdentity(STAGE3_ENGINE_NAME, "based on YaneuraOu by yaneurao"),
        profile["approved_preview_builds"][0], analysis_digest(()), root["files"]["engine_options.txt"]["sha256"],
        profile["nnue_sha256"], continuation["match_nodes"], "none",
        adjudication_digest(EndSettings()), preset,
    )


def load_experimental_manifest(path: Path) -> ExperimentalWDLManifest:
    if not S_ISREG(path.stat().st_mode):
        raise ValueError("試験用マニフェストは通常ファイルを選んでください。")
    with path.open("rb") as stream:
        data = stream.read(_MAX_MANIFEST_BYTES + 1)
    if len(data) > _MAX_MANIFEST_BYTES:
        raise ValueError("試験用マニフェストが大きすぎます。")
    root = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates)
    if type(root) is dict and "schema" in root:
        return _reference_manifest(root, sha256(data).hexdigest())
    root = _object(root, ("format", "version", "model_id", "profile", "placement", "engine", "continuation", "accuracy"))
    if (root["format"] != "roku-experimental-wdl" or type(root["version"]) is not int or root["version"] != 1
            or root["model_id"] != EXPERIMENTAL_MODEL_ID or root["profile"] != PROFILE):
        raise ValueError("対応する試験用マニフェストの形式またはモデルではありません。")
    placement = _object(root["placement"], ("nodes", "multipv", "first_move", "last_move"))
    if (any(type(value) is not int for value in placement.values())
            or placement != {"nodes": EXPERIMENTAL_NODES, "multipv": 1, "first_move": 5, "last_move": 12}):
        raise ValueError("配置フェーズの探索条件がこの試験モデルと一致しません。")
    engine = _object(root["engine"], ("identity", "executable_sha256", "arguments_sha256",
                                      "options_sha256", "evaluation_sha256"))
    identity = _object(engine["identity"], ("name", "author", "version"))
    if (type(identity["name"]) is not str or not identity["name"]
            or any(value is not None and (type(value) is not str or len(value) > 512 or "\n" in value or "\r" in value)
                   for value in identity.values())):
        raise ValueError("エンジンの識別情報が不正です。")
    continuation = _object(root["continuation"], ("nodes", "time_mode", "adjudication_sha256"))
    if (type(continuation["nodes"]) is not int or not 1 <= continuation["nodes"] <= 2_147_483_647
            or continuation["time_mode"] not in ("none", "main_time", "byoyomi", "increment")):
        raise ValueError("継続対局の条件が不正です。")
    accuracy = root["accuracy"]
    if type(accuracy) is not str or not accuracy.strip() or len(accuracy) > 1000 or "\0" in accuracy:
        raise ValueError("試験の精度と制約の説明を確認できません。")
    return ExperimentalWDLManifest(
        ExperimentalWDLSource(analysis_digest(root), accuracy), USIIdentity(**identity),
        _hash(engine["executable_sha256"]), _hash(engine["arguments_sha256"]),
        _hash(engine["options_sha256"]), _hash(engine["evaluation_sha256"]),
        continuation["nodes"], continuation["time_mode"], _hash(continuation["adjudication_sha256"]),
    )


class ExperimentalWDLCheck(QObject):
    """Both workers wait for the same decision before sending setoption."""

    resolved = Signal(bool)

    def __init__(self, manifest: ExperimentalWDLManifest, undo_generation: int, *, allow_output: bool = True) -> None:
        super().__init__()
        self.manifest = manifest
        self.undo_generation = undo_generation
        self.allow_output = allow_output
        self.revoked = Event()
        self.approved: bool | None = None
        self.reason = ""
        self._reports: dict[str, str] = {}

    @Slot(str, str)
    def report(self, side: str, reason: str) -> None:
        if self.approved is not None or side not in ("black", "white"):
            return
        self._reports[side] = reason
        if len(self._reports) == 2:
            self.reason = "　".join(f"{label}AI｜{self._reports[key]}"
                                     for key, label in (("black", "先手"), ("white", "後手")) if self._reports[key])
            self.approved = not self.reason
            self.resolved.emit(self.approved)
