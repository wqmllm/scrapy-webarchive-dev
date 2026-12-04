from __future__ import annotations

import logging
import os
from io import BytesIO

from scrapy import Spider, signals
from scrapy.crawler import Crawler
from scrapy.exceptions import NotConfigured
from scrapy.http.request import Request
from scrapy.http.response import Response
from scrapy.pipelines.files import FSFilesStore, FTPFilesStore, GCSFilesStore, S3FilesStore
from scrapy.pipelines.media import MediaPipeline
from scrapy.settings import Settings
from scrapy.utils.log import failure_to_exc_info
from twisted.internet.defer import Deferred
from twisted.python.failure import Failure
from typing_extensions import Any, Dict, Protocol, Self, Tuple, Type, Union, cast

from scrapy_webarchive.constants import TIMESTAMP_DT_FORMAT, WARC_DT_FORMAT, WEBARCHIVE_META_KEY
from scrapy_webarchive.exceptions import WaczExportException
from scrapy_webarchive.models import WarcMetadata
from scrapy_webarchive.utils import (
    get_archive_uri_template_dt_variables,
    get_formatted_dt_string,
    get_scheme_from_uri,
    is_uri_directory,
)
from scrapy_webarchive.wacz.sinks import WaczSink, create_sink
from scrapy_webarchive.wacz.writers import WaczFileWriter
from scrapy_webarchive.warc.writers import WarcFileWriter

logger = logging.getLogger(__name__)


class FilesStoreProtocol(Protocol):
    # This protocol will be introduced by Scrapy at a later stage. Once that happens we can drop this bit.
    # For now we implement it ourselves to improve type hints for the stores.
    def __init__(self, basedir: str): 
        ...

    def persist_file(
        self,
        path: str,
        buf: BytesIO,
        info: MediaPipeline.SpiderInfo,
        meta: Union[Dict[str, Any], None] = None,
        headers: Union[Dict[str, str], None] = None,
    ) -> Union[Deferred[Any], None]: 
        ...


class WaczExporter:
    """
    WACZ exporter extension that writes spider requests/responses as WARC records to a WACZ.

    The WACZ is written to its destination while the spider is running, and completed when the spider closes.
    """

    CLOSE_REASON = "wacz_export_failed"
    DEFAULT_WARC_MAX_SIZE = 1000 * 1000 * 1000

    STORE_SCHEMES: Dict[str, Type[FilesStoreProtocol]] = {
        "": FSFilesStore,
        "file": FSFilesStore,
        "s3": S3FilesStore,
        "gs": GCSFilesStore,
        "ftp": FTPFilesStore,
    }

    def __init__(self, settings: Settings, crawler: Crawler) -> None:
        self.settings = settings
        
        # Check configuration prerequisites
        self._check_configuration_prerequisites()

        self.stats = crawler.stats
        self.crawler = crawler
        self.spider_name = crawler.spidercls.name if hasattr(crawler.spidercls, "name") else crawler.spider.name

        # Get the store URI and configure the WACZ filename
        self.store_uri, self.wacz_fname = self._retrieve_store_uri_and_wacz_fname()

        # Initialize the store. The sink and writers follow when the spider opens, as they start writing right away.
        self.store: FilesStoreProtocol = self._get_store(self.store_uri)
        self.sink: Union[WaczSink, None] = None
        self.wacz_writer: Union[WaczFileWriter, None] = None
        self.writer: Union[WarcFileWriter, None] = None
        self._failed = False

    def _check_configuration_prerequisites(self) -> None:
        """raises NotConfigured if essential settings or middleware configurations are incorrect."""
        
        if not self.settings.get("SW_EXPORT_URI"):
            raise NotConfigured("Missing SW_EXPORT_URI setting.")
        
        if any(
            [
                self.settings.get("SW_WACZ_SOURCE_URI"),
                self.settings.get("SW_WACZ_LOOKUP_STRATEGY"),
                self.settings.get("SW_WACZ_LOOKUP_TARGET"),
            ]
        ):
            raise NotConfigured("WACZ exporter is disabled when scraping from a WACZ archive.")

    def _retrieve_store_uri_and_wacz_fname(self) -> Tuple[str, str]:
        """Sets up the export URI based on configuration and spider context."""

        export_uri = self.settings["SW_EXPORT_URI"].format(
            spider=self.spider_name,
            **get_archive_uri_template_dt_variables(),
        )

        if is_uri_directory(export_uri):
            return export_uri, f"{self.spider_name}-{get_formatted_dt_string(format=TIMESTAMP_DT_FORMAT)}.wacz"
        else:
            export_uri, wacz_fname = os.path.split(export_uri)
            return f"{export_uri}/", wacz_fname

    def _get_store(self, store_uri: str) -> FilesStoreProtocol:
        store_cls = self.STORE_SCHEMES[get_scheme_from_uri(store_uri)]
        return store_cls(store_uri)

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        assert crawler.stats

        try:
            exporter = cls.from_settings(crawler.settings, crawler)
        except AttributeError:
            exporter = cls(crawler.settings, crawler)

        crawler.signals.connect(exporter.response_downloaded, signal=signals.response_downloaded)
        crawler.signals.connect(exporter.spider_closed, signal=signals.spider_closed)
        crawler.signals.connect(exporter.spider_opened, signal=signals.spider_opened)
        return exporter
    
    @classmethod
    def from_settings(cls, settings: Settings, crawler: Crawler):
        """
        Store configuration is based on the images/files pipeline from Scrapy. See:
        https://github.com/scrapy/scrapy/blob/d4709e41047e794c9e39968f61c5abbcddf825c4/scrapy/pipelines/images.py#L94-L116
        """

        s3store: Type[S3FilesStore] = cast(Type[S3FilesStore], cls.STORE_SCHEMES["s3"])
        s3store.AWS_ACCESS_KEY_ID = settings["AWS_ACCESS_KEY_ID"]
        s3store.AWS_SECRET_ACCESS_KEY = settings["AWS_SECRET_ACCESS_KEY"]
        s3store.AWS_SESSION_TOKEN = settings["AWS_SESSION_TOKEN"]
        s3store.AWS_ENDPOINT_URL = settings["AWS_ENDPOINT_URL"]
        s3store.AWS_REGION_NAME = settings["AWS_REGION_NAME"]
        s3store.AWS_USE_SSL = settings["AWS_USE_SSL"]
        s3store.AWS_VERIFY = settings["AWS_VERIFY"]
        s3store.POLICY = settings["FILES_STORE_S3_ACL"]

        gcs_store: Type[GCSFilesStore] = cast(Type[GCSFilesStore], cls.STORE_SCHEMES["gs"])
        gcs_store.GCS_PROJECT_ID = settings["GCS_PROJECT_ID"]
        gcs_store.POLICY = settings["FILES_STORE_GCS_ACL"] or None

        ftp_store: Type[FTPFilesStore] = cast(Type[FTPFilesStore], cls.STORE_SCHEMES["ftp"])
        ftp_store.FTP_USERNAME = settings["FTP_USER"]
        ftp_store.FTP_PASSWORD = settings["FTP_PASSWORD"]
        ftp_store.USE_ACTIVE_MODE = settings.getbool("FEED_STORAGE_FTP_ACTIVE")

        return cls(settings=settings, crawler=crawler)

    def spider_opened(self, spider: Spider) -> None:
        try:
            self.sink = create_sink(self.store, self.store_uri, self.wacz_fname, self.settings)
            self.wacz_writer = WaczFileWriter(
                sink=self.sink,
                collection_name=self.spider_name,
                title=self.settings["SW_WACZ_TITLE"],
                description=self.settings["SW_WACZ_DESCRIPTION"],
            )
            self.writer = WarcFileWriter(
                collection_name=self.spider_name,
                output=self.wacz_writer,
                robotstxt_obey=self.settings.getbool("ROBOTSTXT_OBEY"),
                max_size=self.settings.getint("SW_WARC_MAX_SIZE", self.DEFAULT_WARC_MAX_SIZE),
            )
            self.writer.start_file()
        except Exception:
            # The spider cannot be closed at this point yet, that happens at the first response.
            self._export_failed()

    def response_downloaded(self, response: Response, request: Request, spider: Spider) -> None:
        if self._failed:
            self._close_spider(spider)
            return

        if self.writer is None:
            return

        request.meta["WARC-Date"] = get_formatted_dt_string(format=WARC_DT_FORMAT)

        try:
            # Write response WARC record
            response_record = self.writer.write_response(response, request)
            self.stats.inc_value("webarchive/exporter/response_written", spider=spider)
            self.stats.inc_value(
                f"webarchive/exporter/writer_status_count/{response_record.http_headers.get_statuscode()}", 
                spider=spider,
            )

            # Write request WARC record
            self.writer.write_request(request, concurrent_to=response_record)
            self.stats.inc_value("webarchive/exporter/request_written", spider=spider)
        except (WaczExportException, OSError):
            self._export_failed()
            self._close_spider(spider)
            return

        warc_metadata = WarcMetadata(
            action="write",
            record_id=response_record.rec_headers.get_header('WARC-Record-ID'),
            wacz_uri=self.export_uri,
        )
        request.meta[WEBARCHIVE_META_KEY] = warc_metadata.to_dict()

    def spider_closed(self, spider: Spider) -> Union[Deferred, None]:
        if self._failed or self.wacz_writer is None:
            return None

        try:
            # For some destinations completing the WACZ takes a while, Scrapy waits for the returned Deferred.
            closing = self.wacz_writer.close()
        except Exception:
            self._export_failed()
            return None

        backpressure_count = getattr(self.sink, "backpressure_count", 0)
        if backpressure_count:
            self.stats.set_value("webarchive/exporter/upload_backpressure", backpressure_count, spider=spider)

        if closing is not None:
            closing.addErrback(self._closing_failed)

        return closing

    def _closing_failed(self, failure: Failure) -> None:
        """Called when the WACZ could not be completed at its destination. The sink has cleaned up by then."""

        logger.error("Failed to write WACZ to %s", self.export_uri, exc_info=failure_to_exc_info(failure))
        self._failed = True
        self.stats.set_value("webarchive/exporter/failed", True)

    def _export_failed(self) -> None:
        """Give up on the export after an error (to be called while handling it), and discard what was written."""

        logger.error("Failed to write WACZ to %s, the export is aborted", self.export_uri, exc_info=True)
        self._failed = True
        self.stats.set_value("webarchive/exporter/failed", True)

        try:
            if self.wacz_writer is not None:
                self.wacz_writer.abort()
            elif self.sink is not None:
                self.sink.abort()
        except Exception:
            logger.error("Failed to discard the incomplete WACZ at %s", self.export_uri, exc_info=True)

    def _close_spider(self, spider: Spider) -> None:
        """Stop the crawl, as there is no use in continuing it without being able to archive."""

        engine = getattr(self.crawler, "engine", None)

        if engine is not None:
            engine.close_spider(spider, reason=self.CLOSE_REASON)

    @property
    def export_uri(self) -> str:
        return os.path.join(self.store_uri, self.wacz_fname)
