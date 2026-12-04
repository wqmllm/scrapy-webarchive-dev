import io
import struct
import zipfile

import pytest

from scrapy_webarchive.wacz import zip_utils


def test_find_eocd():
    file_size = 100000
    data = b"A" * (file_size - 22) + zip_utils.EOCD_SIGNATURE + b"B" * 18
    eocd_offset = zip_utils.find_eocd(data)
    assert eocd_offset == file_size - 22


def test_find_eocd_not_found():
    file_size = 100000
    data = b"A" * file_size

    with pytest.raises(ValueError, match="EOCD not found in provided search range"):
        zip_utils.find_eocd(data)


def test_find_zip64_eocd():
    locator = zip_utils.ZIP64_EOCD_LOCATOR_SIGNATURE + b"\x00" * 4 + struct.pack("<Q", 12345)
    zip64_offset = zip_utils.find_zip64_eocd(locator)
    assert zip64_offset == 12345


def test_find_zip64_eocd_not_found():
    locator = b"A" * 20
    
    with pytest.raises(ValueError, match="ZIP64 EOCD Locator not found"):
        zip_utils.find_zip64_eocd(locator)


def test_parse_eocd():
    eocd = b"A" * 12 + struct.pack("<I", 4000) + struct.pack("<I", 8000)
    cd_start, cd_size = zip_utils.parse_eocd(eocd)
    assert cd_start == 8000
    assert cd_size == 4000


def test_parse_zip64_eocd():
    zip64_eocd = b"A" * 40 + struct.pack("<Q", 5000) + struct.pack("<Q", 10000)
    cd_start, cd_size = zip_utils.parse_zip64_eocd(zip64_eocd)
    assert cd_start == 10000
    assert cd_size == 5000


def test_is_zip64():
    eocd = (
        zip_utils.EOCD_SIGNATURE
        + b"A" * 4
        + struct.pack("<H", 0xFFFF)      # Number of entries on this disk (set to maximum 0xFFFF for ZIP64)
        + struct.pack("<H", 0xFFFF)      # Total number of entries (set to maximum 0xFFFF for ZIP64)
        + struct.pack("<I", 0xFFFFFFFF)  # Size of the central directory (set to maximum 0xFFFFFFFF for ZIP64)
        + struct.pack("<I", 0xFFFFFFFF)  # Offset of the central directory (set to maximum 0xFFFFFFFF for ZIP64)
    )
    assert zip_utils.is_zip64(eocd)

    eocd = (
        zip_utils.EOCD_SIGNATURE
        + b"A" * 4
        + struct.pack("<H", 100)   # Number of entries on this disk (normal value)
        + struct.pack("<H", 100)   # Total number of entries (normal value)
        + struct.pack("<I", 4000)  # Size of the central directory (normal value)
        + struct.pack("<I", 8000)  # Offset of the central directory (normal value)
    )
    assert not zip_utils.is_zip64(eocd)


def test_parse_central_directory():
    central_directory = (
        zip_utils.CD_HEADER_SIGNATURE  # 4 bytes
        + b"\x14\x00"                  # Version made by
        + b"\x14\x00"                  # Version needed to extract
        + b"\x00\x00"                  # General purpose bit flag
        + b"\x00\x00"                  # Compression method
        + b"\x00\x00"                  # File modification time
        + b"\x00\x00"                  # File modification date
        + b"A" * 4                     # CRC-32
        + struct.pack("<I", 4000)      # Compressed size
        + struct.pack("<I", 4000)      # Uncompressed size
        + struct.pack("<H", 5)         # Filename length
        + struct.pack("<H", 5)         # Extra field length
        + struct.pack("<H", 0)         # File comment length
        + struct.pack("<H", 0)         # Disk number start
        + struct.pack("<H", 0)         # Internal file attributes
        + struct.pack("<I", 0)         # External file attributes
        + struct.pack("<I", 1234)      # Relative offset of local header
        + b"hello"                     # Filename (5 bytes)
        + b"extra"                     # Extra field (5 bytes)
    )
    def mock_get_file_header_length(*args, **kwargs):
        return 46

    entries = zip_utils.parse_central_directory(central_directory, mock_get_file_header_length)

    assert entries["hello"] == {
        "header_offset": 1234,
        "file_header_length": 46,
        "compressed_size": 4000,
    }


def _central_directory(tamper):
    """Build a ZIP with two small entries, let `tamper` adjust the entry metadata, and return its central directory."""

    buffer = io.BytesIO()
    zip_file = zipfile.ZipFile(buffer, "w")
    zip_file.writestr("archive/example.warc.gz", b"x" * 10)
    zip_file.writestr("indexes/index.cdxj", b"y" * 20)
    tamper(*zip_file.filelist)
    zip_file.close()

    data = buffer.getvalue()
    eocd = data[zip_utils.find_eocd(data):]
    cd_start, cd_size = zip_utils.parse_eocd(eocd)
    return data[cd_start:cd_start + cd_size]


def test_parse_central_directory_zipfile():
    central_directory = _central_directory(lambda warc, index: None)
    entries = zip_utils.parse_central_directory(central_directory, lambda offset: 30)

    assert entries["archive/example.warc.gz"] == {"header_offset": 0, "file_header_length": 30, "compressed_size": 10}
    assert entries["indexes/index.cdxj"]["compressed_size"] == 20
    assert entries["indexes/index.cdxj"]["header_offset"] > 0


def test_parse_central_directory_zip64_size():
    large = 5 * 1024 ** 3

    def tamper(warc, index):
        warc.file_size = warc.compress_size = large

    central_directory = _central_directory(tamper)
    entries = zip_utils.parse_central_directory(central_directory, lambda offset: 30)

    assert entries["archive/example.warc.gz"]["compressed_size"] == large
    assert entries["archive/example.warc.gz"]["header_offset"] == 0
    assert entries["indexes/index.cdxj"]["compressed_size"] == 20


def test_parse_central_directory_zip64_offset():
    large = 5 * 1024 ** 3

    def tamper(warc, index):
        index.header_offset = large

    central_directory = _central_directory(tamper)
    entries = zip_utils.parse_central_directory(central_directory, lambda offset: 30)

    assert entries["archive/example.warc.gz"]["header_offset"] == 0
    assert entries["indexes/index.cdxj"] == {"header_offset": large, "file_header_length": 30, "compressed_size": 20}


def test_parse_central_directory_zip64_size_and_offset():
    large = 5 * 1024 ** 3

    def tamper(warc, index):
        index.file_size = index.compress_size = large + 1
        index.header_offset = large + 2

    central_directory = _central_directory(tamper)
    entries = zip_utils.parse_central_directory(central_directory, lambda offset: 30)

    assert entries["indexes/index.cdxj"]["compressed_size"] == large + 1
    assert entries["indexes/index.cdxj"]["header_offset"] == large + 2


def test_parse_central_directory_skips_file_comment():
    def tamper(warc, index):
        warc.comment = b"a comment"

    central_directory = _central_directory(tamper)
    entries = zip_utils.parse_central_directory(central_directory, lambda offset: 30)

    assert set(entries) == {"archive/example.warc.gz", "indexes/index.cdxj"}


def test_read_zip64_extra_field():
    placeholder = zip_utils.ZIP64_PLACEHOLDER

    # All three values are stored in the extra field.
    extra_field = struct.pack("<HHQQQ", 0x0001, 24, 5000, 4000, 3000)
    assert zip_utils.read_zip64_extra_field(extra_field, placeholder, placeholder, placeholder) == (5000, 4000, 3000)

    # Only the values that are set to the placeholder are stored, here the header offset.
    extra_field = struct.pack("<HHQ", 0x0001, 8, 3000)
    assert zip_utils.read_zip64_extra_field(extra_field, 50, 40, placeholder) == (50, 40, 3000)

    # Other extra fields can precede the ZIP64 one.
    extra_field = struct.pack("<HH", 0x5455, 5) + b"\x00" * 5 + struct.pack("<HHQQ", 0x0001, 16, 5000, 4000)
    assert zip_utils.read_zip64_extra_field(extra_field, placeholder, placeholder, 30) == (5000, 4000, 30)

    with pytest.raises(ValueError, match="ZIP64 extra field not found"):
        zip_utils.read_zip64_extra_field(struct.pack("<HH", 0x0002, 0), placeholder, placeholder, 30)

    with pytest.raises(ValueError, match="ZIP64 extra field is too short"):
        zip_utils.read_zip64_extra_field(struct.pack("<HHQ", 0x0001, 8, 5000), placeholder, placeholder, 30)
