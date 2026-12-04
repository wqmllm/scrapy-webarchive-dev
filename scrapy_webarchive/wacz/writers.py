from __future__ import annotations

import hashlib
import json
import os
import zipfile

from scrapy import __version__ as scrapy_version
from twisted.internet.defer import Deferred
from typing_extensions import IO, Any, Dict, List, Union
from warcio.recordloader import ArcWarcRecord

from scrapy_webarchive import __version__ as scrapy_webarchive_version
from scrapy_webarchive.cdxj.indexers import CdxjIndexWriter
from scrapy_webarchive.constants import WARC_DT_FORMAT
from scrapy_webarchive.utils import get_formatted_dt_string
from scrapy_webarchive.wacz.constants import ARCHIVE_DIR, INDEXES_DIR, WACZ_VERSION
from scrapy_webarchive.wacz.sinks import WaczSink


class _SinkFile:
    """The sink as the file that the ZIP is written to, with the option to stop passing data on."""

    def __init__(self, sink: WaczSink) -> None:
        self.sink = sink
        self.discard = False

    def write(self, data: bytes) -> int:
        if self.discard:
            return len(data)

        return self.sink.write(data)

    def flush(self) -> None:
        if not self.discard:
            self.sink.flush()


class _ZipEntry:
    """A file in the ZIP that is being written, for which the size and hash are determined along the way."""

    def __init__(self, zip_file: zipfile.ZipFile, path: str, hash_type: str) -> None:
        self.path = path
        self.size = 0
        self._hash_type = hash_type
        self._hasher = hashlib.new(hash_type)
        # The size is not known yet, and can be over 4 GiB.
        self._handle: IO[bytes] = zip_file.open(path, "w", force_zip64=True)

    def write(self, data: bytes) -> None:
        self._handle.write(data)
        self._hasher.update(data)
        self.size += len(data)

    def close(self) -> Dict[str, Any]:
        """Finish the file and return its description for the datapackage."""

        self._handle.close()

        return {
            "name": os.path.basename(self.path).lower(),
            "path": self.path,
            "hash": f"{self._hash_type}:{self._hasher.hexdigest()}",
            "bytes": self.size,
        }


class WaczFileWriter:
    """
    Handles writing a WACZ archive, from start to end, to a sink.

    WARC records are added to the archive one by one, while the spider is running. Nothing but the index is kept
    until the archive is closed, at which point the index and the datapackage are added.
    """

    hash_type = "sha256"
    datapackage_fname = "datapackage.json"

    def __init__(
        self,
        sink: WaczSink,
        collection_name: str,
        title: Union[str, None] = None,
        description: Union[str, None] = None,
        cdxj_fname: str = "index.cdxj",
    ) -> None:
        self.sink = sink
        self.collection_name = collection_name
        self.cdxj_fname = cdxj_fname
        self._title = title
        self._description = description

        self.warc_fname: Union[str, None] = None
        self._main_page: Dict[str, Any] = {}
        self._resources: List[Dict[str, Any]] = []
        self._warc_entry: Union[_ZipEntry, None] = None
        self._index = CdxjIndexWriter()
        self._sink_file = _SinkFile(sink)
        # Files are stored without compression, to be able to read a single record from a WARC in the archive.
        # As the sink has no `seek` or `tell`, the ZIP is written in one go, without changing earlier parts.
        self._zip_file = zipfile.ZipFile(self._sink_file, "w", zipfile.ZIP_STORED, allowZip64=True)  # type: ignore[arg-type]

    def open_warc(self, warc_fname: str) -> None:
        """Start a new WARC file in the archive. Records are written to this file from now on."""

        self._close_warc()
        self.warc_fname = warc_fname
        self._warc_entry = _ZipEntry(self._zip_file, ARCHIVE_DIR + warc_fname, self.hash_type)

    def write_record(self, record: ArcWarcRecord, data: bytes) -> None:
        """Append a WARC record to the current WARC file. `data` is the record in the form to store in the file."""

        if self._warc_entry is None or self.warc_fname is None:
            raise ValueError("A WARC file needs to be opened before records can be written")

        offset = self._warc_entry.size
        self._warc_entry.write(data)
        self._index.add(record, offset=offset, length=len(data), filename=self.warc_fname)

        if not self._main_page and record.rec_type == "request":
            self._main_page = {
                "mainPageUrl": record.rec_headers.get_header("WARC-Target-URI"),
                "mainPageDate": record.rec_headers.get_header("WARC-Date"),
            }

    @property
    def warc_size(self) -> int:
        """The number of bytes written to the current WARC file."""

        return self._warc_entry.size if self._warc_entry else 0

    def close(self) -> Union[Deferred, None]:
        """
        Complete the archive: add the index and the datapackage, and have it stored at its destination. When the
        result is a Deferred, the archive is available once that fires.
        """

        self._close_warc()
        self._write_index()
        self._zip_file.writestr(self.datapackage_fname, json.dumps(self.create_package_dict(), indent=2))
        self._zip_file.close()

        return self.sink.close()

    def abort(self) -> None:
        """Stop writing the archive and discard it. To be used instead of `close`."""

        # Closing the ZIP writes its remaining administration, which should not end up in the sink anymore.
        self._sink_file.discard = True
        self._close_warc()
        self._zip_file.close()
        self._index.close()
        self.sink.abort()

    def _close_warc(self) -> None:
        if self._warc_entry is not None:
            self._resources.append(self._warc_entry.close())
            self._warc_entry = None

    def _write_index(self) -> None:
        index_entry = _ZipEntry(self._zip_file, INDEXES_DIR + self.cdxj_fname, self.hash_type)

        for line in self._index:
            index_entry.write(line)

        self._resources.append(index_entry.close())
        self._index.close()

    def create_package_dict(self) -> Dict[str, Any]:
        """Creates the contents of the datapackage, describing the archive and the files that were written to it."""

        dt_string = get_formatted_dt_string(format=WARC_DT_FORMAT)
        package_dict = {
            "profile": "data-package",
            "title": self.title,
            "description": self.description,
            "created": dt_string,
            "modified": dt_string,
            "wacz_version": WACZ_VERSION,
            "software": f"scrapy-webarchive/{scrapy_webarchive_version}, Scrapy/{scrapy_version}",
        }
        package_dict.update(self._main_page)
        package_dict["resources"] = list(self._resources)

        return package_dict

    @property
    def title(self):
        return self._title or self.collection_name

    @property
    def description(self):
        return (
            self._description
            or f"This is the web archive generated by a scrapy-webarchive extension for the {self.collection_name} "
            "spider. It is mainly for scraping purposes as it does not contain any js/css data. Though it can be "
            "replayed as bare HTML if the site does not depend on JavaScript."
        )
