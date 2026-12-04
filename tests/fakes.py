from __future__ import annotations

import io
from unittest import mock

from scrapy_webarchive.wacz.sinks import WaczSink
from scrapy_webarchive.wacz.storages import S3ZipStorageHandler


class SparseBytes:
    """Bytes that start with a run of zeros that is not actually stored, to mimic very large objects."""

    def __init__(self, zeros: int, data: bytes):
        self.zeros = zeros
        self.data = data

    def __len__(self) -> int:
        return self.zeros + len(self.data)

    def __getitem__(self, key: slice) -> bytes:
        start, stop, _ = key.indices(len(self))
        zeros = bytes(max(0, min(stop, self.zeros) - start))
        return zeros + self.data[max(0, start - self.zeros):max(0, stop - self.zeros)]


class FakeS3Client:
    """In-memory stand-in for the botocore S3 client, limited to the calls scrapy-webarchive makes."""

    def __init__(self):
        self.objects = {}
        self.uploads = {}
        self.aborted_uploads = []

    def head_object(self, Bucket, Key):
        return {"ContentLength": len(self.objects[(Bucket, Key)])}

    def get_object(self, Bucket, Key, Range):
        start, end = (int(value) for value in Range.split("=")[1].split("-"))
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)][start:end + 1])}

    def create_multipart_upload(self, Bucket, Key, **kwargs):
        upload_id = f"upload-{len(self.uploads) + len(self.aborted_uploads) + 1}"
        self.uploads[upload_id] = {"bucket": Bucket, "key": Key, "kwargs": kwargs, "parts": {}}
        return {"UploadId": upload_id}

    def upload_part(self, Bucket, Key, UploadId, PartNumber, Body):
        upload = self.uploads[UploadId]
        assert (upload["bucket"], upload["key"]) == (Bucket, Key)
        upload["parts"][PartNumber] = bytes(Body)
        return {"ETag": f'"etag-{PartNumber}"'}

    def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload):
        upload = self.uploads.pop(UploadId)
        assert (upload["bucket"], upload["key"]) == (Bucket, Key)
        # Like S3, require all parts to be listed in order with the ETag they were given.
        assert MultipartUpload["Parts"] == [
            {"ETag": f'"etag-{number}"', "PartNumber": number} for number in range(1, len(upload["parts"]) + 1)
        ]
        self.objects[(Bucket, Key)] = b"".join(upload["parts"][number] for number in sorted(upload["parts"]))

    def abort_multipart_upload(self, Bucket, Key, UploadId):
        upload = self.uploads.pop(UploadId)
        assert (upload["bucket"], upload["key"]) == (Bucket, Key)
        self.aborted_uploads.append(UploadId)


def get_s3_handler(uri: str, s3_client: FakeS3Client) -> S3ZipStorageHandler:
    """Create a storage handler for a WACZ on (fake) S3, which does not need botocore to be installed."""

    with mock.patch("scrapy_webarchive.wacz.storages.is_botocore_available", return_value=True):
        return S3ZipStorageHandler(uri, s3_client)


class MemorySink(WaczSink):
    """Sink that keeps the WACZ file in memory."""

    def __init__(self):
        self.data = bytearray()
        self.closed = False
        self.aborted = False

    def write(self, data):
        assert not self.closed and not self.aborted
        self.data += data
        return len(data)

    def close(self):
        self.closed = True

    def abort(self):
        self.aborted = True


class FakeWarcOutput:
    """Collects the WARC files that a `WarcFileWriter` writes."""

    def __init__(self):
        self.files = {}
        self.records = []
        # The data of each record, in the form in which it is stored in the WARC file.
        self.record_data = []
        self.warc_fname = None

    def open_warc(self, warc_fname):
        self.warc_fname = warc_fname
        self.files[warc_fname] = b""

    def write_record(self, record, data):
        self.files[self.warc_fname] += data
        self.records.append(record)
        self.record_data.append(data)

    @property
    def warc_size(self):
        return len(self.files[self.warc_fname])
