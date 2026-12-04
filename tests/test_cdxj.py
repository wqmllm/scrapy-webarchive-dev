import json

import pytest
from scrapy.http import Request, Response

from scrapy_webarchive.cdxj.indexers import CdxjIndexWriter, write_cdxj_index
from scrapy_webarchive.cdxj.models import CdxjRecord
from scrapy_webarchive.warc.writers import WarcFileWriter

from .fakes import FakeWarcOutput


def test_cdxj_record_valid():
    # Sample valid CDXJ line
    valid_cdxj_line = "com,example)/index 20241003000000 {\"url\": \"http://example.com/index\", \"status\": \"200\"}"
    
    # Create a CdxjRecord object
    record = CdxjRecord.from_cdxline(valid_cdxj_line, wacz_file=None)
    
    # Test extracted data from the CDXJ line
    assert record.surt == "com,example)/index"
    assert record.host == "com,example"
    assert record.path == "/index"
    assert record.year == "2024"
    assert record.month == "10"
    assert record.day == "03"
    assert record.data == {"url": "http://example.com/index", "status": "200"}
    assert record.datetime == "20241003000000"
    assert str(record)


def test_cdxj_record_invalid_format():
    # Invalid CDXJ line (missing date)
    invalid_cdxj_line = "com,example)/index {\"url\": \"http://example.com/index\", \"status\": \"200\"}"
    
    # Test that the invalid line raises returns None
    assert CdxjRecord.from_cdxline(invalid_cdxj_line, wacz_file=None) is None


def test_cdxj_record_invalid_json_data():
    # Invalid JSON in CDXJ line
    invalid_cdxj_line = "com,example)/index 20241003000000 {\"url\": \"http://example.com/index\", \"status\": \"200\""
    
    # Test that the invalid JSON returns None
    assert CdxjRecord.from_cdxline(invalid_cdxj_line, wacz_file=None) is None


def test_cdxj_record_empty_line():
    # Test that an empty line returns None
    assert CdxjRecord.from_cdxline('', wacz_file=None) is None


def test_cdxj_record_no_data_field():
    # CDXJ line with no data field
    no_data_cdxj_line = "com,example)/index 20241003000000"
    
    # Test that no data field returns None
    assert CdxjRecord.from_cdxline(no_data_cdxj_line, wacz_file=None) is None


def test_cdxj_record_urn_pageinfo():
    # CDXJ line starting with urn:pageinfo
    url = "urn:pageinfo:https://example.com/index"
    pageinfo_cdxj_line = url + " 20241003000000 {\"url\": \"" + url + "\" }"

    # Test that the urn:pageinfo line returns None
    assert CdxjRecord.from_cdxline(pageinfo_cdxj_line, wacz_file=None) is None


def _write_responses(urls, dates=None):
    """Write a response for each URL to a WARC, returning the output it was written to and the response records."""

    output = FakeWarcOutput()
    writer = WarcFileWriter(collection_name="example", output=output)
    records = []

    for number, url in enumerate(urls):
        request = Request(url, meta={"WARC-Date": dates[number] if dates else "2024-10-04T08:27:11Z"})
        response = Response(url, headers={"Content-Type": "text/html; charset=utf-8"}, body=f"page {number}".encode())
        records.append(writer.write_response(response, request))

    return output, records


class TestCdxjIndexWriter:
    def test_same_lines_as_cdxj_indexer(self, tmp_path):
        urls = ["http://example.com/b?y=2&x=1", "https://www.example.com/", "http://example.com/a"]
        output, _ = _write_responses(urls)

        # Add all records that were written, at their location in the WARC file.
        index_writer = CdxjIndexWriter()
        offset = 0
        for record, data in zip(output.records, output.record_data):
            index_writer.add(record, offset=offset, length=len(data), filename=output.warc_fname)
            offset += len(data)

        # The reference is the index that is created by reading the WARC file.
        warc_path = tmp_path / output.warc_fname
        warc_path.write_bytes(output.files[output.warc_fname])
        write_cdxj_index(output=str(tmp_path / "index.cdxj"), inputs=[str(warc_path)])
        expected = (tmp_path / "index.cdxj").read_text().splitlines(keepends=True)

        assert len(expected) == 3
        assert sorted(line.decode() for line in index_writer) == sorted(expected)

    def test_only_indexes_responses(self):
        output, _ = _write_responses(["http://example.com/"])
        warcinfo, response = output.records
        index_writer = CdxjIndexWriter()

        assert not index_writer.add(warcinfo, offset=0, length=10, filename="example.warc.gz")
        assert index_writer.add(response, offset=10, length=20, filename="example.warc.gz")
        assert len(list(index_writer)) == 1

    def test_lines_are_sorted(self):
        _, records = _write_responses(["http://example.com/c", "http://example.com/a", "http://example.org/b"])
        index_writer = CdxjIndexWriter()

        for record in records:
            index_writer.add(record, offset=0, length=1, filename="example.warc.gz")

        keys = [line.split(b" ")[0] for line in index_writer]
        assert keys == [b"com,example)/a", b"com,example)/c", b"org,example)/b"]

    @pytest.mark.parametrize("max_lines_in_memory", [1, 2, 3, 100])
    def test_lines_are_sorted_when_moved_to_files(self, max_lines_in_memory):
        urls = [f"http://example.com/{letter}" for letter in "hcfaebgd"]
        _, records = _write_responses(urls)
        index_writer = CdxjIndexWriter(max_lines_in_memory=max_lines_in_memory)

        for record in records:
            index_writer.add(record, offset=0, length=1, filename="example.warc.gz")

        keys = [line.split(b" ")[0].decode() for line in index_writer]
        index_writer.close()

        assert keys == [f"com,example)/{letter}" for letter in "abcdefgh"]

    @pytest.mark.parametrize("max_lines_in_memory", [1, 2, 100])
    def test_same_url_keeps_order_of_writing(self, max_lines_in_memory):
        # The reader takes the last entry for a URL as the most relevant one.
        urls = ["http://example.com/same", "http://example.com/other", "http://example.com/same"]
        dates = ["2024-10-04T08:27:11Z"] * 3
        _, records = _write_responses(urls + urls, dates + ["2024-10-04T08:27:10Z"] * 3)
        index_writer = CdxjIndexWriter(max_lines_in_memory=max_lines_in_memory)

        for offset, record in enumerate(records):
            index_writer.add(record, offset=offset, length=1, filename="example.warc.gz")

        same = [json.loads(line.split(b" ", 2)[2]) for line in index_writer if line.startswith(b"com,example)/same ")]
        index_writer.close()

        # Sorted on timestamp first, where the earlier timestamp was written last. Then in order of writing.
        assert [entry["offset"] for entry in same] == ["3", "5", "0", "2"]

