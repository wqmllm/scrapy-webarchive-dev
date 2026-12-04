from __future__ import annotations

import heapq
import io
import tempfile
from typing import Iterator

from cdxj_indexer.main import CDXJIndexer
from typing_extensions import IO, List
from warcio.recordloader import ArcWarcRecord


def write_cdxj_index(output: str, inputs: List[str]) -> str:
    """Generates a CDXJ index from a list of input WARC files and writes the index to an output file."""

    wacz_indexer = CDXJIndexer(output=output, inputs=inputs)
    wacz_indexer.process_all()
    return output


class _RecordPosition:
    """Location of a record in a WARC file, in the form in which the indexer expects it from its record iterator."""

    def __init__(self, offset: int, length: int) -> None:
        self.offset = offset
        self.length = length

    def get_record_offset(self) -> int:
        return self.offset

    def get_record_length(self) -> int:
        return self.length


def _sort_key(line: bytes) -> List[bytes]:
    """Sort on the searchable URL and the timestamp, so that entries for the same URL keep the order of writing."""

    return line.split(b" ", 2)[:2]


class CdxjIndexWriter:
    """
    Builds a CDXJ index for WARC records at the time they are written, without reading the WARC file again.

    The lines of the index are returned sorted when iterating over the writer. To keep the memory use limited for
    large crawls, lines are moved to temporary files in sorted batches, which are merged when iterating.
    """

    def __init__(self, max_lines_in_memory: int = 100000) -> None:
        self.max_lines_in_memory = max_lines_in_memory
        self._indexer = CDXJIndexer(output=None, inputs=[])
        self._lines: List[bytes] = []
        self._batches: List[IO[bytes]] = []

    def add(self, record: ArcWarcRecord, offset: int, length: int, filename: str) -> bool:
        """
        Adds an index line for the WARC record, located at `offset` and `length` (compressed) bytes long in the WARC
        file `filename`. Returns whether this type of record is indexed.
        """

        if not self._indexer.filter_record(record):
            return False

        line = io.StringIO()
        self._indexer.curr_filename = filename
        self._indexer.process_index_entry(_RecordPosition(offset, length), record, filename, line)
        self._lines.append(line.getvalue().encode("utf-8"))

        if len(self._lines) >= self.max_lines_in_memory:
            self._move_lines_to_file()

        return True

    def _move_lines_to_file(self) -> None:
        batch = tempfile.TemporaryFile()
        lines = sorted(self._lines, key=_sort_key)
        batch.writelines(lines)
        self._batches.append(batch)
        self._lines = []

    def __iter__(self) -> Iterator[bytes]:
        for batch in self._batches:
            batch.seek(0)

        # Both sorting and merging are stable. As batches are in the order of writing, so are lines with equal keys.
        return iter(heapq.merge(*self._batches, sorted(self._lines, key=_sort_key), key=_sort_key))

    def close(self) -> None:
        """Removes the temporary files."""

        for batch in self._batches:
            batch.close()

        self._batches = []
        self._lines = []
