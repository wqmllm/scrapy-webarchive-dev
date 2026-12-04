# Changelog

## [next] - xxxx-xx-xx

- Write the WACZ to its destination while the spider is running, without storing a WARC file and building the WACZ in memory first ([#37](https://github.com/q-m/scrapy-webarchive/issues/37)). See [How the WACZ archive is written](https://developers.thequestionmark.org/scrapy-webarchive/usage/#how-the-wacz-archive-is-written) - _possibly breaking change_
    - S3 exports use a multipart upload, which also lifts the limit of 5 GiB for an archive. Configure a lifecycle rule on the bucket to remove incomplete multipart uploads of crawls that were killed
    - On S3, the last modified date of an archive is now the start of the crawl, which is what `SW_WACZ_LOOKUP_STRATEGY` looks at
    - The spider is closed with the reason `wacz_export_failed` when the WACZ cannot be written
    - `WaczFileCreator` is replaced by `WaczFileWriter`, and `WarcFileWriter` writes to that instead of to disk
- Start a new WARC file in the WACZ after 1 GB, configurable with `SW_WARC_MAX_SIZE`
- Sort the index of the WACZ. When crawling with `SW_WACZ_CRAWL`, responses of a newly written WACZ come in that order, no longer in the order they were crawled in
- Add `SW_EXPORT_S3_PART_SIZE`
- Fix reading WACZ archives larger than 4 GiB from S3
- Fix slow reading from large local WACZ archives, where everything after a response in its WARC file was read too

## [0.5.3] - 2026-06-18

- Make headers case-insensitive ([#45](https://github.com/q-m/scrapy-webarchive/issues/45))

## [0.5.2] - 2026-03-13

- Filter out revisits

## [0.5.1] - 2026-03-12

- Fix mismatch between crawling from local storage vs. S3

## [0.5.0] - 2026-03-11

- Add `archive_regexp`, `archive_blacklist_regexp`; remove `archive_disallow_regexp` ([#39](https://github.com/q-m/scrapy-webarchive/issues/39)) - _possibly breaking change_
- Ignore unrecognized index entries ([#38](https://github.com/q-m/scrapy-webarchive/issues/38))
- Fix reading compressed index files ([#42](https://github.com/q-m/scrapy-webarchive/issues/42))

## [0.4.1] - 2025-11-17

- Fix for getting spider name in different scrapy versions

## [0.4.0] - 2025-02-28

### Changed

- Make `WARC/1.1` the default in the `WarcFileWriter` ([#28](https://github.com/q-m/scrapy-webarchive/pull/28)) ([`3569600`](https://github.com/q-m/scrapy-webarchive/commit/3569600))

### Added

- Introduced special meta key for WARC metadata during crawling/exporting ([#31](https://github.com/q-m/scrapy-webarchive/pull/31)) ([`f836f02`](https://github.com/q-m/scrapy-webarchive/commit/f836f02))
- Added example spider for testing purposes
- Document differences between URIs
- Settings to run a spider against previously generated archives ([#32](https://github.com/q-m/scrapy-webarchive/pull/31)) ([`f28e966`](https://github.com/q-m/scrapy-webarchive/commit/f28e966))


## [0.3.0] - 2025-01-10

### Changed

- Change `_check_configuration_prerequisites` logic in `WaczExporter`


## [0.2.0] - 2025-01-10

### Changed

- Adjusted logic to always use downloader middleware when `SW_WACZ_SOURCE_URI` is configured

### Removed

- Removed the unused `smart-open` dependency


## [0.1.0] - 2025-01-10

:seedling: Initial release.
