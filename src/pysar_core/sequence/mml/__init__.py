"""Read and write editable text for Nintendo SDK sequences.

from_mml() parses SEQ text in a selected dialect. to_mml() writes a command graph with labels and preserved raw bytes.
Listing variants expose source-line mappings for editors. JaiSeq text has a separate adapter in jaiseq.mml.

    >>> text = "SEQ_MAIN: ;; @labl-index 0\\n    c4 100, 48\\n    fin\\n"
    >>> to_mml(from_mml(text)) == text
    True
"""

from pysar_core.sequence.mml.names import key_of, note_name
from pysar_core.sequence.mml.reading import ReadListing, from_mml, read_listing
from pysar_core.sequence.mml.vocabulary import Vocabulary, Word, vocabulary
from pysar_core.sequence.mml.writing import Listing, listing, to_mml

__all__ = [
    "Listing",
    "ReadListing",
    "Vocabulary",
    "Word",
    "from_mml",
    "key_of",
    "listing",
    "note_name",
    "read_listing",
    "to_mml",
    "vocabulary",
]
