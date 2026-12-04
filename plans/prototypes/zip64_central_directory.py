"""
Prototype for q-m/scrapy-webarchive#37: can `zip_utils.parse_central_directory` handle a WACZ larger than 4 GiB?

Writes a 4.1 GiB ZIP to a sink that discards everything except the tail (which holds the central directory), then
parses that central directory with the repo's own helpers. Needs no disk space, takes a few seconds.

Result at the time of writing:
- as-is, parsing raises `ValueError: ZIP64 extra field not found for large file size`, because
  `read_zip64_extra_field` looks for the extra field where the file name is;
- with that corrected, entries located past 4 GiB still get offset 0xFFFFFFFF, because the local header offset is
  only read as a 32-bit value.
"""
import struct
import zipfile

from scrapy_webarchive.wacz import zip_utils

TAIL_SIZE = 65536


class TailSink:
    """Write-only sink that keeps the last 64 KiB and counts how many bytes went through."""

    def __init__(self):
        self.size = 0
        self.tail = b""

    def write(self, data):
        self.size += len(data)
        self.tail = (self.tail + bytes(data[-TAIL_SIZE:]))[-TAIL_SIZE:]
        return len(data)

    def flush(self):
        pass


def build():
    sink = TailSink()
    zip_file = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True)
    chunk = bytes(64 * 1024 * 1024)

    with zip_file.open("archive/a-00000.warc.gz", "w", force_zip64=True) as fh:
        for _ in range(66):  # 4.125 GiB
            fh.write(chunk)
    with zip_file.open("archive/a-00001.warc.gz", "w", force_zip64=True) as fh:
        fh.write(b"x" * 1000)
    with zip_file.open("indexes/index.cdxj", "w", force_zip64=True) as fh:
        fh.write(b"y" * 100)

    truth = {info.filename: (info.header_offset, info.compress_size) for info in zip_file.infolist()}
    zip_file.close()
    return sink, truth


def central_directory(sink):
    base = sink.size - len(sink.tail)
    eocd_offset = zip_utils.find_eocd(sink.tail)
    assert zip_utils.is_zip64(sink.tail[eocd_offset:eocd_offset + zip_utils.EOCD_RECORD_SIZE])

    zip64_eocd_offset = zip_utils.find_zip64_eocd(sink.tail[eocd_offset - 20:eocd_offset]) - base
    zip64_eocd = sink.tail[zip64_eocd_offset:zip64_eocd_offset + zip_utils.ZIP64_EOCD_RECORD_SIZE]
    cd_start, cd_size = zip_utils.parse_zip64_eocd(zip64_eocd)
    return sink.tail[cd_start - base:cd_start - base + cd_size]


def report(parsed, truth):
    for name, expected in truth.items():
        got = (parsed[name]["header_offset"], parsed[name]["compressed_size"])
        print(f"  {name}: expected (offset, size)={expected} parsed={got} {'OK' if got == expected else 'WRONG'}")


def corrected_read_zip64_extra_field(directory, offset):
    """Like `zip_utils.read_zip64_extra_field`, but looks behind the file name, where the extra field is."""

    file_name_length = struct.unpack("<H", directory[offset + 28:offset + 30])[0]
    start = offset + 46 + file_name_length
    signature, _ = struct.unpack("<HH", directory[start:start + 4])
    assert signature == 0x0001
    return struct.unpack("<Q", directory[start + 4:start + 12])[0]


def main():
    sink, truth = build()
    directory = central_directory(sink)

    print("1. parse_central_directory as it is in the repo")
    try:
        report(zip_utils.parse_central_directory(directory, lambda offset: 0), truth)
    except ValueError as exc:
        print(f"  raised ValueError: {exc}")

    print("2. with the ZIP64 extra field read from the right position")
    zip_utils.read_zip64_extra_field = corrected_read_zip64_extra_field
    report(zip_utils.parse_central_directory(directory, lambda offset: 0), truth)


if __name__ == "__main__":
    main()
