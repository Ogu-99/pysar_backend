"""Read and write editable JaiSeq text.

from_mml() resolves labels and returns a JaiSeq command graph. to_mml() produces text that preserves its stored forms.
Listing variants keep item-to-line mappings for editors. The selected dialect determines the available commands.
"""

from pysar_core.sequence.jaiseq.mml.parts import part_of
from pysar_core.sequence.jaiseq.mml.reading import ReadListing, code_of, from_mml, lines_of, read_listing
from pysar_core.sequence.jaiseq.mml.vocabulary import flow_words, label_arguments, vocabulary
from pysar_core.sequence.jaiseq.mml.writing import START_LABEL, listing, part_listing, to_mml

__all__ = [
    "START_LABEL",
    "ReadListing",
    "code_of",
    "flow_words",
    "from_mml",
    "label_arguments",
    "lines_of",
    "listing",
    "part_listing",
    "part_of",
    "read_listing",
    "to_mml",
    "vocabulary",
]
