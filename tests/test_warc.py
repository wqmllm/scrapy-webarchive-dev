import gzip
import socket
from io import BytesIO

import pytest
from freezegun import freeze_time
from scrapy.http import HtmlResponse
from scrapy.http.request import Request
from scrapy.http.response import Response
from warc.warc import WARCRecord
from warcio.recordloader import ArcWarcRecordLoader

from scrapy_webarchive.cdxj.models import CdxjRecord
from scrapy_webarchive.exceptions import WaczMiddlewareException
from scrapy_webarchive.warc.transformers import record_transformer
from scrapy_webarchive.warc.utils import generate_warc_fname
from scrapy_webarchive.warc.writers import WarcFileWriter

from .fakes import FakeWarcOutput


@freeze_time("2024-10-04 08:27:11")
def test_generate_warc_fname(monkeypatch):
    prefix = "example"
    monkeypatch.setattr(socket, "gethostname", lambda: "example.local")
    assert generate_warc_fname(prefix) == "example-20241004082711-00000-example.warc.gz"
    assert generate_warc_fname(prefix, serial=12) == "example-20241004082711-00012-example.warc.gz"


@pytest.fixture
def warc_record_response():
    payload = (
        b"HTTP/1.0 200\r\nContent-Length: 11064\r\nDate: Mon, 07 Oct 2024 09:58:44 GMT\r\nContent-Type: text/html; "
        b"charset=utf-8\r\nStrict-Transport-Security: max-age=0; includeSubDomains; preload\r\n\r\n<!DOCTYPE html>\n"
        b"<html lang=\"en\">Welcome to scrapy-webarchive!</html>"
    )
    return WARCRecord(payload=payload, headers={"WARC-Target-URI": "http://example.com"})


@pytest.fixture
def warc_record_request():
    return WARCRecord(payload=b"Welcome to scrapy-webarchive!", headers={"WARC-Type": "request"}) 


class TestWarcRecordTransformer:
    def test_request_for_record(self):
        record = CdxjRecord(
            wacz_file=None,
            surt="com,example)/index",
            host="example",
            data={
                "url": "http://example.com", 
                "mime": "text/html", 
                "status": "200", 
                "digest": "sha1:AA7J5JETQ4H7GG22MU2NCAUO6LM2EPEU", 
                "length": "2302", 
                "offset": "384", 
                "filename": "example-20241007095844-00000-BA92-CKXFG4FF6H.warc.gz",
            }
        )
        
        request = record_transformer.request_for_record(record)
        assert isinstance(request, Request)
        assert request.url == "http://example.com"
        assert request.method == "GET"

    def test_response_for_record_invalid_response_type(self, warc_record_request):
        request = Request("http://example.com")
        with pytest.raises(WaczMiddlewareException):
            record_transformer.response_for_record(warc_record_request, request)

    def test_response_for_record(self, warc_record_response):
        request = Request("http://example.com")
        response = record_transformer.response_for_record(warc_record_response, request)
        assert isinstance(response, HtmlResponse)
        assert response.url == "http://example.com"
        assert response.status == 200
        assert response.body == b'<!DOCTYPE html>\n<html lang="en">Welcome to scrapy-webarchive!</html>'


UTF8_PAYLOAD = u'\
HTTP/1.0 200 OK\r\n\
Content-Type: text/plain; charset="UTF-8"\r\n\
Content-Disposition: attachment; filename="example.txt"\r\n\
Custom-Header: somevalue\r\n\
Unicode-Header: %F0%9F%93%81%20text%20%F0%9F%97%84%EF%B8%8F\r\n\
\r\n\
some\n\
text'

content_length = len(UTF8_PAYLOAD.encode('utf-8'))

UTF8_RECORD = u'\
WARC/1.0\r\n\
WARC-Type: response\r\n\
WARC-Record-ID: <urn:uuid:12345678-feb0-11e6-8f83-68a86d1772ce>\r\n\
WARC-Target-URI: http://example.com/\r\n\
WARC-Date: 2000-01-01T00:00:00Z\r\n\
WARC-Payload-Digest: sha1:B6QJ6BNJ3R4B23XXMRKZKHLPGJY2VE4O\r\n\
WARC-Block-Digest: sha1:KMUABC6URWIQ7QXCZDQ5FS6WIBBFRORR\r\n\
Content-Type: application/http; msgtype=response\r\n\
Content-Length: {0}\r\n\
\r\n\
{1}\r\n\
\r\n\
'.format(content_length, UTF8_PAYLOAD)


class TestWarcFileWriter:
    collection_name = "example"

    def setup_method(self):
        self.output = FakeWarcOutput()
        self.writer = WarcFileWriter(collection_name=self.collection_name, output=self.output, robotstxt_obey=True)

    def _warc_data(self):
        """Uncompressed contents of the WARC file that is being written."""

        return gzip.decompress(self.output.files[self.writer.warc_fname]).decode()

    @freeze_time("2024-10-04 08:27:11")
    def test_write_warcinfo_record(self, monkeypatch):
        monkeypatch.setattr(socket, "gethostname", lambda: "example.local")
        self.writer.start_file()
        warcinfo = self._warc_data()

        assert self.writer.warc_fname == "example-20241004082711-00000-example.warc.gz"
        assert "WARC/1.0" in warcinfo
        assert "WARC-Type: warcinfo" in warcinfo
        assert "WARC-Record-ID:" in warcinfo
        assert "WARC-Filename: example-20241004082711-00000-example.warc.gz" in warcinfo
        assert "Content-Type: application/warc-fields" in warcinfo
        assert f"isPartOf: {self.collection_name}" in warcinfo
        assert "robots: obey" in warcinfo

    def test_write_warcrequest_record(self):
        request = Request("http://www.example.com", meta={'WARC-Date': '2000-01-01T00:00:00Z'})
        warc_response_record = ArcWarcRecordLoader().parse_record_stream(BytesIO(UTF8_RECORD.encode('utf-8')))
        self.writer.write_request(request=request, concurrent_to=warc_response_record)
        warc_request_record = self._warc_data()

        assert 'WARC/1.1' in warc_request_record
        assert 'WARC-Type: request' in warc_request_record
        assert 'WARC-Record-ID:' in warc_request_record
        assert 'WARC-Concurrent-To: <urn:uuid:12345678-feb0-11e6-8f83-68a86d1772ce>' in warc_request_record
        assert 'Content-Type: application/http; msgtype=request' in warc_request_record

    def test_write_warcresponse_record(self):
        request = Request("http://www.example.com", meta={'WARC-Date': '2000-01-01T00:00:00Z'})
        response = Response("http://www.example.com")
        self.writer.write_response(request=request, response=response)
        warc_response_record = self._warc_data()

        assert 'WARC/1.1' in warc_response_record
        assert 'WARC-Type: response' in warc_response_record
        assert 'WARC-Record-ID:' in warc_response_record
        assert 'Content-Type: application/http; msgtype=response' in warc_response_record

    def test_first_record_starts_file_with_warcinfo(self):
        request = Request("http://www.example.com", meta={'WARC-Date': '2000-01-01T00:00:00Z'})
        self.writer.write_response(request=request, response=Response("http://www.example.com"))

        assert [record.rec_type for record in self.output.records] == ["warcinfo", "response"]

    def test_single_file_without_max_size(self):
        request = Request("http://www.example.com", meta={'WARC-Date': '2000-01-01T00:00:00Z'})

        for _ in range(3):
            response_record = self.writer.write_response(request=request, response=Response("http://www.example.com"))
            self.writer.write_request(request=request, concurrent_to=response_record)

        assert len(self.output.files) == 1

    def test_new_file_when_max_size_is_reached(self):
        writer = WarcFileWriter(collection_name=self.collection_name, output=self.output, max_size=1)
        request = Request("http://www.example.com", meta={'WARC-Date': '2000-01-01T00:00:00Z'})

        for _ in range(3):
            response_record = writer.write_response(request=request, response=Response("http://www.example.com"))
            writer.write_request(request=request, concurrent_to=response_record)

        # Every file starts with a warcinfo record, and a request is in the same file as its response.
        assert [record.rec_type for record in self.output.records] == ["warcinfo", "response", "request"] * 3
        assert len(self.output.files) == 3
        assert sorted(fname.split("-")[2] for fname in self.output.files) == ["00000", "00001", "00002"]
        for fname, data in self.output.files.items():
            warc_data = gzip.decompress(data).decode()
            assert f"WARC-Filename: {fname}" in warc_data
            assert warc_data.count("WARC-Type: response") == 1
            assert warc_data.count("WARC-Type: request") == 1
