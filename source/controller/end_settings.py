from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class EndSettings:
    mutual_entry_enabled: bool = False
    mutual_entry_plies: int = 20
    impasse_scoring_enabled: bool = False
    impasse_threshold: int = 14

    def __post_init__(self) -> None:
        for name in ("mutual_entry_enabled", "impasse_scoring_enabled"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} は真偽値で指定してください。")
        for name, maximum in (("mutual_entry_plies", 10000), ("impasse_threshold", 15)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"{name} は1〜{maximum}の整数で指定してください。")

    @classmethod
    def from_mapping(cls, settings: Mapping[str, object]) -> "EndSettings":
        return cls(**{name: settings[name] for name in (
            "mutual_entry_enabled", "mutual_entry_plies", "impasse_scoring_enabled", "impasse_threshold",
        ) if name in settings})
