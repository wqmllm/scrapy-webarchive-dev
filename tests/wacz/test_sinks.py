import os
import threading
from unittest import mock

import pytest
from scrapy.settings import Settings

from scrapy_webarchive.exceptions import WaczExportException
from scrapy_webarchive.wacz.sinks import (
    GIBIBYTE,
    MEBIBYTE,
    GCSSink,
    LocalFileSink,
    S3MultipartSink,
    SpoolSink,
    create_sink,
)

from ..fakes import FakeS3Client


class TestLocalFileSink:
    def test_file_has_other_name_until_closed(self, tmp_path):
        path = tmp_path / "new" / "directory" / "example.wacz"
        sink = LocalFileSink(str(path))
        sink.write(b"some")
        sink.write(b"thing")
        sink.flush()

        assert not path.exists()
        assert os.listdir(path.parent) == ["example.wacz.part"]

        sink.close()

        assert path.read_bytes() == b"something"
        assert os.listdir(path.parent) == ["example.wacz"]

    def test_abort(self, tmp_path):
        path = tmp_path / "example.wacz"
        sink = LocalFileSink(str(path))
        sink.write(b"something")
        sink.abort()

        assert os.listdir(tmp_path) == []

    def test_cannot_seek_or_tell(self, tmp_path):
        # Makes the ZIP writer treat all destinations alike.
        sink = LocalFileSink(str(tmp_path / "example.wacz"))

        assert not hasattr(sink, "seek")
        assert not hasattr(sink, "tell")
        sink.abort()


class TestSpoolSink:
    def test_file_is_handed_to_store_on_close(self):
        stored = {}

        def persist_file(path, buf, info):
            stored[path] = buf.read()

        store = mock.Mock()
        store.persist_file.side_effect = persist_file

        sink = SpoolSink(store, "example.wacz")
        sink.write(b"some")
        sink.write(b"thing")
        store.persist_file.assert_not_called()

        results = []
        sink.close().addCallback(results.append)

        assert stored == {"example.wacz": b"something"}
        assert results == [None]

    def test_store_failure(self):
        store = mock.Mock()
        store.persist_file.side_effect = OSError("Connection lost")

        sink = SpoolSink(store, "example.wacz")
        sink.write(b"something")
        failures = []
        sink.close().addErrback(failures.append)

        assert failures[0].check(OSError)

    def test_abort(self):
        store = mock.Mock()
        sink = SpoolSink(store, "example.wacz")
        sink.write(b"something")
        sink.abort()

        store.persist_file.assert_not_called()


class SmallPartsS3Sink(S3MultipartSink):
    """Multipart upload with parts that are smaller than S3 allows, to test with little data."""

    MIN_PART_SIZE = 1
    PARTS_PER_SIZE = 3


class TestS3MultipartSink:
    @pytest.fixture
    def s3_client(self):
        return FakeS3Client()

    def test_upload(self, s3_client):
        sink = S3MultipartSink(s3_client, "bucket", "path/example.wacz", part_size=5 * MEBIBYTE, acl="private")
        data = os.urandom(12 * MEBIBYTE)

        # Written in pieces that do not line up with the parts.
        for start in range(0, len(data), 700000):
            sink.write(data[start:start + 700000])

        upload = s3_client.uploads[sink.upload_id]
        assert upload["kwargs"] == {"ACL": "private"}
        assert ("bucket", "path/example.wacz") not in s3_client.objects

        sink.finish()

        assert [len(part) for part in upload["parts"].values()] == [5 * MEBIBYTE, 5 * MEBIBYTE, 2 * MEBIBYTE]
        assert s3_client.objects[("bucket", "path/example.wacz")] == data
        assert s3_client.uploads == {}
        assert s3_client.aborted_uploads == []

    def test_upload_without_acl(self, s3_client):
        sink = S3MultipartSink(s3_client, "bucket", "example.wacz", part_size=5 * MEBIBYTE)

        assert s3_client.uploads[sink.upload_id]["kwargs"] == {}
        sink.abort()

    def test_small_file_is_single_part(self, s3_client):
        sink = S3MultipartSink(s3_client, "bucket", "example.wacz", part_size=5 * MEBIBYTE)
        sink.write(b"something")
        upload = s3_client.uploads[sink.upload_id]
        sink.finish()

        assert list(upload["parts"]) == [1]
        assert s3_client.objects[("bucket", "example.wacz")] == b"something"

    def test_empty_file(self, s3_client):
        sink = S3MultipartSink(s3_client, "bucket", "example.wacz", part_size=5 * MEBIBYTE)
        sink.finish()

        assert s3_client.objects[("bucket", "example.wacz")] == b""

    def test_part_size_grows(self, s3_client):
        sink = SmallPartsS3Sink(s3_client, "bucket", "example.wacz", part_size=2)
        data = bytes(range(60))
        sink.write(data)
        upload = s3_client.uploads[sink.upload_id]
        sink.finish()

        # Three parts of each size, the last part has what is left.
        assert [len(part) for part in upload["parts"].values()] == [2, 2, 2, 4, 4, 4, 8, 8, 8, 16, 2]
        assert s3_client.objects[("bucket", "example.wacz")] == data

    def test_part_size_allows_maximum_object_size(self, s3_client):
        sink = S3MultipartSink(s3_client, "bucket", "example.wacz", part_size=8 * MEBIBYTE)
        sizes = [sink._part_size(number) for number in range(1, 10001)]
        sink.abort()

        assert sizes[0] == sizes[999] == 8 * MEBIBYTE
        assert sizes[1000] == 16 * MEBIBYTE
        assert max(sizes) <= S3MultipartSink.MAX_PART_SIZE
        # Parts stay small for all but very large files, while 10,000 parts are enough for the largest object.
        assert sum(sizes[:4000]) > 100 * GIBIBYTE
        assert max(sizes[:4000]) == 64 * MEBIBYTE
        assert sum(sizes) > 5 * 1024 * GIBIBYTE

    def test_part_size_too_small(self, s3_client):
        with pytest.raises(ValueError, match="at least"):
            S3MultipartSink(s3_client, "bucket", "example.wacz", part_size=MEBIBYTE)

        assert s3_client.uploads == {}

    def test_abort(self, s3_client):
        sink = SmallPartsS3Sink(s3_client, "bucket", "example.wacz", part_size=2)
        sink.write(b"something")
        sink.abort()

        assert s3_client.objects == {}
        assert s3_client.uploads == {}
        assert s3_client.aborted_uploads == [sink.upload_id]

        # Aborting or finishing again does not do anything.
        sink.abort()
        sink.finish()
        assert s3_client.objects == {}
        assert s3_client.aborted_uploads == [sink.upload_id]

    def test_failed_part_fails_writing_and_finishing(self, s3_client):
        failing = threading.Event()
        upload_part = s3_client.upload_part

        def upload_part_failing(**kwargs):
            if kwargs["PartNumber"] == 2:
                failing.set()
                raise OSError("Connection lost")
            return upload_part(**kwargs)

        s3_client.upload_part = upload_part_failing
        sink = SmallPartsS3Sink(s3_client, "bucket", "example.wacz", part_size=2)
        sink.write(b"1234")
        assert failing.wait(timeout=10)

        # The failure happens in the background, and is reported at the next write once it is known.
        with pytest.raises(WaczExportException, match="Connection lost"):
            for _ in range(1000):
                sink.write(b"56")

        with pytest.raises(WaczExportException, match="Connection lost"):
            sink.finish()

        assert s3_client.objects == {}
        assert s3_client.aborted_uploads == [sink.upload_id]

    def test_failed_completion_aborts_upload(self, s3_client):
        s3_client.complete_multipart_upload = mock.Mock(side_effect=OSError("Connection lost"))
        sink = SmallPartsS3Sink(s3_client, "bucket", "example.wacz", part_size=2)
        sink.write(b"1234")

        with pytest.raises(OSError, match="Connection lost"):
            sink.finish()

        assert s3_client.objects == {}
        assert s3_client.aborted_uploads == [sink.upload_id]

    def test_writing_waits_for_upload(self, s3_client):
        release = threading.Event()
        upload_part = s3_client.upload_part

        def upload_part_slow(**kwargs):
            assert release.wait(timeout=10)
            return upload_part(**kwargs)

        s3_client.upload_part = upload_part_slow
        sink = SmallPartsS3Sink(s3_client, "bucket", "example.wacz", part_size=1)
        data = bytes(range(40))

        def write():
            sink.write(data)

        writer = threading.Thread(target=write)
        writer.start()
        writer.join(timeout=0.5)

        # The upload is held up, so writing waits instead of keeping all parts in memory.
        assert writer.is_alive()
        assert sink._queue.qsize() == sink.MAX_PENDING_PARTS

        release.set()
        writer.join(timeout=10)
        assert not writer.is_alive()
        sink.finish()

        assert sink.backpressure_count > 0
        assert s3_client.objects[("bucket", "example.wacz")] == data


class FakeBlobWriter:
    def __init__(self):
        self.chunks = []
        self.closed = False
        self.terminated = False

    def write(self, data):
        self.chunks.append(data)

    def close(self):
        self.closed = True

    def terminate(self):
        self.terminated = True


class TestGCSSink:
    @pytest.fixture
    def blob_writer(self):
        return FakeBlobWriter()

    @pytest.fixture
    def blob(self, blob_writer):
        blob = mock.Mock()
        blob.open.return_value = blob_writer
        return blob

    def test_upload(self, blob, blob_writer):
        sink = GCSSink(blob, acl="projectPrivate")
        data = os.urandom(GCSSink.PART_SIZE + 10)
        sink.write(data)
        sink.finish()

        blob.open.assert_called_once_with("wb", chunk_size=GCSSink.PART_SIZE, predefined_acl="projectPrivate")
        assert b"".join(blob_writer.chunks) == data
        assert blob_writer.closed
        assert not blob_writer.terminated

    def test_upload_without_acl(self, blob):
        sink = GCSSink(blob)
        sink.abort()

        blob.open.assert_called_once_with("wb", chunk_size=GCSSink.PART_SIZE)

    def test_abort(self, blob, blob_writer):
        sink = GCSSink(blob)
        sink.write(b"something")
        sink.abort()

        assert blob_writer.terminated
        assert not blob_writer.closed

    def test_abort_without_terminate(self, blob):
        # Older versions of google-cloud-storage cannot cancel an upload.
        blob.open.return_value = mock.Mock(spec=["write", "close"])
        sink = GCSSink(blob)
        sink.write(b"something")
        sink.abort()

        blob.open.return_value.close.assert_not_called()


class TestCreateSink:
    @pytest.mark.parametrize(
        "store_uri, path",
        [
            ("{tmp_path}/output/", "{tmp_path}/output/example.wacz"),
            ("{tmp_path}/output", "{tmp_path}/output/example.wacz"),
            ("file://{tmp_path}/output/", "{tmp_path}/output/example.wacz"),
        ],
    )
    def test_local(self, tmp_path, store_uri, path):
        sink = create_sink(mock.Mock(), store_uri.format(tmp_path=tmp_path), "example.wacz", Settings())

        assert isinstance(sink, LocalFileSink)
        assert sink.path == path.format(tmp_path=tmp_path)
        sink.abort()

    def test_s3(self):
        s3_client = FakeS3Client()
        settings = Settings({"FILES_STORE_S3_ACL": "bucket-owner-full-control", "SW_EXPORT_S3_PART_SIZE": 6 * MEBIBYTE})

        with mock.patch("scrapy_webarchive.wacz.sinks.get_s3_client", return_value=s3_client) as get_s3_client:
            sink = create_sink(mock.Mock(), "s3://bucket/some/path/", "example.wacz", settings)

        get_s3_client.assert_called_once_with(settings)
        assert isinstance(sink, S3MultipartSink)
        assert (sink.bucket, sink.key, sink.part_size) == ("bucket", "some/path/example.wacz", 6 * MEBIBYTE)
        assert s3_client.uploads[sink.upload_id]["kwargs"] == {"ACL": "bucket-owner-full-control"}
        sink.abort()

    def test_s3_defaults(self):
        s3_client = FakeS3Client()

        with mock.patch("scrapy_webarchive.wacz.sinks.get_s3_client", return_value=s3_client):
            sink = create_sink(mock.Mock(), "s3://bucket/", "example.wacz", Settings())

        assert (sink.bucket, sink.key, sink.part_size) == ("bucket", "example.wacz", 8 * MEBIBYTE)
        assert s3_client.uploads[sink.upload_id]["kwargs"] == {"ACL": "private"}
        sink.abort()

    def test_gcs(self):
        store = mock.Mock(prefix="some/path/", POLICY="projectPrivate")
        sink = create_sink(store, "gs://bucket/some/path/", "example.wacz", Settings())

        assert isinstance(sink, GCSSink)
        store.bucket.blob.assert_called_once_with("some/path/example.wacz")
        store.bucket.blob.return_value.open.assert_called_once_with(
            "wb", chunk_size=GCSSink.PART_SIZE, predefined_acl="projectPrivate"
        )
        sink.abort()

    def test_other_store(self):
        store = mock.Mock()
        sink = create_sink(store, "ftp://example.com/some/path/", "example.wacz", Settings())

        assert isinstance(sink, SpoolSink)
        assert (sink.store, sink.path) == (store, "example.wacz")
        sink.abort()
