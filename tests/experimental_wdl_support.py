"""Build a manifest tied to the files and arguments of the mock engine."""

import json
from pathlib import Path
import sys

from fixtures.experimental_wdl_engine import HERE, IDENTITY, MODEL_ID, options
from source.controller.end_settings import EndSettings
from source.engine.analysis_files import file_sha256, identify_analysis_files
from source.engine.experimental_wdl import PROFILE, adjudication_digest
from source.engine.usi_parser import USIIdentity


def mock_experimental_manifest(directory: Path, *, mode: str = "normal", end: EndSettings = EndSettings()):
    log = directory / "experimental-usi.log"
    arguments = ("-u", str(HERE), str(log), mode)
    binary = Path(sys._base_executable)
    identity = USIIdentity(**IDENTITY)
    files = identify_analysis_files(binary, file_sha256(binary, None), arguments, identity,
                                    tuple(options(mode != "unsupported")), None)
    path = directory / "experimental-manifest.json"
    payload = {
        "format": "roku-experimental-wdl", "version": 1, "model_id": MODEL_ID, "profile": PROFILE,
        "placement": {"nodes": 12000, "multipv": 1, "first_move": 5, "last_move": 12},
        "engine": {"identity": IDENTITY, "executable_sha256": files.executable_sha256,
                   "arguments_sha256": files.arguments_sha256, "options_sha256": files.options_sha256,
                   "evaluation_sha256": files.evaluation.sha256},
        "continuation": {"nodes": 12000, "time_mode": "none", "adjudication_sha256": adjudication_digest(end)},
        "accuracy": "模擬USIの検証値です。実測の精度を示しません。",
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path, arguments, log
