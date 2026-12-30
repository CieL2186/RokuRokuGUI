"""Bound the background notation work for the currently displayed search."""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from threading import Event

from source.engine.search_info import SearchContext
from source.kifu.pv import PrincipalVariation, format_principal_variation


Row = str | int


@dataclass(frozen=True, slots=True)
class PVRequest:
    context: SearchContext
    tokens: tuple[str, ...]
    truncated: bool


@dataclass(slots=True)
class _PVJob:
    requests: dict[Row, PVRequest]
    cancel: Event
    future: Future[dict[Row, PrincipalVariation]]


class PVConversion:
    def __init__(self, name: str, formatter: Callable = format_principal_variation) -> None:
        self._formatter = formatter
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
        self._active: _PVJob | None = None
        self._converted: dict[Row, tuple[PVRequest, PrincipalVariation]] = {}
        self._closed = False

    @property
    def busy(self) -> bool:
        return self._active is not None and not self._active.future.done()

    def cancel(self) -> None:
        if self._active is not None:
            self._active.cancel.set()
            # The worker has its own reference to the original mapping. A cancelled
            # job must never publish it, even if its future was already complete.
            self._active.requests = {}
            if self._active.future.done():
                self._active = None
        self._converted.clear()

    def shutdown(self) -> None:
        self._closed = True
        self.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)

    def update(self, requests: dict[Row, PVRequest]) -> dict[Row, PrincipalVariation]:
        self._converted = {row: cached for row, cached in self._converted.items() if requests.get(row) == cached[0]}
        job = self._active
        if job is not None:
            if job.future.done():
                self._active = None
                if not job.cancel.is_set() and not job.future.cancelled():
                    for row, converted in job.future.result().items():
                        request = job.requests[row]
                        if requests.get(row) == request:
                            self._converted[row] = request, converted
            elif not any(row in requests and requests[row].context is request.context
                         for row, request in job.requests.items()):
                job.cancel.set()
        if self._active is None and not self._closed:
            todo = {row: request for row, request in requests.items() if row not in self._converted}
            if todo:
                cancel = Event()
                self._active = _PVJob(todo, cancel, self._executor.submit(self._convert, todo, cancel))
        return {row: cached[1] for row, cached in self._converted.items()}

    def _convert(self, requests: dict[Row, PVRequest], cancel: Event) -> dict[Row, PrincipalVariation]:
        results = {}
        # Several ranks may carry the same PV. Share only immutable notation within this job.
        notation: dict[PVRequest, PrincipalVariation] = {}
        for row, request in requests.items():
            if cancel.is_set():
                break
            if request in notation:
                results[row] = notation[request]
                continue
            try:
                converted = self._formatter(request.context, request.tokens, truncated=request.truncated,
                                            cancelled=cancel.is_set)
            except Exception:
                converted = PrincipalVariation((), (), "PVの変換中にエラーが発生しました。元のUSIを確認してください。")
            else:
                if converted is not None:
                    notation[request] = converted
            if converted is not None:
                results[row] = converted
        return {} if cancel.is_set() else results
