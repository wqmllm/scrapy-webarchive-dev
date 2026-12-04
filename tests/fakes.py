from __future__ import annotations

import io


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

    def head_object(self, Bucket, Key):
        return {"ContentLength": len(self.objects[(Bucket, Key)])}

    def get_object(self, Bucket, Key, Range):
        start, end = (int(value) for value in Range.split("=")[1].split("-"))
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)][start:end + 1])}
