"""USI identity and option negotiation shared by match and analysis engines."""

from dataclasses import replace
from pathlib import Path
from threading import Event

from source.engine.usi_parser import (
    EXPERIMENTAL_WDL_OPTION, WDL_OPTION_NAME, ResponseKind, USIIdentity, USIParser, USIResponse,
)


class Handshake:
    def __init__(self, *, collect_options: bool, multipv: bool):
        self.identity = USIIdentity()
        self.options = [] if collect_options else None
        self.multipv = None
        self.wdl = False
        self.experimental = False
        self._multipv = multipv
        self._seen = set()

    def receive(self, response: USIResponse):
        if response.kind is ResponseKind.ID:
            entry = USIParser.parse_identity(response.text)
            if entry is not None:
                field, value = entry
                self.identity = replace(self.identity, **{field: value})
            return
        if response.kind is not ResponseKind.OPTION:
            return
        if self.options is not None:
            if len(self.options) >= 256 or len(response.text) > 4096:
                self.options = None
            else:
                self.options.append(response.text)
        name = response.text.casefold().split(maxsplit=2)[:2]
        if name == ["name", WDL_OPTION_NAME.casefold()]:
            self.wdl = "wdl" not in self._seen and USIParser.parse_wdl_option(response.text)
            self._seen.add("wdl")
        elif name == ["name", EXPERIMENTAL_WDL_OPTION.casefold()]:
            self.experimental = ("trial" not in self._seen
                                 and USIParser.parse_wdl_option(response.text, EXPERIMENTAL_WDL_OPTION))
            self._seen.add("trial")
        elif self._multipv and name == ["name", "multipv"]:
            self.multipv = None if "multipv" in self._seen else USIParser.parse_multipv_option(response.text)
            self._seen.add("multipv")

    @property
    def declarations(self):
        return None if self.options is None else tuple(self.options)

    def experimental_problem(self, manifest, files, path: Path, cancelled: Event | None) -> str:
        if not self.wdl or not self.experimental:
            return "必要なWDLオプション2つを確認できません。"
        if self.multipv is None or self.multipv.select(1) != 1:
            return "MultiPV 1を設定できません。"
        placement = [" ".join(text.split()) for text in self.options or ()
                     if text.casefold().split(maxsplit=2)[:2] == ["name", "placementmoveorder"]]
        if placement != ["name PlacementMoveOrder type check default true"]:
            return "PlacementMoveOrderが有効と確認できません。"
        reason = manifest.engine_problem(self.identity, files)
        if reason or manifest.reference is None:
            return reason
        return manifest.reference.package_problem(path, tuple(self.options or ()), cancelled)

    def commands(self, requested: int | None, enable_wdl: bool, experimental: bool):
        commands = []
        count = 1
        if requested is not None and self.multipv is not None:
            count = self.multipv.select(requested)
            commands.append(f"setoption name {self.multipv.name} value {count}")
        if enable_wdl and self.wdl:
            commands.append(f"setoption name {WDL_OPTION_NAME} value true")
        if experimental:
            commands.append(f"setoption name {EXPERIMENTAL_WDL_OPTION} value true")
        return tuple(commands), count
