"""
Prototype for q-m/scrapy-webarchive#37: write a WACZ to a write-only sink, without a WARC on disk.

Builds a WACZ with three WARC entries through a sink that only supports write(), then reads it back with the
standard library and with the local and S3 readers of this repository, and compares the index data collected at
write time with what cdxj-indexer produces for the same WARC bytes.
"""
import hashlib
import io
import json
import os
import sys
import tempfile
import zipfile

from cdxj_indexer.main import CDXJIndexer
from scrapy.http import Request, Response
from warcio.warcwriter import BufferWARCWriter

from scrapy_webarchive.wacz.storages import LocalZipStorageHandler, S3ZipStorageHandler
from scrapy_webarchive.wacz.wacz_file import WaczFile
from scrapy_webarchive.warc.writers import WarcFileWriter


class WriteOnlySink:
    """Unseekable sink: only write()/flush(). Collects 'parts' like a multipart upload would."""

    def __init__(self, part_size):
        self.part_size = part_size
        self.parts = []
        self.buf = bytearray()

    def write(self, data):
        self.buf += data
        while len(self.buf) >= self.part_size:
            self.parts.append(bytes(self.buf[: self.part_size]))
            del self.buf[: self.part_size]
        return len(data)

    def flush(self):
        pass

    def close(self):
        if self.buf:
            self.parts.append(bytes(self.buf))
            self.buf.clear()

    def getvalue(self):
        return b"".join(self.parts)


class HashingEntry:
    def __init__(self, zf, name):
        self.name = name
        self.fh = zf.open(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), "w", force_zip64=True)
        self.hasher = hashlib.sha256()
        self.size = 0

    def write(self, data):
        self.fh.write(data)
        self.hasher.update(data)
        self.size += len(data)

    def close(self):
        self.fh.close()
        return {"path": self.name, "hash": "sha256:" + self.hasher.hexdigest(), "bytes": self.size}


class BufWarcWriter(WarcFileWriter):
    """Reuse the repo's record construction, but capture each gzip member in memory instead of appending to disk."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.last = None

    def write_record(self, url, record_type, headers, warc_headers, content_type, content, http_line):
        from warcio.statusandheaders import StatusAndHeaders

        w = BufferWARCWriter(gzip=True, warc_version=self.WARC_VERSION)
        http_headers = StatusAndHeaders(statusline=http_line, headers=headers, is_http_request=True)
        record = w.create_warc_record(
            uri=url,
            record_type=record_type,
            payload=io.BytesIO(content),
            http_headers=http_headers,
            warc_headers=warc_headers,
            warc_content_type=content_type,
        )
        w.write_record(record)
        self.last = w.get_contents()
        return record


def main(n_per_warc=50, n_warcs=3, part_size=64 * 1024):
    sink = WriteOnlySink(part_size)
    zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True)
    resources, index_lines, warc_copies = [], [], {}

    for serial in range(n_warcs):
        fname = f"proto-20260101000000-{serial:05d}-host.warc.gz"
        entry = HashingEntry(zf, "archive/" + fname)
        writer = BufWarcWriter(collection_name="proto", warc_fname=fname)
        offset = 0
        copy = bytearray()
        for i in range(n_per_warc):
            url = f"http://example.com/{serial}/{i}?b=2&a=1"
            req = Request(url, meta={"WARC-Date": "2026-01-01T00:00:%02dZ" % (i % 60)})
            resp = Response(url, status=200, headers={"Content-Type": "text/html; charset=utf-8"}, body=os.urandom(3000))
            rec = writer.write_response(resp, req)
            member = writer.last
            # index entry built at write time, without re-reading anything
            index_lines.append((offset, len(member), fname, rec))
            entry.write(member)
            copy += member
            offset += len(member)
            writer.write_request(req, concurrent_to=rec)
            entry.write(writer.last)
            copy += writer.last
            offset += len(writer.last)
        resources.append(entry.close())
        warc_copies[fname] = bytes(copy)

    # Oracle: what does cdxj-indexer say for the very same WARC bytes?
    oracle = []
    with tempfile.TemporaryDirectory() as d:
        paths = []
        for fname, data in warc_copies.items():
            p = os.path.join(d, fname)
            open(p, "wb").write(data)
            paths.append(p)
        out = os.path.join(d, "index.cdxj")
        CDXJIndexer(output=out, inputs=paths).process_all()
        oracle = open(out).read().splitlines()

    mine = [(o, l, f) for (o, l, f, _) in index_lines]
    theirs = [(int(j["offset"]), int(j["length"]), j["filename"]) for j in (json.loads(x.split(" ", 2)[2]) for x in oracle)]
    print("index offset/length/filename identical to cdxj-indexer:", mine == theirs, len(mine))
    print("oracle sample:", oracle[0])
    print("oracle is sorted:", oracle == sorted(oracle))

    idx = HashingEntry(zf, "indexes/index.cdxj")
    idx.write(("\n".join(oracle) + "\n").encode())
    resources.append(idx.close())
    zf.writestr("datapackage.json", json.dumps({"resources": resources}))
    zf.close()
    sink.close()
    data = sink.getvalue()
    print("zip bytes:", len(data), "parts:", len(sink.parts))

    # 1. stdlib can read it
    z = zipfile.ZipFile(io.BytesIO(data))
    print("testzip:", z.testzip(), [(i.filename, i.file_size, hex(i.flag_bits)) for i in z.infolist()])
    for r in resources:
        assert hashlib.sha256(z.read(r["path"])).hexdigest() == r["hash"].split(":")[1]
    print("streamed hashes match")

    # 2. repo's local reader
    with tempfile.NamedTemporaryFile(suffix=".wacz", delete=False) as f:
        f.write(data)
    wf = WaczFile(LocalZipStorageHandler("file://" + f.name))
    rec, cdxj = wf.get_warc_from_url("http://example.com/2/7?b=2&a=1")
    print("local read:", rec.type, rec.url, cdxj.data["filename"])

    # 3. repo's S3 reader, against a fake client doing range reads
    class FakeS3:
        calls = 0

        def head_object(self, Bucket, Key):
            return {"ContentLength": len(data)}

        def get_object(self, Bucket, Key, Range):
            FakeS3.calls += 1
            a, b = Range.split("=")[1].split("-")
            return {"Body": io.BytesIO(data[int(a) : int(b) + 1])}

    wf = WaczFile(S3ZipStorageHandler("s3://bucket/x.wacz", FakeS3()))
    ok = 0
    for line in oracle:
        url = json.loads(line.split(" ", 2)[2])["url"]
        rec, cdxj = wf.get_warc_from_url(url)
        assert rec is not None and rec.url == url and rec.type == "response", url
        ok += 1
    print("s3 range reads ok:", ok)


if __name__ == "__main__":
    main()
