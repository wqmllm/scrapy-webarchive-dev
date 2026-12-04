from __future__ import annotations

import logging
import os
import queue
import tempfile
import threading
from abc import ABC, abstractmethod
from urllib.parse import urlparse

from scrapy.settings import Settings
from twisted.internet.defer import Deferred, maybeDeferred
from twisted.internet.threads import deferToThread
from typing_extensions import TYPE_CHECKING, Any, Dict, List, Optional, Union

from scrapy_webarchive.exceptions import WaczExportException
from scrapy_webarchive.utils import get_scheme_from_uri
from scrapy_webarchive.wacz.storages import get_s3_client

if TYPE_CHECKING:
    from scrapy_webarchive.extensions import FilesStoreProtocol

logger = logging.getLogger(__name__)

MEBIBYTE = 1024 * 1024
GIBIBYTE = 1024 * MEBIBYTE


class WaczSink(ABC):
    """
    Destination of a WACZ file that is written from start to end, while the spider is running.

    A sink deliberately has no `seek` or `tell`. Data that was written cannot be changed anymore, which is what
    allows it to be sent off (and forgotten locally) right away.
    """

    @abstractmethod
    def write(self, data: bytes) -> int:
        """Append data to the file. Raises `WaczExportException` or `OSError` when the file cannot be stored."""

    def flush(self) -> None:
        """Present for file-like behaviour. Data is only guaranteed to be stored after `close`."""

    @abstractmethod
    def close(self) -> Union[Deferred, None]:
        """
        Complete the file, after which it is available at its destination. When the result is a Deferred, the file
        is available once that fires.
        """

    @abstractmethod
    def abort(self) -> None:
        """Stop writing and remove what was stored so far. To be used instead of `close`."""


class LocalFileSink(WaczSink):
    """
    Writes the WACZ file to the local filesystem.

    The file has a different name while it is being written, so that an incomplete file is never mistaken for an
    archive that can be crawled from.
    """

    PARTIAL_SUFFIX = ".part"

    def __init__(self, path: str) -> None:
        self.path = path
        self.partial_path = path + self.PARTIAL_SUFFIX

        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._file = open(self.partial_path, "wb")

    def write(self, data: bytes) -> int:
        return self._file.write(data)

    def flush(self) -> None:
        self._file.flush()

    def close(self) -> None:
        self._file.close()
        os.replace(self.partial_path, self.path)

    def abort(self) -> None:
        self._file.close()

        try:
            os.remove(self.partial_path)
        except FileNotFoundError:
            pass


class SpoolSink(WaczSink):
    """
    Writes the WACZ file to a temporary file, and hands that to the files store when closing.

    For destinations that can only store a file as a whole. Needs as much disk space as the size of the WACZ file.
    """

    def __init__(self, store: FilesStoreProtocol, path: str) -> None:
        self.store = store
        self.path = path
        self._file = tempfile.TemporaryFile()

    def write(self, data: bytes) -> int:
        return self._file.write(data)

    def close(self) -> Deferred:
        def cleanup(result: Any) -> Any:
            self._file.close()
            return result

        self._file.seek(0)
        # Stores expect an in-memory buffer here, but only depend on it being a file opened for reading.
        deferred = maybeDeferred(self.store.persist_file, path=self.path, buf=self._file, info=None)  # type: ignore[arg-type]
        return deferred.addBoth(cleanup)

    def abort(self) -> None:
        self._file.close()


class UploadSink(WaczSink):
    """
    Base class for sinks that upload the WACZ file in parts, while it is being written.

    Data is collected into parts, which a single worker thread uploads in the order of writing. The thread that
    writes is thus not held up by the upload, unless it produces data faster than can be uploaded: only a limited
    number of parts is kept in memory, and writing waits when that number is reached.
    """

    MAX_PENDING_PARTS = 2

    def __init__(self, part_size: int) -> None:
        self.part_size = part_size
        # Number of times that writing had to wait for an upload.
        self.backpressure_count = 0

        self._buffer = bytearray()
        self._parts_queued = 0
        self._queue: queue.Queue[Union[bytes, None]] = queue.Queue(maxsize=self.MAX_PENDING_PARTS)
        self._worker: Union[threading.Thread, None] = None
        self._error: Union[BaseException, None] = None
        self._done = False

    @abstractmethod
    def _upload_part(self, number: int, data: bytes) -> None:
        """Upload a part. Called from the worker thread, in order, with `number` starting at 1."""

    @abstractmethod
    def _complete_upload(self) -> None:
        """Turn the uploaded parts into the final file."""

    @abstractmethod
    def _abort_upload(self) -> None:
        """Remove the uploaded parts."""

    def _part_size(self, number: int) -> int:
        """The size of part `number`."""

        return self.part_size

    def write(self, data: bytes) -> int:
        self._raise_on_error()
        self._buffer += data

        part_size = self._part_size(self._parts_queued + 1)
        while len(self._buffer) >= part_size:
            self._queue_part(bytes(self._buffer[:part_size]))
            del self._buffer[:part_size]
            part_size = self._part_size(self._parts_queued + 1)

        return len(data)

    def close(self) -> Deferred:
        return deferToThread(self.finish)

    def finish(self) -> None:
        """Upload what is left and complete the file. Returns when that is done, which can take a while."""

        if self._done:
            return

        try:
            self._raise_on_error()
            if self._buffer or not self._parts_queued:
                self._queue_part(bytes(self._buffer))
                self._buffer.clear()
            self._stop_worker()
            self._raise_on_error()
            self._complete_upload()
        except Exception:
            self.abort()
            raise

        self._done = True

    def abort(self) -> None:
        if self._done:
            return

        # Makes the worker skip the parts that are still waiting.
        self._error = self._error or WaczExportException("Upload of the WACZ file was aborted")
        self._buffer.clear()
        self._stop_worker()
        self._done = True
        self._abort_upload_logged()

    def _raise_on_error(self) -> None:
        if self._error is not None:
            raise WaczExportException(f"Upload of the WACZ file failed: {self._error}") from self._error

    def _queue_part(self, data: bytes) -> None:
        if self._worker is None:
            self._worker = threading.Thread(target=self._upload_parts, name="wacz-upload", daemon=True)
            self._worker.start()

        try:
            self._queue.put_nowait(data)
        except queue.Full:
            self.backpressure_count += 1
            self._queue.put(data)

        self._parts_queued += 1

    def _upload_parts(self) -> None:
        """Body of the worker thread. Keeps taking parts after an error, so that the writing side never blocks."""

        number = 0

        while True:
            data = self._queue.get()

            if data is None:
                return

            if self._error is not None:
                continue

            number += 1
            try:
                self._upload_part(number, data)
            except Exception as exc:
                self._error = exc
                logger.error("Failed to upload part %d of the WACZ file", number, exc_info=True)

    def _stop_worker(self) -> None:
        if self._worker is not None:
            self._queue.put(None)
            self._worker.join()
            self._worker = None

    def _abort_upload_logged(self) -> None:
        try:
            self._abort_upload()
        except Exception:
            logger.error("Failed to remove the incomplete upload of the WACZ file", exc_info=True)


class S3MultipartSink(UploadSink):
    """
    Writes the WACZ file to S3 with a multipart upload.

    An upload has at most 10,000 parts, while the size of the file is not known when it starts. For that reason the
    part size doubles every 1,000 parts, which keeps parts small for small files and allows files up to the maximum
    object size of S3.
    """

    MIN_PART_SIZE = 5 * MEBIBYTE
    MAX_PART_SIZE = 5 * GIBIBYTE
    PARTS_PER_SIZE = 1000

    def __init__(self, s3_client: Any, bucket: str, key: str, part_size: int, acl: Optional[str] = None) -> None:
        if part_size < self.MIN_PART_SIZE:
            raise ValueError(f"Part size of an S3 upload must be at least {self.MIN_PART_SIZE} bytes, got {part_size}")

        super().__init__(part_size=part_size)
        self.s3_client = s3_client
        self.bucket = bucket
        self.key = key
        self._parts: List[Dict[str, Any]] = []

        extra = {"ACL": acl} if acl else {}
        response = self.s3_client.create_multipart_upload(Bucket=self.bucket, Key=self.key, **extra)
        self.upload_id = response["UploadId"]

    def _part_size(self, number: int) -> int:
        return min(self.part_size * 2 ** ((number - 1) // self.PARTS_PER_SIZE), self.MAX_PART_SIZE)

    def _upload_part(self, number: int, data: bytes) -> None:
        response = self.s3_client.upload_part(
            Bucket=self.bucket,
            Key=self.key,
            UploadId=self.upload_id,
            PartNumber=number,
            Body=data,
        )
        self._parts.append({"ETag": response["ETag"], "PartNumber": number})

    def _complete_upload(self) -> None:
        self.s3_client.complete_multipart_upload(
            Bucket=self.bucket,
            Key=self.key,
            UploadId=self.upload_id,
            MultipartUpload={"Parts": self._parts},
        )

    def _abort_upload(self) -> None:
        self.s3_client.abort_multipart_upload(Bucket=self.bucket, Key=self.key, UploadId=self.upload_id)


class GCSSink(UploadSink):
    """Writes the WACZ file to Google Cloud Storage with a resumable upload."""

    # Resumable uploads require a multiple of 256 KiB.
    PART_SIZE = 8 * MEBIBYTE

    def __init__(self, blob: Any, acl: Optional[str] = None) -> None:
        super().__init__(part_size=self.PART_SIZE)

        extra = {"predefined_acl": acl} if acl else {}
        self._writer = blob.open("wb", chunk_size=self.PART_SIZE, **extra)

    def _upload_part(self, number: int, data: bytes) -> None:
        self._writer.write(data)

    def _complete_upload(self) -> None:
        self._writer.close()

    def _abort_upload(self) -> None:
        terminate = getattr(self._writer, "terminate", None)

        if terminate is None:
            logger.warning(
                "This version of google-cloud-storage cannot cancel an upload, an incomplete WACZ file may be stored"
            )
        else:
            terminate()


def create_sink(store: FilesStoreProtocol, store_uri: str, wacz_fname: str, settings: Settings) -> WaczSink:
    """Returns the sink to write the WACZ file `wacz_fname` in the directory `store_uri`."""

    scheme = get_scheme_from_uri(store_uri)

    if scheme in ("", "file"):
        directory = store_uri.split("://", 1)[1] if "://" in store_uri else store_uri
        return LocalFileSink(os.path.join(directory, wacz_fname))

    if scheme == "s3":
        parsed_uri = urlparse(store_uri, allow_fragments=False)
        return S3MultipartSink(
            s3_client=get_s3_client(settings),
            bucket=parsed_uri.netloc,
            key=parsed_uri.path.lstrip("/") + wacz_fname,
            part_size=settings.getint("SW_EXPORT_S3_PART_SIZE", 8 * MEBIBYTE),
            acl=settings.get("FILES_STORE_S3_ACL"),
        )

    if scheme == "gs":
        blob = store.bucket.blob(store.prefix + wacz_fname)  # type: ignore[attr-defined]
        return GCSSink(blob, acl=getattr(store, "POLICY", None))

    return SpoolSink(store, wacz_fname)
