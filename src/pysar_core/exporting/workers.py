# TODO: DOCUMENNNNTTTTTT

import multiprocessing
import multiprocessing.queues
import queue
import traceback
from collections.abc import Callable, Iterator, Sequence
from types import TracebackType
from typing import Any, Generic, Self, TypeVar

State = TypeVar("State")
Task = TypeVar("Task")
Result = TypeVar("Result")

Tasks = multiprocessing.queues.Queue[tuple[int, Task] | None]
Results = multiprocessing.queues.Queue[tuple[int, bool, Any]]

# How often waiting for results checks whether to stop in seconds
POLL_SECONDS = 0.1
# The index of the result of a setup that failed, which no task has.
SETUP_FAILED = -1


class WorkerError(RuntimeError):
    """Raised when a worker fails in any way possible"""


class WorkerPool(Generic[State, Task, Result]):
    def __init__(
        self,
        count: int,
        setup: Callable[..., State],
        setup_args: tuple[Any, ...],
        run: Callable[[State, Task], Result],
    ) -> None:
        if count < 1:
            raise ValueError("A worker pool needs at least one process.")

        context = multiprocessing.get_context("spawn")
        self._has_run = False
        self._tasks: Tasks[Task] = context.Queue()
        self._results: Results = context.Queue()
        args = (setup, setup_args, run, self._tasks, self._results)
        self._processes = [
            context.Process(target=_serve, args=args, daemon=True) for _ in range(count)
        ]

    def __enter__(self) -> Self:
        try:
            for process in self._processes:
                process.start()
        except BaseException:
            self.close()
            raise

        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None) -> None:
        self.close()

    def run(self, tasks: Sequence[Task], check: Callable[[], None] = lambda: None) -> Iterator[tuple[int, Result]]:
        if self._has_run:
            raise RuntimeError("A worker pool can run only one batch of tasks.")

        self._has_run = True
        for index, task in enumerate(tasks):
            self._tasks.put((index, task))

        for _ in self._processes:
            self._tasks.put(None)

        for _ in tasks:
            yield self._next(check)

    @property
    def size(self) -> int:
        """The number of processes"""
        return len(self._processes)

    def running(self) -> bool:
        """Return whether any of the processes runs"""
        return any(process.is_alive() for process in self._processes)

    def close(self) -> None:
        """Stops every process immediately"""
        started = [process for process in self._processes if process.pid is not None]
        for process in started:
            if process.is_alive():
                process.terminate()

        for process in started:
            process.join()

        # Tasks that no process took are dropped instead of waited for
        self._tasks.cancel_join_thread()
        self._tasks.close()
        self._results.close()

    def _next(self, check: Callable[[], None]) -> tuple[int, Result]:
        while True:
            check()
            try:
                index, succeeded, value = self._results.get(timeout=POLL_SECONDS)
            except queue.Empty:
                self._check_alive()
                continue

            if not succeeded:
                raise WorkerError(f"A worker failed:\n{value}")

            result: Result = value
            return index, result

    def _check_alive(self) -> None:
        for process in self._processes:
            if process.exitcode not in (None, 0):
                raise WorkerError( f"A worker stopped with exit code {process.exitcode}")


def _serve(
    setup: Callable[..., State],
    setup_args: tuple[Any, ...],
    run: Callable[[State, Task], Result],
    tasks: Tasks[Task],
    results: Results,
) -> None:
    try:
        state = setup(*setup_args)
    except Exception:
        results.put((SETUP_FAILED, False, traceback.format_exc()))
        return

    while (task := tasks.get()) is not None:
        index, value = task
        try:
            results.put((index, True, run(state, value)))
        except Exception:
            results.put((index, False, traceback.format_exc()))


__all__ = ["POLL_SECONDS", "WorkerError", "WorkerPool"]
