import gzip
import zipfile

import pytest

from scrapy_webarchive.wacz.storages import LocalZipStorageHandler, S3ZipStorageHandler

from ..fakes import FakeS3Client, SparseBytes, get_s3_handler


class OffsetSink:
    """Write-only file that reports a position as if `offset` bytes had been written before."""

    def __init__(self, offset: int):
        self.offset = offset
        self.data = bytearray()

    def write(self, data):
        self.data += data
        return len(data)

    def tell(self):
        return self.offset + len(self.data)

    def flush(self):
        pass


def _s3_handler(offset: int) -> S3ZipStorageHandler:
    """Create a handler for a ZIP that is located `offset` bytes into an object on (fake) S3."""

    sink = OffsetSink(offset)
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED) as zip_file:
        zip_file.writestr("archive/example.warc.gz", gzip.compress(b"first") + gzip.compress(b"second"))
        zip_file.writestr("indexes/index.cdxj", b"plain index")
        zip_file.writestr("indexes/index.cdxj.gz", gzip.compress(b"compressed index"))

    s3_client = FakeS3Client()
    s3_client.objects[("bucket", "path/archive.wacz")] = SparseBytes(offset, bytes(sink.data))
    return get_s3_handler("s3://bucket/path/archive.wacz", s3_client)


# The second case has all entries, the central directory and the end of central directory located beyond 4 GiB,
# which requires the ZIP64 format.
@pytest.mark.parametrize("offset", [0, 5 * 1024 ** 3])
class TestS3ZipStorageHandler:
    def test_fetch_file(self, offset):
        handler = _s3_handler(offset)

        assert handler.fetch_file("indexes/index.cdxj") == b"plain index"
        assert handler.fetch_file("indexes/index.cdxj.gz") == b"compressed index"

    def test_fetch_file_part(self, offset):
        handler = _s3_handler(offset)
        first, second = gzip.compress(b"first"), gzip.compress(b"second")

        assert handler.fetch_file_part("archive/example.warc.gz", 0, len(first)) == b"first"
        assert handler.fetch_file_part("archive/example.warc.gz", len(first), len(second)) == b"second"

    def test_fetch_missing_file(self, offset):
        handler = _s3_handler(offset)

        with pytest.raises(FileNotFoundError):
            handler.fetch_file("indexes/missing.cdxj")

    def test_header_offsets(self, offset):
        handler = _s3_handler(offset)

        assert handler.zip_metadata["archive/example.warc.gz"]["header_offset"] == offset
        assert all(metadata["header_offset"] >= offset for metadata in handler.zip_metadata.values())


class TestLocalZipStorageHandler:
    @pytest.fixture
    def handler(self, tmp_path):
        with zipfile.ZipFile(tmp_path / "archive.wacz", "w", zipfile.ZIP_STORED) as zip_file:
            zip_file.writestr("archive/example.warc.gz", gzip.compress(b"first") + gzip.compress(b"second"))
            zip_file.writestr("archive/example.warc", b"firstsecond")
            zip_file.writestr("indexes/index.cdxj", b"plain index")
            zip_file.writestr("indexes/index.cdxj.gz", gzip.compress(b"compressed index"))

        return LocalZipStorageHandler(f"file://{tmp_path}/archive.wacz")

    def test_fetch_file(self, handler):
        assert handler.fetch_file("indexes/index.cdxj") == b"plain index"
        assert handler.fetch_file("indexes/index.cdxj.gz") == b"compressed index"

    def test_fetch_file_part(self, handler):
        first, second = gzip.compress(b"first"), gzip.compress(b"second")

        # Just the requested part, without what follows it in the file.
        assert handler.fetch_file_part("archive/example.warc.gz", 0, len(first)) == b"first"
        assert handler.fetch_file_part("archive/example.warc.gz", len(first), len(second)) == b"second"
        assert handler.fetch_file_part("archive/example.warc", 0, 5) == b"first"
        assert handler.fetch_file_part("archive/example.warc", 5, 6) == b"second"

    def test_fetch_missing_file(self, handler):
        with pytest.raises(FileNotFoundError):
            handler.fetch_file("indexes/missing.cdxj")

        with pytest.raises(FileNotFoundError):
            handler.fetch_file_part("archive/missing.warc.gz", 0, 10)

    def test_missing_zip(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            LocalZipStorageHandler(f"file://{tmp_path}/missing.wacz")
