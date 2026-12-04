"""
Prototype for q-m/scrapy-webarchive#37: can `S3ZipStorageHandler` open a WACZ larger than 4 GiB?

Builds a 4.1 GiB ZIP without storing it (only the first and last 64 KiB are kept, the middle is zeros anyway) and
serves it to the repo's S3 reader through a fake client that answers ranged reads.

Result at the time of writing: the handler fails in its constructor with
`struct.error: unpack requires a buffer of 8 bytes`, because `_find_zip64_eocd` adds the locator's own position to
the ZIP64 end-of-central-directory offset, which is already absolute.
"""
import io
import zipfile

from scrapy_webarchive.wacz.storages import S3ZipStorageHandler

EDGE_SIZE = 65536


class EdgeSink:
    """Write-only sink that keeps the first and last 64 KiB and counts how many bytes went through."""

    def __init__(self):
        self.size = 0
        self.head = b""
        self.tail = b""

    def write(self, data):
        if len(self.head) < EDGE_SIZE:
            self.head += bytes(data[:EDGE_SIZE - len(self.head)])
        self.size += len(data)
        self.tail = (self.tail + bytes(data[-EDGE_SIZE:]))[-EDGE_SIZE:]
        return len(data)

    def flush(self):
        pass


class FakeS3Client:
    def __init__(self, sink):
        self.sink = sink
        self.tail_start = sink.size - len(sink.tail)

    def head_object(self, **kwargs):
        return {"ContentLength": self.sink.size}

    def get_object(self, Bucket, Key, Range):
        start, end = (int(value) for value in Range.split("=")[1].split("-"))
        out = bytearray()

        for position in range(start, min(end, self.sink.size - 1) + 1):
            if position < len(self.sink.head):
                out.append(self.sink.head[position])
            elif position >= self.tail_start:
                out.append(self.sink.tail[position - self.tail_start])
            else:
                out.append(0)

        return {"Body": io.BytesIO(bytes(out))}


def main():
    sink = EdgeSink()
    zip_file = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True)
    chunk = bytes(64 * 1024 * 1024)

    with zip_file.open("archive/a-00000.warc.gz", "w", force_zip64=True) as fh:
        for _ in range(66):  # 4.125 GiB
            fh.write(chunk)
    with zip_file.open("indexes/index.cdxj", "w", force_zip64=True) as fh:
        fh.write(b"hello index\n")
    zip_file.close()

    try:
        handler = S3ZipStorageHandler("s3://bucket/big.wacz", FakeS3Client(sink))
        print("index read back:", handler.fetch_file("indexes/index.cdxj"))
    except Exception as exc:
        print(f"S3ZipStorageHandler failed: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
