from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum


class Adjudication(Enum):
    RESTART = "最初から指し直し"
    SWAP = "先後を入れ替えて指し直し"
    BLACK_LOSES = "先手負け"
    WHITE_LOSES = "後手負け"
    IMPASSE = "持将棋による点数判定"

    @property
    def restarts(self) -> bool:
        return self in (self.RESTART, self.SWAP)


@dataclass(frozen=True)
class EndSettings:
    mutual_entry_enabled: bool = False
    mutual_entry_plies: int = 20
    impasse_scoring_enabled: bool = False
    impasse_threshold: int = 14
    repetition_adjudication: Adjudication | None = None
    mutual_entry_adjudication: Adjudication | None = None
    automatic_restart: bool = False
    restart_limit: int = 3

    def __post_init__(self) -> None:
        for name in ("mutual_entry_enabled", "impasse_scoring_enabled", "automatic_restart"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} は真偽値で指定してください。")
        for name, maximum in (("mutual_entry_plies", 10000), ("impasse_threshold", 15), ("restart_limit", 100)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"{name} は1〜{maximum}の整数で指定してください。")
        for name in ("repetition_adjudication", "mutual_entry_adjudication"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, Adjudication):
                raise ValueError(f"{name} の裁定方法が不正です。")
        if not self.impasse_scoring_enabled:
            if self.repetition_adjudication == Adjudication.IMPASSE:
                raise ValueError("千日手の裁定に持将棋を使うには点数判定を有効にしてください。")
            if self.mutual_entry_enabled and self.mutual_entry_adjudication == Adjudication.IMPASSE:
                raise ValueError("相入玉の裁定に持将棋を使うには点数判定を有効にしてください。")

    @classmethod
    def from_mapping(cls, settings: Mapping[str, object]) -> "EndSettings":
        return cls(**{name: settings[name] for name in (
            "mutual_entry_enabled", "mutual_entry_plies", "impasse_scoring_enabled", "impasse_threshold",
            "repetition_adjudication", "mutual_entry_adjudication", "automatic_restart", "restart_limit",
        ) if name in settings})
