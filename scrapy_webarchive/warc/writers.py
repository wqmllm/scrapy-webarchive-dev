from __future__ import annotations

import uuid
from io import BytesIO
from urllib.parse import urlparse

from scrapy import __version__ as scrapy_version
from scrapy.http.request import Request
from scrapy.http.response import Response
from typing_extensions import List, Protocol, Tuple, Union
from warcio.recordloader import ArcWarcRecord
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import BufferWARCWriter, WARCWriter

from scrapy_webarchive.warc.utils import generate_warc_fname


class WarcOutput(Protocol):
    """Where WARC files are written to, like `scrapy_webarchive.wacz.writers.WaczFileWriter`."""

    def open_warc(self, warc_fname: str) -> None:
        """Start a new WARC file. Records are written to this file from now on."""
        ...

    def write_record(self, record: ArcWarcRecord, data: bytes) -> None:
        """Append a WARC record to the current WARC file. `data` is the record in the form to store in the file."""
        ...

    @property
    def warc_size(self) -> int:
        """The number of bytes written to the current WARC file."""
        ...


class WarcFileWriter:
    """
    Handles writing WARC files.

    Records are not written to disk, but passed to the output one by one. When `max_size` is set, a new WARC file is
    started once the current one has reached that number of (compressed) bytes.
    """

    WARC_VERSION = WARCWriter.WARC_1_1

    def __init__(
        self,
        collection_name: str,
        output: WarcOutput,
        robotstxt_obey: bool = False,
        max_size: int = 0,
    ) -> None:
        self.collection_name = collection_name
        self.output = output
        self.robotstxt_obey = robotstxt_obey
        self.max_size = max_size
        self.warc_fname: Union[str, None] = None
        self.serial = -1

    def start_file(self) -> None:
        """Start a new WARC file, which begins with a warcinfo record."""

        self.serial += 1
        self.warc_fname = generate_warc_fname(prefix=self.collection_name, serial=self.serial)
        self.output.open_warc(self.warc_fname)
        self.write_warcinfo()

    def _start_file_when_needed(self) -> None:
        """Start a new WARC file if there is none yet, or if the current one has reached its maximum size."""

        if self.warc_fname is None or (self.max_size and self.output.warc_size >= self.max_size):
            self.start_file()

    def write_record(
        self, 
        url: str, 
        record_type: str, 
        headers: List[Tuple[str, str]], 
        warc_headers: StatusAndHeaders, 
        content_type: str, 
        content: bytes, 
        http_line: str,
    ) -> ArcWarcRecord:
        """Write any WARC record (response or request) to a WARC file."""

        writer = BufferWARCWriter(gzip=True, warc_version=self.WARC_VERSION)
        http_headers = StatusAndHeaders(statusline=http_line, headers=headers, is_http_request=True)
        payload = BytesIO(content)

        record = writer.create_warc_record(
            uri=url,
            record_type=record_type,
            payload=payload,
            http_headers=http_headers,
            warc_headers=warc_headers,
            warc_content_type=content_type,
        )
        writer.write_record(record)
        self.output.write_record(record, writer.get_contents())
        
        return record

    def write_response(self, response: Response, request: Request) -> ArcWarcRecord:
        """Write a WARC-Type: response record."""

        # Only here, so that a response and its request end up in the same WARC file.
        self._start_file_when_needed()

        record_id = self.__record_id()
        warc_headers = StatusAndHeaders(
            "",
            [
                ("WARC-Type", "response"),
                ("WARC-Target-URI", response.url),
                ("WARC-Date", request.meta["WARC-Date"]),
                ("WARC-Record-ID", record_id),
            ],
            protocol=self.WARC_VERSION,
        )

        http_line = f"HTTP/1.0 {str(response.status)}"

        headers = []
        for key in response.headers:
            val = response.headers[key]
            headers.append((key.decode(), val.decode()))

        record = self.write_record(
            url=response.url,
            record_type="response",
            content=response.body,
            content_type="application/http; msgtype=response",
            headers=headers,
            warc_headers=warc_headers,
            http_line=http_line,
        )
        return record

    def write_request(self, request: Request, concurrent_to: ArcWarcRecord):
        """Write a WARC-Type: request record."""

        if self.warc_fname is None:
            self.start_file()

        record_id = self.__record_id()
        warc_headers = StatusAndHeaders(
            "",
            [
                ("WARC-Type", "request"),
                ("WARC-Target-URI", request.url),
                ("WARC-Date", request.meta["WARC-Date"]),
                ("WARC-Record-ID", record_id),
                ("WARC-Concurrent-To", concurrent_to.rec_headers.get_header('WARC-Record-ID')),
            ],
            protocol=self.WARC_VERSION,
        )

        http_line = f"{request.method} {urlparse(request.url).path} HTTP/1.0"

        headers = []
        for key in request.headers:
            val = request.headers[key]
            headers.append((key.decode(), val.decode()))

        record = self.write_record(
            url=request.url,
            record_type="request",
            content_type="application/http; msgtype=request",
            content=request.body,
            headers=headers,
            warc_headers=warc_headers,
            http_line=http_line,
        )
        return record

    def write_warcinfo(self) -> None:
        """Write WARC-Type: warcinfo record."""

        content = {
            "software": f"Scrapy/{scrapy_version} (+https://scrapy.org)",
            "format": f"WARC file version {self._warc_version_number}",
            "conformsTo": f"https://iipc.github.io/warc-specifications/specifications/warc-format/warc-{self._warc_version_number}/",
            "isPartOf": self.collection_name,
            "robots": "obey" if self.robotstxt_obey else "ignore",
        }

        writer = BufferWARCWriter(gzip=True)
        record = writer.create_warcinfo_record(filename=self.warc_fname, info=content)
        writer.write_record(record)
        self.output.write_record(record, writer.get_contents())

    @property
    def _warc_version_number(self):
        return self.WARC_VERSION.split("/")[1]

    @staticmethod
    def __record_id() -> str:
        """Returns WARC-Record-ID (globally unique UUID) as a string."""

        return f"<urn:uuid:{uuid.uuid1()}>"
