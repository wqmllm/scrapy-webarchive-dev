import gzip
import json
import os
import zipfile
from unittest import mock

import pytest
from freezegun import freeze_time
from scrapy import Spider
from scrapy.exceptions import NotConfigured
from scrapy.http import Request, Response
from scrapy.pipelines.files import FSFilesStore, FTPFilesStore, GCSFilesStore, S3FilesStore
from scrapy.utils.test import get_crawler
from twisted.internet.defer import Deferred

from scrapy_webarchive.exceptions import WaczExportException
from scrapy_webarchive.extensions import WaczExporter
from scrapy_webarchive.models import WarcMetadata
from scrapy_webarchive.wacz.sinks import LocalFileSink
from scrapy_webarchive.wacz.storages import LocalZipStorageHandler
from scrapy_webarchive.wacz.wacz_file import WaczFile


class QuotesSpider(Spider):
    name = "quotes"


def _get_extension(settings_dict):
    crawler = get_crawler(spidercls=QuotesSpider, settings_dict=settings_dict)
    crawler.spider = crawler._create_spider()
    return WaczExporter.from_crawler(crawler), crawler


def _download(extension, crawler, url, status=200):
    request = Request(url)
    response = Response(url, status=status, headers={"Content-Type": "text/html"}, body=f"Contents of {url}".encode())
    extension.response_downloaded(response, request, crawler.spider)
    return request


class TestWaczExporterExtension:
    def test_archive_export_uri_invalid_raises_not_configured(self):
        crawler = get_crawler(settings_dict={})
        with pytest.raises(NotConfigured):
            WaczExporter.from_crawler(crawler)

    @mock.patch('scrapy_webarchive.extensions.S3FilesStore.__init__', return_value=None)
    @mock.patch('scrapy_webarchive.extensions.GCSFilesStore.__init__', return_value=None)
    @mock.patch('scrapy_webarchive.extensions.FTPFilesStore.__init__', return_value=None)
    @mock.patch('scrapy_webarchive.extensions.FSFilesStore.__init__', return_value=None)
    def test_get_store(self, *args):
        crawler = get_crawler(settings_dict={"SW_EXPORT_URI": "/tmp/scrapy-webarchive/wacz/"})
        crawler.spider = crawler._create_spider("quotes")
        extension = WaczExporter.from_crawler(crawler)
        assert isinstance(extension.store, FSFilesStore)
    
        crawler = get_crawler(settings_dict={"SW_EXPORT_URI": "s3://scrapy-webarchive/wacz/"})
        crawler.spider = crawler._create_spider("quotes")
        extension = WaczExporter.from_crawler(crawler)
        assert isinstance(extension.store, S3FilesStore)

        crawler = get_crawler(settings_dict={"SW_EXPORT_URI": "gs://scrapy-webarchive/wacz/"})
        crawler.spider = crawler._create_spider("quotes")
        extension = WaczExporter.from_crawler(crawler)
        assert isinstance(extension.store, GCSFilesStore)

        crawler = get_crawler(settings_dict={"SW_EXPORT_URI": "ftp://scrapy-webarchive/wacz/"})
        crawler.spider = crawler._create_spider("quotes")
        extension = WaczExporter.from_crawler(crawler)
        assert isinstance(extension.store, FTPFilesStore)

    @freeze_time("2024-10-04 08:27:11")
    @mock.patch('scrapy_webarchive.extensions.FSFilesStore.__init__', return_value=None)
    def test_export_uri(self, *args):
        extension, _ = _get_extension({"SW_EXPORT_URI": "/tmp/scrapy-webarchive/{spider}/"})
        assert extension.export_uri == "/tmp/scrapy-webarchive/quotes/quotes-20241004082711.wacz"

        extension, _ = _get_extension({"SW_EXPORT_URI": "/tmp/scrapy-webarchive/{year}/archive-{timestamp}.wacz"})
        assert extension.export_uri == "/tmp/scrapy-webarchive/2024/archive-20241004082711.wacz"

    def test_response_downloaded(self):
        crawler = get_crawler(settings_dict={"SW_EXPORT_URI": "/tmp/scrapy-webarchive/wacz/"})
        crawler.spider = crawler._create_spider("quotes")
        extension = WaczExporter.from_crawler(crawler)
        extension.writer = mock.Mock()

        # Call the method under test
        request = Request("http://example.com")
        response = Response(request.url)
        extension.response_downloaded(response, request, crawler.spider)

        # Verify that the WARC date was set in request meta
        assert "WARC-Date" in request.meta

        # Verify that the response and request were written to the WARC file
        extension.writer.write_response.assert_called_once()
        extension.writer.write_request.assert_called_once()

        # Verify that the stats were incremented correctly
        assert extension.stats._stats['webarchive/exporter/response_written'] == 1
        assert extension.stats._stats['webarchive/exporter/request_written'] == 1

    def test_export(self, tmp_path):
        extension, crawler = _get_extension({
            "SW_EXPORT_URI": f"{tmp_path}/{{spider}}/archive.wacz",
            "SW_WACZ_TITLE": "Testing",
            "ROBOTSTXT_OBEY": True,
        })
        wacz_path = tmp_path / "quotes" / "archive.wacz"

        extension.spider_opened(crawler.spider)

        # The WACZ is written while the spider is running, under a different name.
        assert isinstance(extension.sink, LocalFileSink)
        assert os.listdir(wacz_path.parent) == ["archive.wacz.part"]

        requests = [
            _download(extension, crawler, "http://example.com/"),
            _download(extension, crawler, "http://example.com/missing", status=404),
        ]

        # Nothing else is written, in particular not to the working directory.
        assert os.listdir(wacz_path.parent) == ["archive.wacz.part"]
        assert not wacz_path.exists()

        assert extension.spider_closed(crawler.spider) is None
        assert os.listdir(wacz_path.parent) == ["archive.wacz"]

        # The archive can be crawled from.
        wacz_file = WaczFile(LocalZipStorageHandler(f"file://{wacz_path}"))
        for request in requests:
            warc_record, cdxj_record = wacz_file.get_warc_from_url(request.url)
            assert warc_record.payload.read().endswith(f"Contents of {request.url}".encode())

            # The request refers to the record that was written for its response.
            warc_metadata = WarcMetadata(**request.meta["webarchive_warc"])
            assert warc_metadata.action == "write"
            assert warc_metadata.record_id == warc_record["WARC-Record-ID"]
            assert warc_metadata.wacz_uri == str(wacz_path)

        with zipfile.ZipFile(wacz_path) as zip_file:
            datapackage = json.loads(zip_file.read("datapackage.json"))
            warc_name = [name for name in zip_file.namelist() if name.startswith("archive/")][0]
            warc_data = gzip.decompress(zip_file.read(warc_name))

        assert datapackage["title"] == "Testing"
        assert datapackage["mainPageUrl"] == "http://example.com/"
        assert warc_name.startswith("archive/quotes-")

        stats = crawler.stats.get_stats()
        assert stats["webarchive/exporter/response_written"] == 2
        assert stats["webarchive/exporter/request_written"] == 2
        assert stats["webarchive/exporter/writer_status_count/200"] == 1
        assert stats["webarchive/exporter/writer_status_count/404"] == 1
        assert "webarchive/exporter/failed" not in stats
        assert b"robots: obey" in warc_data

    def test_export_with_multiple_warc_files(self, tmp_path):
        extension, crawler = _get_extension({"SW_EXPORT_URI": f"{tmp_path}/archive.wacz", "SW_WARC_MAX_SIZE": 1})

        extension.spider_opened(crawler.spider)
        for number in range(3):
            _download(extension, crawler, f"http://example.com/{number}")
        extension.spider_closed(crawler.spider)

        with zipfile.ZipFile(tmp_path / "archive.wacz") as zip_file:
            # A warcinfo record was written at opening, so each response is in a WARC file of its own.
            assert len([name for name in zip_file.namelist() if name.startswith("archive/")]) == 4

        wacz_file = WaczFile(LocalZipStorageHandler(f"file://{tmp_path}/archive.wacz"))
        assert len(list(wacz_file.iter_index())) == 3

    def test_export_without_responses(self, tmp_path):
        extension, crawler = _get_extension({"SW_EXPORT_URI": f"{tmp_path}/archive.wacz"})

        extension.spider_opened(crawler.spider)
        extension.spider_closed(crawler.spider)

        wacz_file = WaczFile(LocalZipStorageHandler(f"file://{tmp_path}/archive.wacz"))
        assert list(wacz_file.iter_index()) == []

    def test_spider_closed_returns_deferred_of_sink(self, tmp_path):
        extension, crawler = _get_extension({"SW_EXPORT_URI": f"{tmp_path}/archive.wacz"})
        extension.spider_opened(crawler.spider)

        # Destinations that need time to complete the archive return a Deferred, which Scrapy waits for.
        deferred = Deferred()
        extension.sink.close = mock.Mock(return_value=deferred)
        extension.sink.backpressure_count = 3

        assert extension.spider_closed(crawler.spider) is deferred
        assert crawler.stats.get_value("webarchive/exporter/upload_backpressure") == 3

        deferred.callback(None)
        assert "webarchive/exporter/failed" not in crawler.stats.get_stats()

    def test_failure_of_deferred_at_closing(self, tmp_path):
        extension, crawler = _get_extension({"SW_EXPORT_URI": f"{tmp_path}/archive.wacz"})
        extension.spider_opened(crawler.spider)

        deferred = Deferred()
        extension.sink.close = mock.Mock(return_value=deferred)
        results = []
        extension.spider_closed(crawler.spider).addBoth(results.append)

        deferred.errback(WaczExportException("Upload failed"))

        # The failure is logged and counted, it is not passed on to Scrapy as an error of the extension itself.
        assert results == [None]
        assert crawler.stats.get_value("webarchive/exporter/failed") is True

    @pytest.mark.parametrize("exception", [WaczExportException("Upload failed"), OSError("No space left on device")])
    def test_failure_while_writing_aborts_export_and_closes_spider(self, tmp_path, exception):
        extension, crawler = _get_extension({"SW_EXPORT_URI": f"{tmp_path}/archive.wacz"})
        crawler.engine = mock.Mock()

        extension.spider_opened(crawler.spider)
        _download(extension, crawler, "http://example.com/")

        with mock.patch.object(extension.sink, "write", side_effect=exception):
            request = _download(extension, crawler, "http://example.com/failing")

        crawler.engine.close_spider.assert_called_once_with(crawler.spider, reason="wacz_export_failed")
        assert "webarchive_warc" not in request.meta
        assert crawler.stats.get_value("webarchive/exporter/failed") is True
        assert os.listdir(tmp_path) == []

        # Responses that still come in are ignored, and closing the spider does not complete the archive.
        request = _download(extension, crawler, "http://example.com/later")
        assert "webarchive_warc" not in request.meta
        assert extension.spider_closed(crawler.spider) is None
        assert os.listdir(tmp_path) == []
        assert crawler.stats.get_value("webarchive/exporter/response_written") == 1

    def test_other_failure_while_writing_does_not_abort_export(self, tmp_path):
        extension, crawler = _get_extension({"SW_EXPORT_URI": f"{tmp_path}/archive.wacz"})
        crawler.engine = mock.Mock()
        extension.spider_opened(crawler.spider)

        # Like before, a response that cannot be turned into a record is skipped.
        request = Request("http://example.com/failing")
        response = Response(request.url, headers={"X-Invalid": b"\xff"})
        with pytest.raises(UnicodeDecodeError):
            extension.response_downloaded(response, request, crawler.spider)

        _download(extension, crawler, "http://example.com/")
        extension.spider_closed(crawler.spider)

        crawler.engine.close_spider.assert_not_called()
        wacz_file = WaczFile(LocalZipStorageHandler(f"file://{tmp_path}/archive.wacz"))
        assert [cdxj_record.data["url"] for cdxj_record in wacz_file.iter_index()] == ["http://example.com/"]

    def test_failure_at_opening_closes_spider_at_first_response(self, tmp_path):
        extension, crawler = _get_extension({"SW_EXPORT_URI": f"{tmp_path}/archive.wacz"})
        crawler.engine = mock.Mock()

        with mock.patch("scrapy_webarchive.extensions.create_sink", side_effect=OSError("Permission denied")):
            extension.spider_opened(crawler.spider)

        crawler.engine.close_spider.assert_not_called()
        assert crawler.stats.get_value("webarchive/exporter/failed") is True

        _download(extension, crawler, "http://example.com/")

        crawler.engine.close_spider.assert_called_once_with(crawler.spider, reason="wacz_export_failed")
        assert extension.spider_closed(crawler.spider) is None
        assert os.listdir(tmp_path) == []

    def test_failure_at_closing_aborts_export(self, tmp_path):
        extension, crawler = _get_extension({"SW_EXPORT_URI": f"{tmp_path}/archive.wacz"})
        extension.spider_opened(crawler.spider)
        _download(extension, crawler, "http://example.com/")

        with mock.patch.object(extension.sink, "write", side_effect=OSError("No space left on device")):
            assert extension.spider_closed(crawler.spider) is None

        assert crawler.stats.get_value("webarchive/exporter/failed") is True
        assert os.listdir(tmp_path) == []
