# Usage

The general use for this plugin is separated in two parts, exporting and crawling.

1. **Exporting**; Run your spider with the extension to generate and export a WACZ file. This WACZ archive can be used in future crawls to retrieve historical data or simply to decrease the load on the website when your spider has changed but needs to run on the same data.
2. **Crawling**; Re-run your spider on an WACZ archive that was generated previously. This time we will not be generating a new WACZ archive but simply retrieve each reponse from the WACZ instead of making a request to the live resource (website). The WACZ contains complete response data that will be reconstructed to actual `Response` objects.

## Exporting

### Exporting a WACZ archive

To archive the requests/responses during a crawl job you need to enable the `WaczExporter` extension. 

``` py title="settings.py"
EXTENSIONS = {
    "scrapy_webarchive.extensions.WaczExporter": 543,
}
```

This extension also requires you to set the export location using the `SW_EXPORT_URI` settings (check the settings page for different options for exporting).

``` py title="settings.py"
SW_EXPORT_URI = "s3://scrapy-webarchive/"
```

Running a crawl job using these settings will result in a newly created WACZ file on the specified output location.

### How the WACZ archive is written

The WACZ file is written to the output location while the spider is running: each response goes straight into the archive, and the index is added when the spider closes. The responses are not stored anywhere else first, so the machine that runs the spider does not need disk space or memory for the archive. The only thing that is kept locally is the index, about 300 bytes per response, in memory and (for large crawls) in a temporary file.

How the file gets to its output location depends on the kind of location:

| Output location | How the WACZ file is written |
|-----------------|------------------------------|
| Local path | To a file with the suffix `.part`, which gets its final name when the spider closes. |
| S3 | With a [multipart upload](https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpuoverview.html). The archive becomes visible in the bucket when the spider closes. |
| Google Cloud Storage | With a resumable upload. The archive becomes visible in the bucket when the spider closes. |
| FTP | To a local temporary file, which is uploaded when the spider closes. This does need local disk space for the whole archive. |

Requests and responses are stored in WARC files inside the archive. A new WARC file is started when the current one has reached the size configured with [`SW_WARC_MAX_SIZE`](settings.md#sw_warc_max_size).

#### When the crawl is interrupted

When the spider is closed before it is finished, for example by pressing Ctrl-C once or by the `CLOSESPIDER_*` settings, the archive is completed with what was crawled until then.

When the process is killed, there is no chance to complete the archive, and what was written is lost:

- on a local path, the `.part` file remains. It is not a valid archive, as the index is missing.
- on S3, the parts that were uploaded remain stored (and are billed) as an incomplete multipart upload, which does not show up as an object. It is advisable to configure a [lifecycle rule](https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpu-abort-incomplete-mpu-lifecycle-config.html) on the bucket that removes incomplete multipart uploads after a number of days.

#### When the archive cannot be written

When writing the archive fails, for example because an upload keeps failing or the disk is full, there is no use in continuing the crawl. The export is aborted, what was written is removed, and the spider is closed with the reason `wacz_export_failed`. The statistic `webarchive/exporter/failed` is set when this happens.

#### Uploads that cannot keep up

Parts of the archive are uploaded in the background. Only a few parts are kept in memory: when the spider downloads faster than the archive can be uploaded, the spider waits for the upload. The statistic `webarchive/exporter/upload_backpressure` shows how many times this happened. If it is high compared to the number of responses, the upload is limiting the speed of the crawl.

## Crawling

### Using the download middleware

To crawl against a WACZ archive you need to use the `WaczMiddleware` downloader middleware. Instead of fetching the live resource the middleware will retrieve it from the archive and recreate a `Response` using the data from the archive.

To use the downloader middleware, enable it in the settings like so:

``` py title="settings.py"
DOWNLOADER_MIDDLEWARES = {
    "scrapy_webarchive.downloadermiddlewares.WaczMiddleware": 543,
}
```

Then define the location of the WACZ archive with `SW_WACZ_SOURCE_URI` setting:

``` py title="settings.py"
SW_WACZ_SOURCE_URI = "s3://scrapy-webarchive/archive.wacz"
```
