# Clockify time-tracking analysis

Downloads your full [Clockify](https://clockify.me) time-tracking history, caches it locally, and charts **hours per week by project and by tag for each school term** (MIT calendar: Spring, Summer, Fall, January).

Each term gets one figure with two panels:

- **Hours per week by project**: stacked weekly bars, plus a side chart of the average hours per week on each project.
- **Hours per week by tag**: the same view for tags.

School breaks are shaded, and partial weeks at a term's edges are marked with `*`.

## Setup

Requires Python 3.9+ on macOS (the API key is kept in the macOS Keychain).

```bash
pip install -r requirements.txt
```

Save your Clockify API key to the Keychain once. Generate it in Clockify under **Profile settings → API**. The prompt hides what you paste:

```bash
python3 clockify_analysis.py --store-key
```

The key is read only from the Keychain (service `clockify-api-key`). It is never read from or written to a file or an environment variable. The first run may show a macOS prompt asking to let Python use the Keychain item; choose **Always Allow** to avoid being asked every run.

## Usage

```bash
python3 clockify_analysis.py              # sync new entries, then make charts
python3 clockify_analysis.py --offline    # charts from the cache only (no API calls)
python3 clockify_analysis.py --refresh    # re-download everything
```

| Option | What it does |
|---|---|
| `--store-key` | Prompt for your API key, save it to the Keychain, and exit |
| `--offline` | Skip the API and use the cached entries |
| `--refresh` | Ignore the cache and download the full history again |
| `--since YYYY-MM-DD` | On a full download, only fetch entries from this date |
| `--overlap-days N` | On an incremental sync, re-fetch the last N days to pick up edits (default 7) |
| `--budget N` | Max API requests per rolling hour (default 28) |
| `--no-wait` | Exit instead of sleeping when the hourly budget is used up |
| `--tz ZONE` | IANA time zone for the charts (default: your Clockify setting) |
| `--cache-dir`, `--out-dir` | Where to keep the cache and write charts |

### Staying within the free plan's rate limit

Clockify's free plan allows **30 API requests per hour**. The script keeps the number of calls low:

- **First run:** 1 call to look up your user and workspace, plus 1 call per 1,000 time entries.
- **Later runs:** usually 1 call. Only entries since the last sync are fetched, plus a 7-day overlap to catch edits and deletions.
- **Budget:** every request is logged in `cache/request_log.json`, and the script waits rather than go over the hourly budget.

Entries come from Clockify's time-entries endpoint, not the Reports API. On the free plan the Reports API refuses long date ranges.

## Output

Charts go to `charts/`:

- `weekly_<term start>_<term>.png`: one figure per term, e.g. `weekly_2026-09-08_fall.png`
- `weekly_hours.csv`: hours for every term, week, project and tag behind the charts

The downloaded entries are cached in `cache/time_entries.parquet`. Load them with `pandas.read_parquet` for your own analysis.

`cache/` and `charts/` contain your personal time data and are excluded by `.gitignore`.

## How terms, breaks and averages work

### Terms

Term dates are set in `ACADEMIC_TERMS` in the "Semesters" section of `clockify_analysis.py`:

- **Spring** starts on the first day of classes.
- **Fall** starts the day after Labor Day.
- **Each term ends** on the last day you logged an entry whose description contains the word "final" (e.g. `6.1800 final`). If there's none yet, it ends on the registrar's last day of final exams.
- **Summer and January** fill the gaps. January covers winter break plus IAP.
- **Each day** is assigned to the term it falls in, so a week that crosses a boundary is split between two terms.

Add each new academic year's dates to `ACADEMIC_TERMS`. If you've logged time outside every listed term, the script tells you how many hours aren't charted.

### Breaks

Breaks are listed in `BREAKS`: spring break and Thanksgiving, padded with the weekends around them. They're shaded on the weekly charts and left out of the averages, so the averages show a typical school week.

### Averages

**Average per week** = a project's (or tag's) hours in the term outside breaks ÷ (the term's non-break days ÷ 7).

- **Partial weeks** at a term's edges don't drag the average down, because it's based on days, not bars.
- **A term in progress** counts only up to the latest logged day.

### Projects and tags

- Each chart shows the **7 biggest projects or tags** for that term, ranked by break-free hours. The rest are grouped as "Other".
- An entry with **several tags** splits its time evenly between them, so stacked bars add up to real hours.
- **Untagged time** is left off the tag panel; its total appears in the panel title.
- **Colors:** projects use a warm palette and tags a cool one (`PROJECT_COLORS` and `TAG_COLORS`). Colors are assigned in ranking order.
