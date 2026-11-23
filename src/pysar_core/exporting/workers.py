"""Run one batch of independent tasks in spawned processes.

WorkerPool creates per-process state with a setup function. run() yields indexed results in completion order and polls
an optional cancellation callback while waiting. Tasks also receive a report callable. Their reports reach run()'s
report callback before their results do. Exiting the context terminates workers and discards pending tasks.

Setup and task functions must be importable and their arguments must support pickling. Scripts that create pools need
an if __name__ == "__main__" guard. WorkerError includes a remote traceback as an exception note.

Each worker has a pipe of its own and gets one task at a time, when it says it's free. A queue holding the whole batch
would need a feeder thread in this process. That thread blocks for good on a full pipe once the workers are gone.
"""

import multiprocessing
import queue
import traceback
from collections.abc import Callable, Iterator, Sequence
from functools import partial
from multiprocessing.connection import Connection
from multiprocessing.queues import Queue
from types import TracebackType
from typing import Any, Generic, Self, TypeVar

State = TypeVar("State")
Task = TypeVar("Task")
Result = TypeVar("Result")

POLL_SECONDS = 0.1
# The task index of messages that aren't about a task
NO_TASK = -1
# What a worker sends back: it finished a task, it failed, a task reported a
# value, or its setup is done and it waits for its first task
DONE, FAILED, REPORTED, READY = range(4)

# Passed to each task. Its values must support pickling.
Report = Callable[[Any], None]
# Worker number, task index, what happened and its value
_Message = tuple[int, int, int, Any]


class WorkerError(RuntimeError):
    """Report a failed setup or task or a worker that exited before returning results."""


class WorkerPool(Generic[State, Task, Result]):
    """Own spawned workers for one batch. Enter the context before calling run()."""

    def __init__(
        self,
        count: int,
        setup: Callable[..., State],
        setup_args: tuple[Any, ...],
        run: Callable[[State, Task, Report], Result],
    ) -> None:
        if count < 1:
            raise ValueError(f"worker count must be at least 1, got {count!r}")

        context = multiprocessing.get_context("spawn")
        self._has_run = False
        self._results: Queue[_Message] = context.Queue()
        self._processes = []
        self._task_ends: list[Connection] = []
        self._worker_ends: list[Connection] = []
        for number in range(count):
            worker_end, task_end = context.Pipe(duplex=False)
            args = (setup, setup_args, run, number, worker_end, self._results)
            self._processes.append(context.Process(target=_serve, args=args, daemon=True))
            self._task_ends.append(task_end)
            self._worker_ends.append(worker_end)

        self._waiting: Iterator[tuple[int, Task]] = iter(())
        # Workers that were told there are no more tasks
        self._dismissed: set[int] = set()

    def __enter__(self) -> Self:
        try:
            for process in self._processes:
                process.start()
        except BaseException:
            self.close()
            raise

        # Each worker has its end now. With this process's copies closed, a
        # worker that dies breaks its pipe instead of leaving it open.
        self._close(self._worker_ends)
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self.close()

    def run(
        self,
        tasks: Sequence[Task],
        check: Callable[[], None] = lambda: None,
        report: Callable[[int, Any], None] | None = None,
    ) -> Iterator[tuple[int, Result]]:
        """Yield results with their input indexes.

        Args:
            check: Polled while waiting. It may raise to cancel waiting.
            report: Receives a task's input index and each value it reports. None drops reports.
        """
        if self._has_run:
            raise RuntimeError("worker pool supports only one batch of tasks")
        if any(process.pid is None for process in self._processes):
            raise RuntimeError("worker pool has not started. Enter its context before running tasks")

        self._has_run = True
        self._waiting = iter(enumerate(tasks))
        for _ in tasks:
            yield self._next(check, report)

        # Workers still setting up never asked for a task. They wait for one.
        for number in range(len(self._processes)):
            self._dismiss(number)

    @property
    def size(self) -> int:
        return len(self._processes)

    def running(self) -> bool:
        return any(process.is_alive() for process in self._processes)

    def close(self) -> None:
        """Terminate started workers and discard pending tasks without waiting for them."""
        started = [process for process in self._processes if process.pid is not None]
        for process in started:
            if process.is_alive():
                process.terminate()

        for process in started:
            process.join()

        self._close(self._task_ends)
        self._close(self._worker_ends)
        self._results.close()

    def _close(self, ends: list[Connection]) -> None:
        for end in ends:
            end.close()

        ends.clear()

    def _next(self, check: Callable[[], None], report: Callable[[int, Any], None] | None) -> tuple[int, Result]:
        while True:
            check()
            try:
                number, index, outcome, value = self._results.get(timeout=POLL_SECONDS)
            except queue.Empty:
                self._check_exit_codes()
                if any(process.exitcode is None for process in self._processes):
                    continue

                # A final result can arrive between the timeout and the exit-code check.
                try:
                    number, index, outcome, value = self._results.get_nowait()
                except queue.Empty:
                    raise WorkerError("all workers exited before returning the remaining results") from None

            if outcome == REPORTED:
                if report is not None:
                    report(index, value)
                continue

            if outcome == FAILED:
                error = WorkerError("worker setup failed" if index == NO_TASK else f"worker task {index} failed")
                error.add_note(value)
                raise error

            self._give_next(number)
            if outcome == READY:
                continue

            result: Result = value
            return index, result

    def _give_next(self, number: int) -> None:
        task = next(self._waiting, None)
        if task is None:
            self._dismiss(number)
            return

        try:
            self._task_ends[number].send(task)
        except OSError:
            pid = self._processes[number].pid
            raise WorkerError(f"worker {pid} exited before taking its next task") from None

    def _dismiss(self, number: int) -> None:
        if number in self._dismissed:
            return

        self._dismissed.add(number)
        try:
            self._task_ends[number].send(None)
        except OSError:
            # The worker is gone already.
            pass

    def _check_exit_codes(self) -> None:
        for process in self._processes:
            if process.exitcode not in (None, 0):
                raise WorkerError(f"worker {process.pid} exited with status {process.exitcode}")


def _serve(
    setup: Callable[..., State],
    setup_args: tuple[Any, ...],
    run: Callable[[State, Task, Report], Result],
    number: int,
    tasks: Connection,
    results: "Queue[_Message]",
) -> None:
    try:
        state = setup(*setup_args)
    except Exception:
        results.put((number, NO_TASK, FAILED, traceback.format_exc()))
        return

    results.put((number, NO_TASK, READY, None))
    while True:
        try:
            task = tasks.recv()
        except EOFError:
            # The pool closed its end without a last word, like when its
            # process died.
            return

        if task is None:
            return

        index, value = task
        try:
            result = run(state, value, partial(_report, results, number, index))
        except Exception:
            results.put((number, index, FAILED, traceback.format_exc()))
            return

        results.put((number, index, DONE, result))


def _report(results: "Queue[_Message]", number: int, index: int, value: Any) -> None:
    results.put((number, index, REPORTED, value))


__all__ = ["POLL_SECONDS", "Report", "WorkerError", "WorkerPool"]
