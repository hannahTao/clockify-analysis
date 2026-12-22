#!/usr/bin/env python3
"""
Pull your full Clockify time-tracking history, cache it locally, and chart
hours per week by project and by tag in an interactive HTML dashboard
(output/dashboard.html; add --png for static images too). Periods are
calendar quarters (or months/years, --period), or terms from a terms file
such as examples/mit_terms.json (--terms).

    python clockify-analysis.py              # sync new entries, then build the dashboard
    python clockify-analysis.py --offline    # dashboard from the cache only (0 API calls)
    python clockify-analysis.py --refresh    # re-download everything

API budget (free plan: 30 requests/hour):
  * first run:  1 call for /user + 1 call per 1000 time entries (plus at most
    one more to confirm the last page)
  * later runs: usually 1 call (the user/workspace IDs are cached; only the
    window since the last sync, plus a small overlap, is fetched)
API key: read only from your system keychain (macOS Keychain, Windows
Credential Manager or a Linux Secret Service keyring), via `keyring`. Save it
once with --store-key; it is never read from or written to a file.

Every request is logged in cache/request_log.json and the script pauses rather
than go over the hourly limit.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

HERE = Path(__file__).resolve().parent

API_BASE = "https://api.clockify.me/api/v1"
PAGE_SIZE = 1000
# Uses the time-entries endpoint, not the Reports API: on the free plan Reports
# refuses long date ranges ("subscription plan doesn't support the selected date
# range"), while this endpoint pages through the full history directly.
COLUMNS = ["id", "description", "project", "client", "task", "tags",
           "billable", "start", "end", "duration_s"]


# --------------------------------------------------------------------------- #
# Rate limiting                                                               #
# --------------------------------------------------------------------------- #
class RateLimiter:
    """Sliding-window limiter persisted to disk, so it holds across runs."""

    def __init__(self, path: Path, limit: int, window: int = 3600, wait: bool = True):
        self.path, self.limit, self.window, self.wait = path, limit, window, wait
        try:
            self.stamps = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            self.stamps = []

    def _prune(self) -> None:
        now = time.time()
        self.stamps = [t for t in self.stamps if now - t < self.window]

    def acquire(self) -> None:
        self._prune()
        while len(self.stamps) >= self.limit:
            sleep_for = self.window - (time.time() - self.stamps[0]) + 1
            if not self.wait:
                sys.exit(f"Hourly budget of {self.limit} requests used; next slot in "
                         f"{sleep_for / 60:.0f} min. Re-run later or drop --no-wait.")
            print(f"  budget of {self.limit} req/h reached, sleeping {sleep_for / 60:.1f} min...")
            time.sleep(sleep_for)
            self._prune()
        self.stamps.append(time.time())
        self.path.write_text(json.dumps(self.stamps))

    def used(self) -> int:
        self._prune()
        return len(self.stamps)


def api_call(session: requests.Session, limiter: RateLimiter, method: str, url: str, **kw):
    for attempt in range(4):
        limiter.acquire()
        r = session.request(method, url, timeout=60, **kw)
        if r.status_code == 429:
            wait = int(r.headers.get("Retry-After") or 0) or 60 * (attempt + 1)
            if not limiter.wait:
                sys.exit("Clockify returned 429 (rate limited). Try again later.")
            print(f"  429 from Clockify, waiting {wait}s...")
            time.sleep(wait)
            continue
        if r.status_code >= 400:
            sys.exit(f"{method} {url} -> HTTP {r.status_code}: {r.text[:500]}")
        return r
    sys.exit("Gave up after repeated 429 responses.")


# --------------------------------------------------------------------------- #
# Fetching                                                                    #
# --------------------------------------------------------------------------- #
def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def flatten(e: dict) -> dict:
    """Handles hydrated time-entry objects (and Reports-style rows)."""
    ti = e.get("timeInterval") or {}
    proj = e.get("project") or {}
    task = e.get("task") or {}
    return {
        "id": e.get("id") or e.get("_id"),
        "description": e.get("description") or "",
        "project": proj.get("name") or e.get("projectName") or "(no project)",
        "client": proj.get("clientName") or e.get("clientName") or "",
        "task": task.get("name") or e.get("taskName") or "",
        "tags": "|".join(sorted(t.get("name", "") for t in (e.get("tags") or []))),
        "billable": bool(e.get("billable")),
        "start": ti.get("start"),
        "end": ti.get("end"),
        "duration_s": ti.get("duration"),
    }


def to_frame(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame([flatten(r) for r in rows], columns=COLUMNS)
    df["start"] = pd.to_datetime(df["start"], utc=True, format="ISO8601")
    df["end"] = pd.to_datetime(df["end"], utc=True, format="ISO8601")
    df["duration_s"] = pd.to_numeric(df["duration_s"], errors="coerce")
    df = df.dropna(subset=["start", "end"])           # drop a running timer
    missing = df["duration_s"].isna()
    df.loc[missing, "duration_s"] = (df["end"] - df["start"]).dt.total_seconds()
    return df


class Fetcher:
    def __init__(self, session, limiter, meta):
        self.session, self.limiter, self.meta = session, limiter, meta
        self.calls = 0

    def entries(self, start: datetime | None = None) -> list[dict]:
        """Every entry starting at/after `start` (all history if None), newest first."""
        url = (f"{API_BASE}/workspaces/{self.meta['workspace_id']}"
               f"/user/{self.meta['user_id']}/time-entries")
        out, page = [], 1
        while True:
            params = {"hydrated": "true", "page": page, "page-size": PAGE_SIZE}
            if start is not None:
                params["start"] = iso_z(start)
            r = api_call(self.session, self.limiter, "GET", url, params=params)
            self.calls += 1
            rows = r.json() or []
            out.extend(rows)
            print(f"  page {page}: {len(rows)} entries")
            # Stop on an empty page or the Last-Page header. Not on a short page:
            # if the server caps page size below PAGE_SIZE, that would drop data.
            if not rows or r.headers.get("Last-Page", "").lower() == "true":
                return out
            page += 1


def load_entries(path: Path) -> pd.DataFrame:
    if path.exists():
        return pd.read_parquet(path)
    return to_frame([])


KEYCHAIN_SERVICE = "clockify-api-key"


def _keychain_account() -> str:
    import getpass
    return getpass.getuser()


def get_api_key() -> str:
    """Read the API key from the system keychain (via `keyring`). No file or
    environment-variable fallback, so the key never sits in plain text."""
    try:
        import keyring
        key = keyring.get_password(KEYCHAIN_SERVICE, _keychain_account())
    except Exception as exc:  # keyring missing, Keychain locked, access denied...
        sys.exit(f"Couldn't read the system keychain ({type(exc).__name__}: {exc}). On Linux, "
                 "a Secret Service keyring (e.g. GNOME Keyring or KWallet) must be running. "
                 "Run with --offline to use the cache only.")
    if not key:
        sys.exit("No API key in the system keychain. Store it with\n"
                 "    python3 clockify-analysis.py --store-key\n"
                 "or run with --offline to use the cache only.")
    print("Using API key from the system keychain")
    return key.strip()


def store_api_key() -> None:
    import getpass
    import keyring
    key = getpass.getpass("Paste your Clockify API key (input hidden): ").strip()
    if not key:
        sys.exit("No key entered; nothing stored.")
    try:
        keyring.set_password(KEYCHAIN_SERVICE, _keychain_account(), key)
    except Exception as exc:
        sys.exit(f"Couldn't save to the system keychain ({type(exc).__name__}: {exc}).")
    print(f"Saved to the system keychain ({keyring.get_keyring().name}, service '{KEYCHAIN_SERVICE}').")


def sync(args, cache: Path) -> pd.DataFrame:
    cache.mkdir(parents=True, exist_ok=True)
    entries_path, meta_path = cache / "time_entries.parquet", cache / "meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    cached = load_entries(entries_path)

    key = get_api_key()

    session = requests.Session()
    session.headers.update({"X-Api-Key": key, "Content-Type": "application/json"})
    limiter = RateLimiter(cache / "request_log.json", args.budget, wait=not args.no_wait)
    print(f"Requests already used this hour (by this script): {limiter.used()}/{args.budget}")

    if args.refresh or not meta.get("user_id"):
        u = api_call(session, limiter, "GET", f"{API_BASE}/user").json()
        meta.update({
            "user_id": u["id"],
            "workspace_id": meta.get("workspace_id") if args.workspace else
                            (u.get("activeWorkspace") or u["defaultWorkspace"]),
            "time_zone": (u.get("settings") or {}).get("timeZone") or "UTC",
        })
        if not args.workspace:
            meta.pop("workspace_name", None)   # back to the active workspace
        meta_path.write_text(json.dumps(meta, indent=2))

    if args.workspace and args.workspace not in (meta.get("workspace_id"), meta.get("workspace_name")):
        # 1 extra call, only when switching: look the workspace up by ID or name.
        spaces = api_call(session, limiter, "GET", f"{API_BASE}/workspaces").json()
        want = args.workspace.casefold()
        match = [w for w in spaces if w["id"] == args.workspace or w["name"].casefold() == want]
        if not match:
            names = ", ".join(f"{w['name']!r}" for w in spaces)
            sys.exit(f"No workspace {args.workspace!r}. Yours: {names}")
        ws = match[0]
        if ws["id"] != meta.get("workspace_id"):
            print(f"Switching to workspace {ws['name']!r}; re-downloading its history.")
            cached = to_frame([])          # cached entries belong to the old workspace
            meta.pop("fetched_through", None)
        meta.update({"workspace_id": ws["id"], "workspace_name": ws["name"]})
        meta_path.write_text(json.dumps(meta, indent=2))

    fetcher = Fetcher(session, limiter, meta)
    now = datetime.now(timezone.utc)

    if meta.get("fetched_through") and not cached.empty and not args.refresh:
        window = datetime.fromisoformat(meta["fetched_through"]) - timedelta(days=args.overlap_days)
        print(f"Incremental sync from {window:%Y-%m-%d} (cached: {len(cached)} entries)")
        new = to_frame(fetcher.entries(window))
        # Replace the overlap window wholesale so edits/deletions there are picked up.
        keep = cached[cached["start"] < pd.Timestamp(window)]
        df = pd.concat([keep, new], ignore_index=True)
    else:
        print("Full history download")
        since = (datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)
                 if args.since else None)
        df = to_frame(fetcher.entries(since))

    df = (df.drop_duplicates("id", keep="last")
            .sort_values("start")
            .reset_index(drop=True))
    df.to_parquet(entries_path, index=False)
    meta["fetched_through"] = now.isoformat()
    meta_path.write_text(json.dumps(meta, indent=2))
    print(f"Synced with {fetcher.calls} time-entry request(s); {len(df)} entries cached "
          f"in {entries_path.relative_to(HERE) if entries_path.is_relative_to(HERE) else entries_path}")
    return df


# --------------------------------------------------------------------------- #
# Periods: terms from a config file, calendar periods everywhere else          #
# --------------------------------------------------------------------------- #
# Without a terms file, the history is charted by calendar quarter (or month or
# year, see --period). With one (default: terms.json next to this script; see
# examples/mit_terms.json), each configured term gets its own chart, the gaps
# between terms get their own charts, and dates outside the configured range
# fall back to calendar periods. Format:
#
#   {
#     "terms":  [{"name": "Spring", "start": "2026-02-02", "end": "2026-05-20"}, ...],
#     "gap_names": {"Fall": "Summer", "Spring": "IAP"},   # optional
#     "end_marker": "\\bfinals?\\b",                         # optional
#     "breaks": [{"name": "Spring break", "start": "2026-03-21", "end": "2026-03-29"}]
#   }
#
# gap_names names the gap before a term after that term's name (default
#   "Between terms"). end_marker is a regex: if set, a term ends on the last
#   day an entry description matches it (e.g. "6.1800 final"), else on "end".
# Breaks are shaded on the charts and left out of the averages.

PERIOD_FREQ = {"quarter": "Q", "month": "M", "year": "Y"}


def load_terms_config(path: Path | None) -> dict | None:
    if path is None or not path.exists():
        return None
    try:
        cfg = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        sys.exit(f"{path} is not valid JSON: {exc}")
    def dates(items, what):
        out = []
        for i, it in enumerate(items):
            try:
                st, en = pd.Timestamp(it["start"]), pd.Timestamp(it["end"])
                name = str(it["name"])
            except (KeyError, ValueError, TypeError) as exc:
                sys.exit(f"{path}: {what} #{i + 1} needs name, start and end (YYYY-MM-DD): {exc}")
            if en < st:
                sys.exit(f"{path}: {what} '{name}' ends before it starts")
            out.append((name, st, en))
        return sorted(out, key=lambda t: t[1])
    cfg["terms"] = dates(cfg.get("terms", []), "term")
    cfg["breaks"] = dates(cfg.get("breaks", []), "break")
    for (n1, _, e1), (n2, s2, _) in zip(cfg["terms"], cfg["terms"][1:]):
        if s2 <= e1:
            sys.exit(f"{path}: terms '{n1}' and '{n2}' overlap")
    print(f"Using terms from {path} ({len(cfg['terms'])} terms, {len(cfg['breaks'])} breaks)")
    return cfg


def breaks_within(start: pd.Timestamp, end: pd.Timestamp, breaks):
    """Breaks overlapping [start, end], clipped to it: (name, first day, last day)."""
    out = []
    for name, b0, b1 in breaks:
        b0, b1 = max(b0, start), min(b1, end)
        if b0 <= b1:
            out.append((name, b0, b1))
    return out


def last_marker_day(d: pd.DataFrame, pattern: str, start, end) -> pd.Timestamp | None:
    """Last local day in [start, end] with an entry whose description matches pattern."""
    days = d["start_local"].dt.normalize()
    hit = d["description"].str.contains(pattern, case=False, regex=True, na=False)
    hits = days[hit & (days >= start) & (days <= end)]
    return hits.max() if len(hits) else None


def calendar_periods(lo: pd.Timestamp, hi: pd.Timestamp, period: str):
    """Calendar quarters/months/years covering [lo, hi], clipped to it."""
    out = []
    for p in pd.period_range(lo, hi, freq=PERIOD_FREQ[period]):
        start = max(p.start_time.normalize(), lo)
        end = min(p.end_time.normalize(), hi)
        label = {"quarter": f"{p.year} Q{p.quarter}",
                 "month": f"{p.start_time:%b %Y}",
                 "year": f"{p.year}"}[period]
        out.append((label, start, end))
    return out


def build_periods(d: pd.DataFrame, cfg: dict | None, period: str, first_day, last_day):
    """Charting periods covering every day from first_day to last_day."""
    terms = []
    if cfg and cfg["terms"]:
        gap_names = cfg.get("gap_names") or {}
        marker = cfg.get("end_marker")
        prev_end = None
        for name, start, end in cfg["terms"]:
            if marker:
                logged = last_marker_day(d, marker, start, end)
                if start <= last_day:
                    how = (f"last entry matching end_marker" if logged is not None
                           else "configured end (no end_marker entry logged)")
                    print(f"  {name} {start.year} ends {(logged or end):%a %b %-d, %Y} ({how})")
                end = logged if logged is not None else end
            if prev_end is not None and start > prev_end + pd.Timedelta(days=1):
                gap = gap_names.get(name, "Between terms")
                terms.append((f"{gap} {start.year}", prev_end + pd.Timedelta(days=1),
                              start - pd.Timedelta(days=1)))
            terms.append((f"{name} {start.year}", start, end))
            prev_end = end
        lo, hi = terms[0][1], terms[-1][2]
        if first_day < lo:
            terms = calendar_periods(first_day, lo - pd.Timedelta(days=1), period) + terms
        if last_day > hi:
            terms += calendar_periods(hi + pd.Timedelta(days=1), last_day, period)
    else:
        terms = calendar_periods(first_day, last_day, period)
    # Keep only periods that overlap the data.
    return [t for t in terms if t[1] <= last_day and t[2] >= first_day]


def term_of(day: pd.Timestamp, terms) -> str | None:
    for name, start, end in terms:
        if start <= day <= end:
            return name
    return None


# --------------------------------------------------------------------------- #
# Analysis                                                                    #
# --------------------------------------------------------------------------- #
def prepare(df: pd.DataFrame, tz: str) -> pd.DataFrame:
    d = df.copy()
    # Work in naive local wall-clock time so days/weeks match how you lived them.
    d["start_local"] = d["start"].dt.tz_convert(tz).dt.tz_localize(None)
    d["end_local"] = d["end"].dt.tz_convert(tz).dt.tz_localize(None)
    return d[d["end_local"] > d["start_local"]]


def split_by_day(d: pd.DataFrame) -> pd.DataFrame:
    """Split entries at midnight -> (day, hours, project, tags, title, entry), so
    an entry that crosses into a new week is counted in both weeks correctly.
    `entry` numbers the original entries, to count them after the split."""
    rows = []
    for i, (s, e, proj, tags, desc) in enumerate(zip(
            d["start_local"], d["end_local"], d["project"], d["tags"], d["description"].fillna(""))):
        title = " ".join(str(desc).split())
        cur = s
        while cur < e:
            day = cur.normalize()
            nxt = min(day + pd.Timedelta(days=1), e)
            rows.append((day, (nxt - cur).total_seconds() / 3600, proj, tags, title, i))
            cur = nxt
    out = pd.DataFrame(rows, columns=["day", "hours", "project", "tags", "title", "entry"])
    out["week"] = out["day"] - pd.to_timedelta(out["day"].dt.dayofweek, unit="D")  # Monday
    return out


def weekly_table(parts: pd.DataFrame, key: str, all_weeks: pd.DatetimeIndex) -> pd.DataFrame:
    """weeks x categories table of hours."""
    t = parts.groupby(["week", key])["hours"].sum().unstack(fill_value=0.0)
    return t.reindex(all_weeks, fill_value=0.0)


def tag_parts(parts: pd.DataFrame) -> tuple[pd.DataFrame, float]:
    """Explode tags; an entry with several tags counts in full for each of them,
    so a week's tag bars can add up to more than the hours tracked. Untagged
    time is returned separately."""
    tagged = parts[parts["tags"] != ""].copy()
    untagged_hours = parts.loc[parts["tags"] == "", "hours"].sum()
    tagged["tag"] = tagged["tags"].str.split("|")
    return tagged.explode("tag"), untagged_hours


# --------------------------------------------------------------------------- #
# Charts                                                                      #
# --------------------------------------------------------------------------- #
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"
OTHER_GRAY = "#b3b3b3"
# Projects in warm "sunset" tones, tags in cool "ocean" tones, so the two
# breakdowns are easy to tell apart. Each list is used in order: the first
# color goes to the biggest project/tag of the term.
PROJECT_COLORS = ["#e76f51", "#f4a261", "#e9c46a", "#b5838d",
                  "#9c6644", "#d62828", "#ffb4a2", "#6d2e46"]
TAG_COLORS = ["#1d3557", "#457b9d", "#2a9d8f", "#8ab6d6",
              "#5e548e", "#3d7c6e", "#a8dadc", "#4f6d7a"]
TOP_N = 7   # categories with their own color per chart; the rest go to "Other"


def setup_matplotlib():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({
        "figure.facecolor": "white", "axes.facecolor": "white", "savefig.facecolor": "white",
        "axes.edgecolor": GRID, "axes.labelcolor": TEXT2, "text.color": TEXT,
        "xtick.color": TEXT2, "ytick.color": TEXT2,
        "axes.spines.top": False, "axes.spines.right": False,
        "axes.grid": True, "grid.color": "#eeeeee", "grid.linewidth": 0.8,
        "axes.axisbelow": True, "font.size": 10,
        "axes.titlesize": 12, "axes.titleweight": "semibold", "axes.titlelocation": "left",
        "legend.frameon": False,
    })
    return plt


def fold_other(t: pd.DataFrame, rank: pd.Series | None = None, n: int = TOP_N) -> pd.DataFrame:
    """Keep the top n categories by `rank` (default: total hours), fold the rest
    into "Other". Ranking by the same numbers the averages use keeps the side
    chart sorted; ties fall back to total hours."""
    total = t.sum()
    rank = total if rank is None else rank.reindex(total.index, fill_value=0.0)
    order = sorted(total[total > 0].index, key=lambda c: (rank[c], total[c]), reverse=True)
    if len(order) <= n + 1:          # all fit in the 8 colors: no "Other" needed
        return t[list(order)].copy()
    top = t[list(order[:n])].copy()
    if len(order) > n:
        top["Other"] = t[list(order[n:])].sum(axis=1)
    return top


def fold_like(t: pd.DataFrame, cols) -> pd.DataFrame:
    """Reshape t into the same columns (incl. "Other") as an already-folded table."""
    named = [c for c in cols if c != "Other"]
    out = pd.DataFrame({c: t[c] if c in t else 0.0 for c in named}, index=t.index)
    if "Other" in cols:
        out["Other"] = t.drop(columns=[c for c in named if c in t]).sum(axis=1)
    return out


def assign_colors(col_lists: list[list[str]], palette: list[str]) -> list[dict[str, str]]:
    """Colors for each period's categories that follow the project/tag, not its
    rank, so switching periods doesn't repaint them. The first period gets the
    palette in rank order; later, a category keeps its earlier color when no
    other category shown in that period has it, and a new one gets the least
    recently used color."""
    owner: dict[str, int] = {}
    last_used = [-1] * len(palette)
    out = []
    for pi, cols in enumerate(col_lists):
        named = [c for c in cols if c != "Other"]
        cmap: dict[str, int] = {}
        for c in named:
            i = owner.get(c)
            if i is not None and i not in cmap.values():
                cmap[c] = i
        for c in named:
            if c not in cmap:
                free = [i for i in range(len(palette)) if i not in cmap.values()]
                i = min(free, key=lambda i: (last_used[i], i))
                cmap[c] = owner[c] = i
        for i in cmap.values():
            last_used[i] = pi
        colors = {c: palette[i] for c, i in cmap.items()}
        colors["Other"] = OTHER_GRAY
        out.append(colors)
    return out


def stacked_weeks(ax, t: pd.DataFrame, title: str, colors: dict, xlabels: list[str],
                  breaks=()):
    import numpy as np
    x = np.arange(len(t))
    bottom = np.zeros(len(t))
    for col in t.columns:
        ax.bar(x, t[col].values, bottom=bottom, width=0.8, color=colors[col],
               edgecolor="white", linewidth=1)
        bottom += t[col].values
    for xi, v in zip(x, bottom):       # weekly total above each bar
        if v > 0:
            ax.text(xi, v, f"{v:.0f}" if v >= 1 else f"{v:.1f}", ha="center", va="bottom", fontsize=7.5, color=TEXT2)
    step = 2 if len(t) > 30 else 1     # long periods (e.g. a year): label every other week
    ax.set_xticks(x[::step], xlabels[::step], rotation=45, ha="right", fontsize=8.5)
    ax.set_xlim(-0.6, len(t) - 0.4)
    top = max(bottom.max(), 1) * 1.16
    ax.set_ylim(0, top)
    week0 = t.index[0]
    for name, b0, b1 in breaks:          # shade break days; each bar spans its week
        x0 = (b0 - week0).days / 7 - 0.5
        x1 = ((b1 - week0).days + 1) / 7 - 0.5
        ax.axvspan(x0, x1, color="#ebe7e1", zorder=0, linewidth=0)
        ax.text((x0 + x1) / 2, top * 0.985, name, ha="center", va="top", fontsize=8, color=TEXT2)
    ax.grid(axis="x", visible=False)
    ax.set_ylabel("Hours")
    ax.set_title(title)


def average_bars(ax, t: pd.DataFrame, colors: dict, n_weeks: float, title: str):
    """Average hours/week per category; same colors and order as the stack,
    so it doubles as the legend. n_weeks = days counted / 7, so partial weeks
    at the period's edges don't drag the average down."""
    avg = t.sum() / n_weeks
    y = range(len(avg))
    ax.barh(list(y), avg.values, height=0.7, color=[colors[c] for c in avg.index])
    ax.set_yticks(list(y), avg.index, fontsize=9.5, color=TEXT)
    ax.invert_yaxis()
    for yi, v in zip(y, avg.values):
        ax.text(v, yi, f"  {v:.1f} h", va="center", fontsize=9, color=TEXT2)
    ax.set_xlim(0, max(avg.max(), 0.1) * 1.35)
    ax.grid(axis="y", visible=False)
    ax.tick_params(axis="y", length=0)
    ax.set_xlabel("Hours per week")
    ax.set_title(title)


# --------------------------------------------------------------------------- #
# Period data (shared by the dashboard and the PNGs)                          #
# --------------------------------------------------------------------------- #
def build_report(df: pd.DataFrame, tz: str, cfg: dict | None, period: str):
    """Everything the charts need, one dict per period."""
    if df.empty:
        sys.exit("No time entries to analyze.")
    d = prepare(df, tz)
    parts = split_by_day(d)
    first_day, last_day = parts["day"].min(), parts["day"].max()
    if cfg is None:
        print(f"No terms file; charting by calendar {period}.")
    terms = build_periods(d, cfg, period, first_day, last_day)
    breaks = cfg["breaks"] if cfg else []
    parts["term"] = parts["day"].map(lambda day: term_of(day, terms))   # each day -> its period
    tags_exploded, _ = tag_parts(parts)

    periods = []
    for label, t_start, t_end in terms:
        sem = parts[parts["term"] == label]
        if sem.empty:
            continue
        end = min(t_end, last_day)                # a period in progress counts only up to today
        n_weeks = ((end - t_start).days + 1) / 7
        brks = breaks_within(t_start, end, breaks)
        break_days = set()
        for _, b0, b1 in brks:
            break_days.update(pd.date_range(b0, b1))
        avg_weeks = max(n_weeks - len(break_days) / 7, 1 / 7)   # averages leave break days out
        weeks = pd.date_range(t_start - pd.Timedelta(days=t_start.dayofweek),
                              end - pd.Timedelta(days=end.dayofweek), freq="7D")
        xlabels, partial = [], []
        for w in weeks:
            part = bool(w < t_start or w + pd.Timedelta(days=6) > end)
            partial.append(part)
            xlabels.append(f"{max(w, t_start):%b %-d}" + ("*" if part else ""))

        sem_nb = sem[~sem["day"].isin(break_days)]
        sem_tags = tags_exploded[tags_exploded["term"] == label]
        sem_tags_nb = sem_tags[~sem_tags["day"].isin(break_days)]
        proj = weekly_table(sem, "project", weeks)
        proj_nb = weekly_table(sem_nb, "project", weeks)
        if len(sem_tags):
            tag, tag_nb = weekly_table(sem_tags, "tag", weeks), weekly_table(sem_tags_nb, "tag", weeks)
        else:
            tag = tag_nb = pd.DataFrame(index=weeks)

        brk_info = [(name, b0, b1, sem.loc[sem["day"].between(b0, b1), "hours"].sum())
                    for name, b0, b1 in brks]
        notes = []
        if any(partial):
            notes.append("* Partial week: the period starts or ends partway through it.")
        for name, b0, b1, hrs in brk_info:
            notes.append(f"Shaded: {name} ({b0:%b %-d} – {b1:%b %-d}, {hrs:,.0f} h), "
                         "left out of the averages.")
        periods.append(dict(
            label=label, start=t_start, end=end, t_end=t_end,
            span=f"{t_start:%b %-d} – {end:%b %-d}" + (" so far" if end < t_end else ""),
            weeks=weeks, xlabels=xlabels, partial=partial,
            n_weeks=n_weeks, avg_weeks=avg_weeks, breaks=brk_info, notes=notes,
            total=sem["hours"].sum(), total_nb=sem_nb["hours"].sum(),
            days_tracked=sem["day"].nunique(), days=(end - t_start).days + 1,
            untagged=sem.loc[sem["tags"] == "", "hours"].sum(),
            multi_tag=bool(sem["tags"].str.contains("|", regex=False).any()),
            proj=proj, proj_nb=proj_nb, tag=tag, tag_nb=tag_nb,
            sem=sem, sem_nb=sem_nb,
            p_cols=list(fold_other(proj, rank=proj_nb.sum()).columns),
            t_cols=list(fold_other(tag, rank=tag_nb.sum()).columns) if tag.shape[1] else [],
        ))
    p_colors = assign_colors([p["p_cols"] for p in periods], PROJECT_COLORS)
    t_colors = assign_colors([p["t_cols"] for p in periods], TAG_COLORS)
    for p, pc, tc in zip(periods, p_colors, t_colors):
        p["p_colors"], p["t_colors"] = pc, tc
    return periods


def period_slug(p) -> str:
    return f"{p['start']:%Y-%m-%d}_" + re.sub(r"[^a-z0-9]+", "_", p["label"].lower()).strip("_")


# --------------------------------------------------------------------------- #
# PNG charts (--png)                                                          #
# --------------------------------------------------------------------------- #
def render_png(p: dict, plt, out: Path) -> Path:
    label, weeks = p["label"], p["weeks"]
    avg_title = "Average per week, excl. breaks" if p["breaks"] else "Average per week"
    brks = [(name, b0, b1) for name, b0, b1, _ in p["breaks"]]
    n_tag_panels = 1 if p["t_cols"] else 0
    fig_w = max(15, 4.5 + 0.27 * len(weeks))   # widen for long periods
    fig, axes = plt.subplots(1 + n_tag_panels, 2, figsize=(fig_w, 5.2 * (1 + n_tag_panels)),
                             squeeze=False, gridspec_kw={"width_ratios": [(fig_w - 3.5) / 3.5, 1]})
    stacked_weeks(axes[0, 0], fold_like(p["proj"], p["p_cols"]),
                  f"{label} ({p['span']})  ·  hours per week by project  "
                  f"({p['total']:,.0f} h over {p['n_weeks']:.1f} weeks)", p["p_colors"], p["xlabels"], brks)
    average_bars(axes[0, 1], fold_like(p["proj_nb"], p["p_cols"]), p["p_colors"], p["avg_weeks"], avg_title)
    notes = list(p["notes"])
    if n_tag_panels:
        stacked_weeks(axes[1, 0], fold_like(p["tag"], p["t_cols"]),
                      f"{label}  ·  hours per week by tag  "
                      f"(untagged time not shown: {p['untagged']:,.0f} h)", p["t_colors"], p["xlabels"], brks)
        average_bars(axes[1, 1], fold_like(p["tag_nb"], p["t_cols"]), p["t_colors"], p["avg_weeks"], avg_title)
        if p["multi_tag"]:
            notes.append("An entry with several tags counts in full for each of them.")
    axes[-1, 0].text(0, -0.2, "\n".join(notes), transform=axes[-1, 0].transAxes,
                     fontsize=8, color=TEXT2, va="top")
    fig.tight_layout()
    path = out / f"weekly_{period_slug(p)}.png"
    fig.savefig(path, dpi=150)
    plt.close(fig)
    return path


# --------------------------------------------------------------------------- #
# HTML dashboard                                                              #
# --------------------------------------------------------------------------- #
DASHBOARD_TEMPLATE = HERE / "dashboard_template.html"
COMPARE_ROWS = 12   # projects/tags in the all-periods table
WEEK_TASKS = 5      # task titles per week in the top-tasks table
PERIOD_TASKS = 10   # task titles in the list beside it


def _r(x) -> float:
    return round(float(x), 2)


def _block(t: pd.DataFrame, t_nb: pd.DataFrame, cols: list[str], colors: dict, avg_weeks: float):
    if not cols:
        return None
    st, nb = fold_like(t, cols), fold_like(t_nb, cols)
    return {"names": cols, "colors": [colors[c] for c in cols],
            "weekly": [[_r(v) for v in st[c]] for c in cols],
            "avg": [_r(nb[c].sum() / avg_weeks) for c in cols]}


def _tasks(p: dict):
    """Top task titles (entry descriptions) for each week and for the period,
    by hours and by number of entries. Titles that differ only in case or
    spacing count as one; each takes the color of its biggest project."""
    sem = p["sem"][p["sem"]["title"] != ""].copy()
    if sem.empty:
        return None
    sem["key"] = sem["title"].str.casefold()
    name = sem.groupby("key")["title"].agg(lambda s: s.value_counts().index[0])
    proj = sem.groupby(["key", "project"])["hours"].sum().reset_index().sort_values("hours")
    proj = proj.drop_duplicates("key", keep="last").set_index("key")["project"]

    def stats(x):
        return x.groupby("key").agg(hours=("hours", "sum"), count=("entry", "nunique"))

    def top(st, by, n, per=1.0):
        other = "count" if by == "hours" else "hours"
        st = st.sort_values([by, other], ascending=False, kind="stable").head(n)
        return [{"name": name[k], "project": proj.get(k, ""),
                 "color": p["p_colors"].get(proj.get(k), OTHER_GRAY),
                 "hours": _r(h / per), "count": _r(c / per)}
                for k, h, c in zip(st.index, st["hours"], st["count"])]

    by_week = {w: stats(x) for w, x in sem.groupby("week")}
    nb = stats(sem[sem["day"].isin(p["sem_nb"]["day"])])
    return {by: {"weeks": [top(by_week[w], by, WEEK_TASKS) if w in by_week else [] for w in p["weeks"]],
                 "avg": top(nb, by, PERIOD_TASKS, p["avg_weeks"])}
            for by in ("hours", "count")}


def write_dashboard(periods: list[dict], path: Path, info: dict) -> None:
    try:
        from plotly.offline import get_plotlyjs
    except ImportError:
        sys.exit("The dashboard needs plotly for its chart library: pip install plotly")
    out = []
    for p in periods:
        week0 = p["weeks"][0]
        out.append({
            "label": p["label"], "span": p["span"],
            "labels": p["xlabels"], "partial": p["partial"],
            "nWeeks": round(p["n_weeks"], 4), "avgWeeks": round(p["avg_weeks"], 4),
            "total": _r(p["total"]), "totalNoBreaks": _r(p["total_nb"]),
            "daysTracked": int(p["days_tracked"]), "days": int(p["days"]),
            "untagged": _r(p["untagged"]), "multiTag": p["multi_tag"],
            "breaks": [{"name": name, "hours": _r(hrs),
                        "dates": f"{b0:%b %-d} – {b1:%b %-d}",
                        "x0": _r((b0 - week0).days / 7 - 0.5),
                        "x1": _r(((b1 - week0).days + 1) / 7 - 0.5)}
                       for name, b0, b1, hrs in p["breaks"]],
            "notes": p["notes"],
            "project": _block(p["proj"], p["proj_nb"], p["p_cols"], p["p_colors"], p["avg_weeks"]),
            "tasks": _tasks(p),
            "untitled": _r(p["sem"].loc[p["sem"]["title"] == "", "hours"].sum()),
            "tag": _block(p["tag"], p["tag_nb"], p["t_cols"], p["t_colors"], p["avg_weeks"]),
        })
    comparison = {}
    for kind, all_key, key in (("project", "proj", "proj_nb"), ("tag", "tag", "tag_nb")):
        # Rank by all-time total hours, breaks included (the averages shown leave them out).
        hours = pd.concat([p[all_key].sum() for p in periods])
        top = hours.groupby(level=0).sum().sort_values(ascending=False).head(COMPARE_ROWS).index
        comparison[kind] = [{"name": c, "values": [_r(p[key][c].sum() / p["avg_weeks"]) if c in p[key] else 0.0
                                                   for p in periods]} for c in top]
    # Open on the latest period with at least two weeks of data.
    default = next((i for i in range(len(periods) - 1, -1, -1) if periods[i]["days"] >= 14),
                   len(periods) - 1)
    data = {"periods": out, "comparison": comparison, "default": default, **info}

    blob = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    html = DASHBOARD_TEMPLATE.read_text()
    html = html.replace("__PLOTLY_JS__", get_plotlyjs(), 1)   # in <head>, before the data
    html = html.replace("__DASHBOARD_DATA__", blob, 1)
    path.write_text(html, encoding="utf-8")


def analyze(df: pd.DataFrame, tz: str, out: Path, cfg: dict | None = None,
            period: str = "quarter", png: bool = False, synced: str | None = None):
    out.mkdir(parents=True, exist_ok=True)
    periods = build_report(df, tz, cfg, period)

    csv_rows = []
    for p in periods:
        for kind, t in (("project", p["proj"]), ("tag", p["tag"])):
            long = t.stack().rename("hours").reset_index()
            long.columns = ["week_start", "name", "hours"]
            long = long[long["hours"] > 0]
            long.insert(0, "kind", kind)
            long.insert(0, "term", p["label"])
            csv_rows.append(long)
        print(f"  {p['label']:<13} {p['span']:<22} {p['n_weeks']:>4.1f} wk  {p['total']:>7,.0f} h")
    pd.concat(csv_rows).round(2).to_csv(out / "weekly_hours.csv", index=False)

    synced_txt = None
    if synced:
        synced_txt = f"{pd.Timestamp(synced).tz_convert(tz):%b %-d, %Y %-I:%M %p}"
    write_dashboard(periods, out / "dashboard.html", {
        "generated": f"{pd.Timestamp.now(tz=tz):%b %-d, %Y %-I:%M %p}",
        "synced": synced_txt, "tz": tz, "entries": int(len(df)),
    })
    print(f"\nDashboard: {out / 'dashboard.html'}")

    if png:
        plt = setup_matplotlib()
        for old in out.glob("weekly_*.png"):   # names depend on the periods; clear stale ones
            old.unlink()
        for p in periods:
            render_png(p, plt, out)
        print(f"PNG charts: {out}/weekly_*.png")
    print(f"Weekly numbers: {out / 'weekly_hours.csv'}")


# --------------------------------------------------------------------------- #
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--store-key", action="store_true",
                   help="prompt for your API key, save it to the system keychain, and exit")
    p.add_argument("--offline", action="store_true", help="skip the API; use the cache only")
    p.add_argument("--refresh", action="store_true", help="ignore the cache and re-download everything")
    p.add_argument("--since", help="only download entries from this date (YYYY-MM-DD); default: all")
    p.add_argument("--overlap-days", type=int, default=7,
                   help="re-fetch this many days before the last sync to catch edits (default 7)")
    p.add_argument("--budget", type=int, default=28,
                   help="max requests per rolling hour (free plan allows 30; default 28 for headroom)")
    p.add_argument("--no-wait", action="store_true", help="exit instead of sleeping when the budget is used")
    p.add_argument("--workspace", help="workspace name or ID to analyze (default: your active "
                                       "workspace); remembered for later runs")
    p.add_argument("--tz", help="IANA time zone for charts (default: your Clockify setting)")
    p.add_argument("--terms", type=Path, default=HERE / "terms.json",
                   help="JSON file of terms and breaks to chart by (default: terms.json next to "
                        "this script, if present; see examples/mit_terms.json)")
    p.add_argument("--period", choices=sorted(PERIOD_FREQ), default="quarter",
                   help="calendar period for dates no term covers, or for everything when "
                        "there's no terms file (default: quarter)")
    p.add_argument("--png", action="store_true",
                   help="also write one PNG chart per period (needs matplotlib)")
    p.add_argument("--cache-dir", type=Path, default=HERE / "cache")
    p.add_argument("--out-dir", type=Path, default=HERE / "output")
    args = p.parse_args()

    if args.store_key:
        store_api_key()
        return
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    if args.offline:
        df = load_entries(args.cache_dir / "time_entries.parquet")
        print(f"Offline: {len(df)} cached entries")
    else:
        df = sync(args, args.cache_dir)

    meta_path = args.cache_dir / "meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    tz = args.tz or meta.get("time_zone") or "UTC"
    analyze(df, tz, args.out_dir, load_terms_config(args.terms), args.period,
            png=args.png, synced=meta.get("fetched_through"))


if __name__ == "__main__":
    main()
