# NAPLAN Scraper

NAPLAN data is publicly available on [MySchool](myschool.edu.au/). Unfortunately [ACARA](https://www.acara.edu.au/), the oranisation behind MySchool won't provide all the results in a spreadsheet because:

- "ACARA’s data access protocols are intended to facilitate quality research and maximise benefits to students, schools and the Australian community, while mitigating risk of misuse of data and associated harm to schooling in Australia.” AND
- "We don’t promote the comparison of schools based on results alone and therefore don’t provide data for personal use. "

🤦🏾‍♂️

...anyway, here's a python tool to scrape NAPLAN results.

# Downloading Source Pages

The downloader archives the fully rendered HTML and the JSON response used by My School to
populate each page. Available years are discovered separately for profiles, NAPLAN results,
attendance, and finances from My School's `PageDisplayYears` metadata.

Install the project and Patchright's recommended Chrome browser:

```bash
poetry install
poetry run patchright install chrome
```

Python 3.10 or newer is required. Patchright is the default browser backend; standard Playwright
remains available with `--browser-backend playwright` after running
`poetry run playwright install chromium`.

Download every available page for one school:

```bash
poetry run download-myschool 44513
```

The browser is headless by default and retains state in `data/browser-profile`. If Cloudflare
verification or the terms prompt requires manual interaction, run once with `--headed`. The
downloader never treats an unresolved challenge as a successful source page.

The downloader includes an experimental integration with the Apache-licensed
[`playwright-captcha`](https://github.com/techinz/playwright-captcha) local click solver. Enable it
with `--captcha-solver`; it makes two bounded attempts using the existing browser session and does
not send challenge data to a paid service. My School's current widget does not complete reliably
under standard Playwright, so the downloader now pairs it with Patchright by default. The solver
remains opt-in and unresolved challenges still stop the batch. Tune experiments with
`--captcha-attempts` and `--captcha-delay`.

Run with a visible browser when manual verification is required:

```bash
poetry run download-myschool 44513 --headed
```

Use a CSV containing either a `school_ids` or `ACARA SML ID` column for a batch:

```bash
poetry run download-myschool --school-ids-file school_ids_2025.csv
```

Run a CSV batch in the background and write progress to a log:

```bash
nohup poetry run download-myschool \
  --school-ids-file school_ids_2025.csv \
  > data/download.log 2>&1 &
```

The command prints the background process ID. Follow output with `tail -f data/download.log`.

Limit a run to one or more page types when required:

```bash
poetry run download-myschool 44513 --page-type results --page-type finances
```

Use a repeatable `--year` option to repair or inspect selected available years without traversing
the full catalogue:

```bash
poetry run download-myschool 44513 --page-type results --year 2024
```

Snapshots are written independently and atomically, so rerunning the command skips complete files:

```text
data/raw/<school_id>/<page_type>/<year>/rendered.html
data/raw/<school_id>/<page_type>/<year>/response.json
data/raw/<school_id>/<page_type>/<year>/metadata.json
```

Each discovered school also has `data/raw/<school_id>/catalogue.json`. It records the expected
page/year combinations. On restart, a completely downloaded school is reported as `complete` and
does not launch any web requests. A partial school reuses its catalogue and downloads only missing
or checksum-invalid snapshots.

Report progress for one school or a complete CSV without launching a browser:

```bash
poetry run download-myschool 44513 --status
poetry run download-myschool --school-ids-file school_ids_2025.csv --status
```

The status output reports each school as `complete`, `partial`, or `not started`, followed by a
summary. Use `--refresh-catalogue` when My School publishes a new annual release; existing valid
snapshots remain skipped while newly advertised years are added.

Failures are appended to `data/raw/failures.jsonl`. Use `--overwrite` to replace valid snapshots,
`--headed` for manual verification, and `--help` for rate and timeout options.

A failed or challenged school is deferred while the batch continues with the next ID. At the end of
the run, incomplete schools are written once to `data/raw/retry_queue.csv` and the command exits
non-zero. Retry only those schools with:

```bash
poetry run download-myschool --school-ids-file data/raw/retry_queue.csv
```

Successful retries are removed from the queue automatically. The command exits successfully only
when every school requested by that invocation is checksum-complete.

`python scrape_all.py` remains as a shortcut for downloading `school_ids_2025.csv`.

Bulk acquisition can involve hundreds of thousands of requests. Review My School's terms and the
[ACARA Data Access Program](https://acara.edu.au/contact-us/acara-data-access) before scaling beyond
controlled batches.

# Generating School IDs

ACARA publishes the current list of Australian schools through its
[Data Access Program](https://acara.edu.au/contact-us/acara-data-access). This repository uses the
[School Profile 2025 workbook](https://dataandreporting.blob.core.windows.net/anrdataportal/Data-Access-Program/School%20Profile%202025.xlsx),
which includes each school's `ACARA SML ID`.

Download the workbook when absent and generate the batch input:

```bash
poetry run python scraper/generate_school_ids.py
```

This stores the source as `data/School Profile 2025.xlsx` and writes 9,755 sorted, unique IDs to
`school_ids_2025.csv`. Redownload ACARA's copy with:

```bash
poetry run python scraper/generate_school_ids.py --refresh
```

The resulting CSV is the authoritative work list for batch downloads and local progress reports.
