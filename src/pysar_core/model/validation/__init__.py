"""Report archive problems before serialization.

validate() combines item and file checks without retaining newly parsed contents. Errors identify invalid data or
references. Warnings flag suspicious settings and resource growth that may exceed a game's memory budget.
"""

from collections.abc import Iterable

from pysar_core.model.archive import SoundArchive
from pysar_core.model.validation.checker import Problem, Severity
from pysar_core.model.validation.files import FileChecks
from pysar_core.model.validation.items import ItemChecks

__all__ = ["Problem", "Severity", "errors", "validate"]


class _Checker(ItemChecks, FileChecks):
    pass


def validate(archive: SoundArchive) -> list[Problem]:
    """Collect validation problems without changing the archive or retaining new parses."""
    checker = _Checker(archive)
    checker.check_archive()
    checker.check_stored_settings()
    checker.check_names()
    checker.check_sounds()
    checker.check_sound_sets()
    checker.check_banks()
    checker.check_players()
    checker.check_files()
    checker.check_groups()
    checker.check_wave_indices()
    checker.check_file_versions()
    checker.check_limits()
    checker.check_unused()
    checker.check_memory()
    return checker.problems


def errors(problems: Iterable[Problem]) -> list[Problem]:
    """Filter validation problems to error severity."""
    return [problem for problem in problems if problem.severity is Severity.ERROR]
