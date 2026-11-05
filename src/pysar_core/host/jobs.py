"""Run cancellable host jobs in background threads.

Jobs tracks running work and prevents edits to archives used by that work. Each job reports progress and a final result
through the supplied notification callback. Work checks its cancellation event between steps.
"""

import threading
from collections.abc import Callable, Iterable
from typing import Any

from pysar_core.errors import EditError, NotFoundError
from pysar_core.exporting.dump import Progress
from pysar_core.host.rpc import error_of
from pysar_core.model import SoundArchive

Work = Callable[[Progress, threading.Event], Any]
Notify = Callable[[str, dict[str, Any]], None]


class Jobs:
    """Track job lifetimes and the archives that cannot be edited during them."""

    def __init__(self, notify: Notify) -> None:
        self._notify = notify
        self._cancels: dict[int, threading.Event] = {}
        self._threads: dict[int, threading.Thread] = {}

        self._busy: dict[int, list[SoundArchive]] = {}
        self._next = 1
        self._lock = threading.Lock()
        self._closed = False

    def start(self, work: Work, archives: Iterable[SoundArchive] = ()) -> int:
        """Start work and return its numeric job ID."""
        archives = list(archives)
        with self._lock:
            if self._closed:
                raise RuntimeError("cannot start a job after the job registry is closed")

            number = self._next
            self._next += 1
            self._cancels[number] = threading.Event()
            self._busy[number] = archives

            thread = threading.Thread(target=self._run, args=(number, work))
            self._threads[number] = thread
            try:
                thread.start()
            except BaseException:
                self._cancels.pop(number)
                self._threads.pop(number)
                self._busy.pop(number)
                raise
        return number

    def cancel(self, number: int) -> None:
        with self._lock:
            cancel = self._cancels.get(number)
        if cancel is None:
            raise NotFoundError(f"no running job with id {number!r}")

        cancel.set()

    def close(self) -> None:
        """Request cancellation and wait for all started jobs to exit."""
        with self._lock:
            self._closed = True
            cancels = list(self._cancels.values())
            threads = list(self._threads.values())

        for cancel in cancels:
            cancel.set()

        for thread in threads:
            thread.join()

    def check_free(self, archive: SoundArchive) -> None:
        """Reject an edit while a job uses the archive."""
        with self._lock:
            busy = any(each is archive for archives in self._busy.values() for each in archives)

        if busy:
            raise EditError("archive is used by a running job. Wait for it or cancel it")

    def _run(self, number: int, work: Work) -> None:
        def progress(done: int, total: int, step: str) -> None:
            params = {"job": number, "done": done, "total": total, "step": step}
            self._notify("job.progress", params)

        # Keep the thread registered through its final notification so close() can join it.
        try:
            try:
                result = work(progress, self._cancels[number])
            except Exception as error:
                self._release(number)
                self._notify("job.failed", {"job": number, "error": error_of(error)})
                return

            self._release(number)
            try:
                self._notify("job.finished", {"job": number, "result": result})
            except (TypeError, ValueError) as error:
                self._notify("job.failed", {"job": number, "error": error_of(error)})
        finally:
            with self._lock:
                self._cancels.pop(number, None)
                self._busy.pop(number, None)
                self._threads.pop(number, None)

    def _release(self, number: int) -> None:
        with self._lock:
            self._cancels.pop(number, None)
            self._busy.pop(number, None)
