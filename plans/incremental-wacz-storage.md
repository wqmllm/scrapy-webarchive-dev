# Implementation plan: incremental WACZ storage

Plan for [q-m/scrapy-webarchive#37](https://github.com/q-m/scrapy-webarchive/issues/37), "Investigate incremental
WACZ storage".

## Outcome of the investigation

Yes, the WACZ can be written incrementally while the spider runs, directly to object storage, without first saving
a WARC. A prototype of the core mechanism works against this repository's own readers (see
[Evidence](#evidence)).

After the change, the exporter needs locally only a spool file for the index (about 260 bytes per response) and a
few upload parts in memory. Neither grows with the size of the response bodies.

## What happens today

- `WarcFileWriter` appends every record to a `.warc.gz` file in the working directory.
- At `spider_closed`, `WaczFileCreator.create()` reads the whole WARC into memory (`write_to_zip`) and builds the
  whole WACZ in a `BytesIO` (`create_wacz_zip`). The second copy therefore lives in RAM rather than on disk: about
  1× the crawl size on disk plus 2× in memory.
- The WACZ is uploaded with one `persist_file` call. For S3 that is a single `put_object`, which S3 limits to
  5 GiB.
- `spider_closed` does not return the Deferred of the upload, so Scrapy does not wait for it explicitly.

## Target design

```
response_downloaded
  └─ WarcFileWriter      builds the record, gzips it in memory           (reactor thread)
      └─ WaczWriter      appends the bytes to the open archive/*.warc.gz ZIP entry,
          │              records offset/length for the index, updates the sha256 of the entry
          └─ sink        write-only destination: local file, S3 multipart, GCS resumable, or spool file
spider_closed
  └─ WaczWriter.close()  closes the WARC entry, writes indexes/index.cdxj and datapackage.json,
                         writes the ZIP central directory, completes the upload
```

### ZIP written to a write-only stream

The standard library can do this: `zipfile.ZipFile(sink, "w", ZIP_STORED)` on an object without `seek`/`tell`,
with entries opened through `zip_file.open(name, "w", force_zip64=True)`. Sizes and CRC go into a data descriptor
behind each entry and into the central directory at the end, so nothing has to be rewritten. This is available on
every Python version the package supports.

WARC entries stay uncompressed in the ZIP (each record is its own gzip member already), which is what makes ranged
reads from S3 possible.

### WARC records

`WarcFileWriter.write_record` uses warcio's `BufferWARCWriter` instead of reopening a file per record, and returns
the gzipped bytes along with the record. The response body is in memory at that point anyway.

### Index

Offset and length of a record are known the moment it is written, so the CDXJ line is created then, not by
re-reading the WARC afterwards. Lines go to a temporary spool file (in the system temp directory, not the working
directory) and are copied into `indexes/index.cdxj` at close.

`cdxj-indexer` stays as the reference in the tests: for the same WARC bytes, both must produce the same lines.

### `datapackage.json`

Hash and size of every entry are accumulated while its bytes pass through, instead of re-reading the ZIP.
`mainPageUrl` and `mainPageDate` are taken from the first request record when it is written.

### Sinks

| Destination | Mechanism | Local cost |
|-------------|-----------|------------|
| Local path | Write to `name.wacz.part`, rename at close, so lookups never see a half-written archive | none |
| S3 | Multipart upload through botocore: `create_multipart_upload`, `upload_part`, `complete_multipart_upload`, `abort_multipart_upload` | a few parts in memory |
| GCS | `blob.open("wb")`, a resumable upload | one chunk in memory |
| FTP, custom stores | Spool the WACZ to a temp file, call `persist_file` at close | 1× disk |

S3 allows 10,000 parts per upload, and the total size is not known up front. Parts start at 8 MiB and double after
every 1,000 parts. Archives up to about 120 GiB then never use parts larger than 64 MiB, and the scheme reaches
S3's object size limit before it runs out of parts. The initial part size becomes a setting.

### Threading and backpressure

Building records and ZIP framing is cheap and stays in the reactor thread. Uploading a part is a blocking network
call and runs on one worker thread, fed by a bounded queue of two parts. One worker keeps the parts in order.

If the queue is full, the write blocks until a part is done. That stalls the reactor briefly, but it bounds memory
and should be rare, since uploads to object storage are normally much faster than a crawl produces data. A stat
(`webarchive/exporter/upload_backpressure`) makes it visible.

`spider_closed` returns the Deferred of the final close, so Scrapy waits for the upload to complete.

## Steps

Each step is a separate pull request and leaves the package working.

### 1. Fix reading of ZIP64 archives from S3

Independent of the rest, and a fix for an existing problem: `S3ZipStorageHandler` cannot open a WACZ larger than
4 GiB today.

- `storages.py`, `_find_zip64_eocd`: the offset stored in the ZIP64 locator is absolute, do not add the locator's
  position to it.
- `zip_utils.py`, `read_zip64_extra_field`: the extra field is located behind the file name, not at `offset + 46`.
- `zip_utils.py`, `parse_central_directory`: read the local header offset from the ZIP64 extra field when the
  32-bit value is `0xFFFFFFFF`. The extra field holds uncompressed size, compressed size and header offset, in
  that order, each only if its 32-bit counterpart is `0xFFFFFFFF`.
- Tests: a central directory generated with `zipfile` for an archive larger than 4 GiB, using a sink that
  discards the data (as in `prototypes/zip64_central_directory.py`), and the S3 handler against a fake client.

### 2. Streaming WACZ writer with a local sink

- `wacz/creator.py`: replace `WaczFileCreator.create()` by a writer with `add_record()` and `close()`.
- `warc/writers.py`: return the record bytes; no file access.
- New `wacz/sinks.py` with the sink protocol (`write`, `close`, `abort`) and the local file sink.
- New index line generation in `cdxj/`.
- `extensions.py`: open the writer in `spider_opened`, close it in `spider_closed`.
- Result: no WARC on disk, no archive in memory, for local exports.

### 3. S3 multipart sink

- Multipart sink in `wacz/sinks.py`, using the client from `get_s3_client`.
- Worker thread, bounded queue, growing part size.
- On a failed part (after botocore's own retries): abort the upload and close the spider with a distinct reason.
- `spider_closed` returns the Deferred.
- New setting for the initial part size.

### 4. Remaining stores

- GCS sink.
- Spool-file fallback for FTP and for store classes without a sink.

### 5. WARC rolling (optional)

Start a new `archive/…-0000N.warc.gz` entry, with its own `warcinfo` record, when the current one reaches a
configurable size (1 GB by default, as the WARC specification recommends). `generate_warc_fname` already has a
`serial` placeholder for this, and the reader already resolves the WARC through the `filename` field of the index.

This also limits the cost of `LocalZipStorageHandler.fetch_file_part`, which decompresses from the record's offset
to the end of the WARC on every lookup.

### 6. Documentation

- `docs/settings.md`: new settings.
- `docs/usage.md`: how the export behaves, what is needed locally, what happens when the crawl is interrupted.
- `CHANGELOG.md`.

## Tests

- Round trip: export with the extension, read back with `WaczFile` through both the local and the S3 handler.
- Index parity with `cdxj-indexer` on the same WARC bytes.
- Multipart sink against a fake S3 client: part sizes, part order, completion, abort on failure.
- ZIP64 (step 1).
- `test_create_wacz` in `tests/wacz/test_wacz.py` is replaced, since `create()` goes away.

## Open decisions

1. **Interrupted crawls.** A graceful stop (`closespider`, a single Ctrl-C) still ends in a valid WACZ of what was
   crawled. A hard kill leaves an incomplete multipart upload and nothing readable, where today it leaves a WARC
   in the working directory. Proposal: accept this and document an `AbortIncompleteMultipartUpload` lifecycle
   rule for the bucket. Writing several smaller WACZ files per crawl would limit the loss, but is a larger change
   to the lookup of archives and is left for later.
2. **Upload failure during the crawl.** Proposal: abort the upload and close the spider, rather than continue
   crawling without an archive.
3. **Own multipart code or `smart_open`.** Proposal: own code on botocore, about 150 lines. `smart_open` would
   cover more backends, but it was removed as a dependency in 0.2.0 and needs boto3 instead of botocore.
4. **Sorting the index.** The index is unsorted today, while the WACZ specification expects sorted CDXJ.
   Proposal: sort at close. The sort must be stable, because `WaczFile._find_in_index` takes the last entry for a
   URL.
5. **`LastModified` on S3.** For a multipart upload S3 reports, as far as known, the time the upload was started,
   so the start of the crawl instead of the end. The `before` and `after` lookup strategies compare against this
   value. To be checked against S3 or MinIO in step 3, and documented.

## Evidence

The scripts in [`prototypes/`](prototypes/) were run against the code of this repository at `a31af1d`, with
Scrapy 2.11.2 on Python 3.12. They need the package and its dependencies installed, nothing else.

| Script | What it shows |
|--------|---------------|
| `streaming_wacz.py` | A WACZ with three WARC entries is written to a write-only sink in 64 KiB parts. `zipfile.testzip()` passes, the hashes computed while streaming match, offset, length and filename of all 150 index entries equal those of `cdxj-indexer`, and all 150 responses are read back through `LocalZipStorageHandler` and through `S3ZipStorageHandler` with ranged reads. It also shows that `cdxj-indexer` output is unsorted. |
| `zip64_central_directory.py` | `parse_central_directory` raises `ValueError` for an entry larger than 4 GiB; with the extra field position corrected, entries located past 4 GiB still get a wrong offset. |
| `zip64_s3_reader.py` | `S3ZipStorageHandler` fails in its constructor on a 4.1 GiB archive. |

Not verified: the browsertrix-crawler implementation referenced in the issue was not re-read for this plan. As far
as known it streams WARC files from disk into the upload; this plan additionally leaves out the WARC on disk.
