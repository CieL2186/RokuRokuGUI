from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SearchRequest:
    match_id: int
    search_id: int
    side: str


@dataclass(frozen=True, slots=True)
class AnalysisSearchRequest:
    session_id: int
    engine_generation: int
    position_revision: int
    search_id: int


@dataclass(frozen=True, slots=True)
class AnalysisPositionId:
    session_id: int
    revision: int


@dataclass(frozen=True)
class SearchStop:
    request: SearchRequest | AnalysisSearchRequest
    generation: int
