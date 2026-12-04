import gzip
import hashlib
import io
import json
import zipfile

import pytest
from freezegun import freeze_time
from scrapy import __version__ as scrapy_version
from scrapy.http import Request, Response

from scrapy_webarchive import __version__ as scrapy_webarchive_version
from scrapy_webarchive.wacz.constants import WACZ_VERSION
from scrapy_webarchive.wacz.storages import LocalZipStorageHandler
from scrapy_webarchive.wacz.wacz_file import WaczFile
from scrapy_webarchive.wacz.writers import WaczFileWriter
from scrapy_webarchive.warc.writers import WarcFileWriter

from ..fakes import FakeS3Client, MemorySink, get_s3_handler

URLS = ["http://example.com/c", "http://example.com/a", "http://example.com/b?y=2&x=1"]


def _write_pages(warc_writer, urls=URLS):
    for url in urls:
        request = Request(url, meta={"WARC-Date": "2024-10-04T08:27:11Z"})
        response = Response(url, headers={"Content-Type": "text/html"}, body=f"Contents of {url}".encode())
        response_record = warc_writer.write_response(response, request)
        warc_writer.write_request(request, concurrent_to=response_record)


class TestWaczFileWriter:
    collection_name = "example"

    @pytest.fixture
    def sink(self):
        return MemorySink()

    @pytest.fixture
    def wacz_writer(self, sink):
        return WaczFileWriter(
            sink=sink,
            collection_name=self.collection_name,
            title="Testing",
            description="WACZ generated during a unit-test",
        )

    def test_write_wacz(self, sink, wacz_writer):
        warc_writer = WarcFileWriter(collection_name=self.collection_name, output=wacz_writer)
        _write_pages(warc_writer)

        # Nothing is kept back until the end: the records are in the sink right after writing.
        assert len(sink.data) > wacz_writer.warc_size > 0
        assert not sink.closed

        wacz_writer.close()
        assert sink.closed

        zip_file = zipfile.ZipFile(io.BytesIO(sink.data))
        assert zip_file.testzip() is None
        assert zip_file.namelist() == [f"archive/{warc_writer.warc_fname}", "indexes/index.cdxj", "datapackage.json"]
        assert all(info.compress_type == zipfile.ZIP_STORED for info in zip_file.infolist())

    def test_index(self, sink, wacz_writer):
        warc_writer = WarcFileWriter(collection_name=self.collection_name, output=wacz_writer)
        _write_pages(warc_writer)
        wacz_writer.close()

        zip_file = zipfile.ZipFile(io.BytesIO(sink.data))
        warc_data = zip_file.read(f"archive/{warc_writer.warc_fname}")
        lines = zip_file.read("indexes/index.cdxj").decode().splitlines()

        assert [line.split(" ")[0] for line in lines] == [
            "com,example)/a",
            "com,example)/b?x=1&y=2",
            "com,example)/c",
        ]

        # The index points at the response record for the URL.
        for line in lines:
            entry = json.loads(line.split(" ", 2)[2])
            assert entry["filename"] == warc_writer.warc_fname
            start, end = int(entry["offset"]), int(entry["offset"]) + int(entry["length"])
            record = gzip.decompress(warc_data[start:end]).decode()
            assert "WARC-Type: response" in record
            assert f"WARC-Target-URI: {entry['url']}" in record
            assert record.rstrip().endswith(f"Contents of {entry['url']}")

    @freeze_time("2024-10-04 08:27:11")
    def test_datapackage(self, sink, wacz_writer):
        warc_writer = WarcFileWriter(collection_name=self.collection_name, output=wacz_writer)
        _write_pages(warc_writer)
        wacz_writer.close()

        zip_file = zipfile.ZipFile(io.BytesIO(sink.data))
        datapackage = json.loads(zip_file.read("datapackage.json"))
        resources = datapackage.pop("resources")

        assert datapackage == {
            "profile": "data-package",
            "title": "Testing",
            "description": "WACZ generated during a unit-test",
            "created": "2024-10-04T08:27:11Z",
            "modified": "2024-10-04T08:27:11Z",
            "wacz_version": WACZ_VERSION,
            "software": f"scrapy-webarchive/{scrapy_webarchive_version}, Scrapy/{scrapy_version}",
            "mainPageUrl": "http://example.com/c",
            "mainPageDate": "2024-10-04T08:27:11Z",
        }

        assert [resource["path"] for resource in resources] == [
            f"archive/{warc_writer.warc_fname}",
            "indexes/index.cdxj",
        ]
        for resource in resources:
            contents = zip_file.read(resource["path"])
            assert resource["name"] == resource["path"].split("/")[1]
            assert resource["bytes"] == len(contents)
            assert resource["hash"] == "sha256:" + hashlib.sha256(contents).hexdigest()

    def test_default_title_and_description(self, sink):
        wacz_writer = WaczFileWriter(sink=sink, collection_name=self.collection_name)

        assert wacz_writer.title == self.collection_name
        assert self.collection_name in wacz_writer.description

    def test_empty_wacz(self, sink, wacz_writer):
        warc_writer = WarcFileWriter(collection_name=self.collection_name, output=wacz_writer)
        warc_writer.start_file()
        wacz_writer.close()

        zip_file = zipfile.ZipFile(io.BytesIO(sink.data))
        datapackage = json.loads(zip_file.read("datapackage.json"))

        assert zip_file.read("indexes/index.cdxj") == b""
        assert "mainPageUrl" not in datapackage
        assert len(datapackage["resources"]) == 2

    def test_multiple_warc_files(self, sink, wacz_writer):
        warc_writer = WarcFileWriter(collection_name=self.collection_name, output=wacz_writer, max_size=1)
        _write_pages(warc_writer)
        wacz_writer.close()

        zip_file = zipfile.ZipFile(io.BytesIO(sink.data))
        warc_names = [name for name in zip_file.namelist() if name.startswith("archive/")]
        datapackage = json.loads(zip_file.read("datapackage.json"))
        index_lines = zip_file.read("indexes/index.cdxj").decode().splitlines()
        index = [json.loads(line.split(" ", 2)[2]) for line in index_lines]

        assert len(warc_names) == 3
        assert [resource["path"] for resource in datapackage["resources"]] == warc_names + ["indexes/index.cdxj"]
        assert sorted(f"archive/{entry['filename']}" for entry in index) == sorted(warc_names)

    def test_write_record_without_warc_file(self, wacz_writer):
        with pytest.raises(ValueError, match="needs to be opened"):
            wacz_writer.write_record(record=None, data=b"record")

    def test_abort(self, sink, wacz_writer):
        warc_writer = WarcFileWriter(collection_name=self.collection_name, output=wacz_writer)
        _write_pages(warc_writer)
        size = len(sink.data)

        wacz_writer.abort()

        assert sink.aborted
        assert not sink.closed
        assert len(sink.data) == size

    def test_read_from_local_file(self, sink, wacz_writer, tmp_path):
        warc_writer = WarcFileWriter(collection_name=self.collection_name, output=wacz_writer, max_size=1)
        _write_pages(warc_writer)
        wacz_writer.close()

        wacz_path = tmp_path / "example.wacz"
        wacz_path.write_bytes(sink.data)
        wacz_file = WaczFile(LocalZipStorageHandler(f"file://{wacz_path}"))

        self._assert_pages_can_be_read(wacz_file)

    def test_read_from_s3(self, sink, wacz_writer):
        warc_writer = WarcFileWriter(collection_name=self.collection_name, output=wacz_writer, max_size=1)
        _write_pages(warc_writer)
        wacz_writer.close()

        s3_client = FakeS3Client()
        s3_client.objects[("bucket", "example.wacz")] = bytes(sink.data)
        wacz_file = WaczFile(get_s3_handler("s3://bucket/example.wacz", s3_client))

        self._assert_pages_can_be_read(wacz_file)

    def _assert_pages_can_be_read(self, wacz_file):
        assert sorted(cdxj_record.data["url"] for cdxj_record in wacz_file.iter_index()) == sorted(URLS)

        for url in URLS:
            warc_record, cdxj_record = wacz_file.get_warc_from_url(url)
            assert warc_record.type == "response"
            assert warc_record.url == url
            assert warc_record.payload.read().endswith(f"Contents of {url}".encode())
