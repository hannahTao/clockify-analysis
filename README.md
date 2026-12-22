# Clockify time-tracking analysis

Downloads your full [Clockify](https://clockify.me) time-tracking history, caches it locally, and builds an **interactive dashboard of hours per week by project and by tag**. It works with a free Clockify account and stays within the free plan's API limit.

![The dashboard's project chart for a fall term, with weekly stacked bars and an average-per-week side chart](docs/dashboard.png)
*The dashboard, shown with made-up data.*

The dashboard is a single HTML file you open in your browser. It works offline and nothing is uploaded anywhere. It has:

- **A period picker:** step through your history one period at a time with the arrows or the ← → keys.
- **Hours per week by project:** stacked weekly bars, with an average-per-week chart beside them. Hover a week to see its breakdown; click a project in the side chart to hide or show it.
- **Hours per week by tag:** the same view for tags.
- **Hours per week by top 5 tasks:** the five task titles (entry descriptions) that took the most hours each week, colored by project, with the period's top titles beside them. Switch to "Times logged" to rank by number of entries instead.
- **All Periods:** its own page, first in the period picker, with a table of average hours per week for your biggest projects or tags in every period, shaded so trends stand out. Click a period to open it.

  ![The all-periods table: projects ranked 1 to 12, with average hours per week for each term shaded in green](docs/all-periods.png)

By default the periods are **calendar quarters**. You can choose months or years instead, or define your own periods, such as school terms, in a small JSON file. Breaks you list are shaded, and partial weeks at a period's edges are marked with `*`. Each chart can also be shown as a table.

## Setup

Requires Python 3.9+ on macOS, Windows or Linux.

```bash
pip install -r requirements.txt
```

Save your Clockify API key once. Generate it in Clockify under **Profile settings → API**. The prompt hides what you paste:

```bash
python3 clockify-analysis.py --store-key
```

The key is stored in your system keychain through the [`keyring`](https://pypi.org/project/keyring/) package, under the service name `clockify-api-key`. Which keychain depends on your system:

- **macOS:** the Keychain. The first run may ask whether Python can use the item; choose **Always Allow** to avoid being asked every run.
- **Windows:** Credential Manager.
- **Linux:** a Secret Service keyring, such as GNOME Keyring or KWallet, which must be running.

The key is never read from or written to a file or an environment variable.

## Usage

```bash
python3 clockify-analysis.py              # sync new entries, then build the dashboard
python3 clockify-analysis.py --offline    # build it from the cache only (no API calls)
python3 clockify-analysis.py --refresh    # re-download everything
python3 clockify-analysis.py --period month
```

Then open `output/dashboard.html` in your browser. Rerun the script whenever you want fresh numbers.

| Option | What it does |
|---|---|
| `--store-key` | Prompt for your API key, save it to the system keychain, and exit |
| `--offline` | Skip the API and use the cached entries |
| `--refresh` | Ignore the cache and download the full history again |
| `--period quarter\|month\|year` | Calendar period to chart by (default `quarter`) wherever no term is defined |
| `--terms FILE` | JSON file of terms and breaks (default: `terms.json` next to the script, if it exists) |
| `--png` | Also save one static PNG chart per period |
| `--workspace NAME_OR_ID` | Analyze a different workspace than your active one. Remembered for later runs |
| `--since YYYY-MM-DD` | On a full download, only fetch entries from this date |
| `--overlap-days N` | On an incremental sync, re-fetch the last N days to pick up edits (default 7) |
| `--budget N` | Max API requests per rolling hour (default 28) |
| `--no-wait` | Exit instead of sleeping when the hourly budget is used up |
| `--tz ZONE` | IANA time zone for the charts (default: your Clockify setting) |
| `--cache-dir`, `--out-dir` | Where to keep the cache and write the dashboard |

### Staying within the free plan's rate limit

Clockify's free plan allows **30 API requests per hour**. The script keeps the number of calls low:

- **First run:** 1 call to look up your user and workspace, plus 1 call per 1,000 time entries.
- **Later runs:** usually 1 call. Only entries since the last sync are fetched, plus a 7-day overlap to catch edits and deletions.
- **Switching workspaces:** 1 extra call, then that workspace's history is downloaded.
- **Budget:** every request is logged in `cache/request_log.json`, and the script waits rather than go over the hourly budget.

Entries come from Clockify's time-entries endpoint, not the Reports API. On the free plan the Reports API refuses long date ranges.

## Output

Everything goes to `output/`:

- `dashboard.html`: the dashboard. It's about 4 MB because the chart library ([Plotly](https://plotly.com/javascript/)) is embedded so it works offline.
- `weekly_hours.csv`: hours for every period, week, project and tag behind the charts.
- `weekly_<period start>_<period>.png` (with `--png`): one static figure per period, e.g. `weekly_2026-09-08_fall_2026.png`.

The downloaded entries are cached in `cache/time_entries.parquet`. Load them with `pandas.read_parquet` for your own analysis.

`cache/`, `output/` and `terms.json` are personal and excluded by `.gitignore`.

## Charting by your own terms

To chart by school terms or any periods of your own, create `terms.json` next to the script, or pass `--terms path/to/file.json`. [`examples/mit_terms.json`](examples/mit_terms.json) is a complete example for the MIT 2026–27 calendar:

```json
{
  "terms": [
    {"name": "Spring", "start": "2026-02-02", "end": "2026-05-20"},
    {"name": "Fall",   "start": "2026-09-08", "end": "2026-12-18"}
  ],
  "gap_names": {"Fall": "Summer", "Spring": "IAP"},
  "end_marker": "\\bfinals?\\b",
  "breaks": [
    {"name": "Spring break", "start": "2026-03-21", "end": "2026-03-29"},
    {"name": "Thanksgiving", "start": "2026-11-26", "end": "2026-11-29"}
  ]
}
```

- **`terms`** (required): each term gets its own chart, labeled with its name and start year, e.g. "Fall 2026". Terms can't overlap.
- **Gaps between terms** get their own charts too.
- **`gap_names`** (optional): names a gap after the term that follows it. With the example above, the gap before Fall is "Summer 2026" and the gap before Spring is "IAP 2027". Unnamed gaps are called "Between terms".
- **`end_marker`** (optional): a regular expression. If set, a term ends on the last day, between its start and `end`, that you logged an entry whose description matches it (case-insensitive). The example ends terms on your last "final" entry, e.g. `6.1800 final`. If nothing matches yet, the term ends on `end`.
- **`breaks`** (optional): shaded on the charts and left out of the averages, so averages show a typical week.
- **Outside the terms:** dates before the first term or after the last one are charted by calendar period (`--period`).

Each day is assigned to the period it falls in, so a week that crosses a boundary is split between two periods.

## How the charts work

### Averages

**Average per week** = a project's (or tag's) hours in the period outside breaks ÷ (the period's non-break days ÷ 7).

- **Partial weeks** at a period's edges don't drag the average down, because it's based on days, not bars.
- **A period in progress** counts only up to the latest logged day.

### Projects and tags

- Each chart shows the **7 biggest projects or tags** for that period, ranked by break-free hours. The rest are grouped as "Other".
- An entry with **several tags** counts in full for each of them. So in a week with multi-tag entries, the tag bars add up to more than the hours you tracked.
- **Task titles** that differ only in capitalization or spacing count as the same task. Entries without a title are left off the top tasks view.
- **Untagged time** is left off the tag panel; its total appears in the panel title.
- **Colors:** projects use a warm palette and tags a cool one (`PROJECT_COLORS` and `TAG_COLORS` in the script). A project or tag keeps its color from one period to the next where it can, so switching periods doesn't recolor everything.
- **Long periods** (more than 30 weeks, e.g. `--period year`) label every other week.

### Changing the dashboard

The page is built from [`dashboard_template.html`](dashboard_template.html): plain HTML, CSS and JavaScript. The script fills in your data and the chart library. Edit the template to change the layout or styling, then rerun with `--offline`.
