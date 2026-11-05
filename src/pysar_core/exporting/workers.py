"""Run one batch of independent tasks in spawned processes.

WorkerPool creates per-process state with a setup function. run() yields indexed results in completion order and polls
an optional cancellation callback while waiting. Exiting the context terminates workers and discards pending tasks.

Setup and task functions must be importable and their arguments must support pickling. Scripts that create pools need
an if __name__ == "__main__" guard. WorkerError includes a remote traceback as an exception note.
"""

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

POLL_SECONDS = 0.1
SETUP_FAILED = -1


class WorkerError(RuntimeError):
    """Report a failed setup or task or a worker that exited before returning results."""


class WorkerPool(Generic[State, Task, Result]):
    """Own spawned workers for one batch. Enter the context before calling run()."""

    def __init__(
        self, count: int, setup: Callable[..., State], setup_args: tuple[Any, ...], run: Callable[[State, Task], Result]
    ) -> None:
        if count < 1:
            raise ValueError(f"worker count must be at least 1, got {count!r}")

        context = multiprocessing.get_context("spawn")
        self._has_run = False
        self._tasks: Tasks[Task] = context.Queue()
        self._results: Results = context.Queue()
        args = (setup, setup_args, run, self._tasks, self._results)
        self._processes = [context.Process(target=_serve, args=args, daemon=True) for _ in range(count)]

    def __enter__(self) -> Self:
        try:
            for process in self._processes:
                process.start()
        except BaseException:
            self.close()
            raise

        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self.close()

    def run(self, tasks: Sequence[Task], check: Callable[[], None] = lambda: None) -> Iterator[tuple[int, Result]]:
        """Yield results with their input indexes. The check callback may raise to cancel waiting."""
        if self._has_run:
            raise RuntimeError("worker pool supports only one batch of tasks")
        if any(process.pid is None for process in self._processes):
            raise RuntimeError("worker pool has not started. Enter its context before running tasks")

        self._has_run = True
        for index, task in enumerate(tasks):
            self._tasks.put((index, task))

        for _ in self._processes:
            self._tasks.put(None)

        for _ in tasks:
            yield self._next(check)

    @property
    def size(self) -> int:
        return len(self._processes)

    def running(self) -> bool:
        return any(process.is_alive() for process in self._processes)

    def close(self) -> None:
        """Terminate started workers and discard queued tasks without waiting for them."""
        started = [process for process in self._processes if process.pid is not None]
        for process in started:
            if process.is_alive():
                process.terminate()

        for process in started:
            process.join()

        # No consumer remains to drain queued tasks. Joining their feeder thread would block.
        self._tasks.cancel_join_thread()
        self._tasks.close()
        self._results.close()

    def _next(self, check: Callable[[], None]) -> tuple[int, Result]:
        while True:
            check()
            try:
                index, succeeded, value = self._results.get(timeout=POLL_SECONDS)
            except queue.Empty:
                self._check_exit_codes()
                if any(process.exitcode is None for process in self._processes):
                    continue

                # A final result can arrive between the timeout and the exit-code check.
                try:
                    index, succeeded, value = self._results.get_nowait()
                except queue.Empty:
                    raise WorkerError("all workers exited before returning the remaining results") from None

            if not succeeded:
                error = WorkerError("worker setup failed" if index == SETUP_FAILED else f"worker task {index} failed")
                error.add_note(value)
                raise error

            result: Result = value
            return index, result

    def _check_exit_codes(self) -> None:
        for process in self._processes:
            if process.exitcode not in (None, 0):
                raise WorkerError(f"worker {process.pid} exited with status {process.exitcode}")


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
            result = run(state, value)
        except Exception:
            results.put((index, False, traceback.format_exc()))
            return

        results.put((index, True, result))


__all__ = ["POLL_SECONDS", "WorkerError", "WorkerPool"]
