import struct

from typing_extensions import Tuple

CD_HEADER_SIGNATURE = b"\x50\x4B\x01\x02"
EOCD_SIGNATURE = b"\x50\x4B\x05\x06"
EOCD_RECORD_SIZE = 22
ZIP64_EOCD_SIGNATURE = b"\x50\x4B\x06\x06"
ZIP64_EOCD_LOCATOR_SIGNATURE = b"\x50\x4B\x06\x07"
ZIP64_EOCD_RECORD_SIZE = 56
ZIP64_EXTRA_FIELD_ID = 0x0001
ZIP64_PLACEHOLDER = 0xFFFFFFFF


def find_eocd(search_range: bytes) -> int:
    """Find the End of Central Directory (EOCD) in the byte range."""

    eocd_offset = search_range.rfind(EOCD_SIGNATURE)
    
    if eocd_offset == -1:
        raise ValueError("EOCD not found in provided search range")

    return eocd_offset


def find_zip64_eocd(locator: bytes) -> int:
    """Find the ZIP64 End of Central Directory (EOCD)."""

    if locator[:4] != ZIP64_EOCD_LOCATOR_SIGNATURE:
        raise ValueError("ZIP64 EOCD Locator not found")

    return struct.unpack("<Q", locator[8:16])[0]


def parse_eocd(eocd: bytes) -> tuple:
    """Parse the standard EOCD record."""

    cd_size = struct.unpack("<I", eocd[12:16])[0]
    cd_start = struct.unpack("<I", eocd[16:20])[0]

    return cd_start, cd_size


def parse_zip64_eocd(zip64_eocd: bytes) -> tuple:
    """Parse the ZIP64 End of Central Directory (EOCD) record."""

    cd_size = struct.unpack("<Q", zip64_eocd[40:48])[0]
    cd_start = struct.unpack("<Q", zip64_eocd[48:56])[0]

    return cd_start, cd_size


def parse_central_directory(central_directory: bytes, get_file_header_length):
    """Parse the Central Directory and return a list of file metadata."""

    entries = {}
    offset = 0

    while offset < len(central_directory):
        signature = central_directory[offset:offset + 4]
        if signature != CD_HEADER_SIGNATURE:
            break

        compressed_size, uncompressed_size = struct.unpack("<II", central_directory[offset + 20:offset + 28])
        file_name_length, extra_field_length, file_comment_length = struct.unpack(
            "<HHH", central_directory[offset + 28:offset + 34]
        )
        header_offset = struct.unpack("<I", central_directory[offset + 42:offset + 46])[0]

        file_name_start = offset + 46
        extra_field_start = file_name_start + file_name_length
        file_name = central_directory[file_name_start:extra_field_start].decode("utf-8")

        # Sizes and offsets that do not fit in 32 bits are stored in the ZIP64 extra field instead.
        if ZIP64_PLACEHOLDER in (compressed_size, uncompressed_size, header_offset):
            extra_field = central_directory[extra_field_start:extra_field_start + extra_field_length]
            _, compressed_size, header_offset = read_zip64_extra_field(
                extra_field, uncompressed_size, compressed_size, header_offset
            )

        entries[file_name] = {
            "header_offset": header_offset,
            "file_header_length": get_file_header_length(header_offset),
            "compressed_size": compressed_size,
        }
        offset += 46 + file_name_length + extra_field_length + file_comment_length

    return entries


def read_zip64_extra_field(
    extra_field: bytes, uncompressed_size: int, compressed_size: int, header_offset: int
) -> Tuple[int, int, int]:
    """
    Resolve the values of a central directory entry that are stored in its ZIP64 extra field.

    Takes the extra field data of the entry and its 32-bit values. The ZIP64 extra field holds a 64-bit value for
    each of them that is set to 0xFFFFFFFF, in the order uncompressed size, compressed size, header offset.
    Returns these three with the placeholders replaced.
    """

    position = 0

    while position + 4 <= len(extra_field):
        field_id, field_size = struct.unpack("<HH", extra_field[position:position + 4])
        field_data = extra_field[position + 4:position + 4 + field_size]

        if field_id == ZIP64_EXTRA_FIELD_ID:
            values = []
            data_position = 0

            for value in (uncompressed_size, compressed_size, header_offset):
                if value == ZIP64_PLACEHOLDER:
                    if data_position + 8 > len(field_data):
                        raise ValueError("ZIP64 extra field is too short for the large file size or offset")
                    value = struct.unpack("<Q", field_data[data_position:data_position + 8])[0]
                    data_position += 8
                values.append(value)

            return values[0], values[1], values[2]

        position += 4 + field_size

    raise ValueError("ZIP64 extra field not found for large file size or offset")


def is_zip64(eocd):
    """Determine if the EOCD indicates a ZIP64 format."""

    if eocd[:4] != EOCD_SIGNATURE:
        raise ValueError("EOCD signature not found")

    total_entries_on_disk = struct.unpack('<H', eocd[10:12])[0]
    total_entries = struct.unpack('<H', eocd[8:10])[0]
    central_dir_size = struct.unpack('<I', eocd[12:16])[0]
    central_dir_offset = struct.unpack('<I', eocd[16:20])[0]

    # Check for ZIP64 overflow indicators
    return any([
        total_entries_on_disk == 0xFFFF,
        total_entries == 0xFFFF,
        central_dir_size == 0xFFFFFFFF,
        central_dir_offset == 0xFFFFFFFF,
    ])
