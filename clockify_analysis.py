#!/usr/bin/env python3
"""
Pull your full Clockify time-tracking history, cache it locally, and chart
hours per week by project and by tag, one chart per MIT term (Spring, Summer,
Fall, January; exact dates in ACADEMIC_TERMS).

    python clockify_analysis.py              # sync new entries, then make charts
    python clockify_analysis.py --offline    # charts from the cache only (0 API calls)
    python clockify_analysis.py --refresh    # re-download everything

API budget (free plan: 30 requests/hour):
  * first run:  1 call for /user + 1 call per 1000 time entries (plus at most
    one more to confirm the last page)
  * later runs: usually 1 call (the user/workspace IDs are cached; only the
    window since the last sync, plus a small overlap, is fetched)
API key: looked up in the macOS Keychain first (save it once with --store-key),
then CLOCKIFY_API_KEY from the environment or a .env file.

Every request is logged in cache/request_log.json and the script pauses rather
than go over the hourly limit.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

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
    """macOS Keychain first (via `keyring`), then the CLOCKIFY_API_KEY env var / .env."""
    try:
        import keyring
        key = keyring.get_password(KEYCHAIN_SERVICE, _keychain_account())
        if key:
            print("Using API key from the Keychain")
            return key.strip()
    except Exception as exc:  # keyring missing, Keychain locked, access denied...
        print(f"  (Keychain lookup skipped: {type(exc).__name__})")

    load_dotenv(HERE / ".env")
    load_dotenv()  # also pick up a .env in the current directory
    key = os.getenv("CLOCKIFY_API_KEY")
    if key:
        print("Using API key from CLOCKIFY_API_KEY (.env / environment)")
        return key.strip()
    sys.exit("No API key found. Store it in the Keychain with\n"
             "    python3 clockify_analysis.py --store-key\n"
             "or put CLOCKIFY_API_KEY in clockify_analysis/.env, or run with --offline.")


def store_api_key() -> None:
    import getpass
    import keyring
    key = getpass.getpass("Paste your Clockify API key (input hidden): ").strip()
    if not key:
        sys.exit("No key entered; nothing stored.")
    keyring.set_password(KEYCHAIN_SERVICE, _keychain_account(), key)
    print(f"Saved to the macOS Keychain (service '{KEYCHAIN_SERVICE}'). "
          "You can now delete the key from .env.")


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
            "workspace_id": u.get("activeWorkspace") or u["defaultWorkspace"],
            "time_zone": (u.get("settings") or {}).get("timeZone") or "UTC",
        })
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
# Semesters                                                                   #
# --------------------------------------------------------------------------- #
# MIT term dates (registrar.mit.edu). Spring starts on the first day of
# classes, fall on the day after Labor Day. Each term ends on the last day you
# logged an entry with the word "final" in its description (e.g. "6.1800 final");
# if there is none yet, it ends on the registrar's last day of final exams (the
# third date below). Summer and January (winter break + IAP) are the gaps
# between terms. Add each new academic year's dates here.
ACADEMIC_TERMS = [
    ("Spring", "2026-02-02", "2026-05-20"),
    ("Fall",   "2026-09-08", "2026-12-18"),   # Labor Day 2026 was Sep 7
    ("Spring", "2027-02-01", "2027-05-19"),
]
# School breaks (MIT calendar Mon-Fri, padded with the weekends around them).
# They're shaded on the charts and left out of the averages, so the averages
# show a typical school week. Add new ones here.
BREAKS = [
    ("Spring break", "2026-03-21", "2026-03-29"),   # Mon-Fri Mar 23-27
    ("Thanksgiving", "2026-11-26", "2026-11-29"),   # Thu-Fri Nov 26-27
    ("Spring break", "2027-03-20", "2027-03-28"),   # Mon-Fri Mar 22-26
]


def breaks_within(start: pd.Timestamp, end: pd.Timestamp):
    """Breaks overlapping [start, end], clipped to it: (name, first day, last day)."""
    out = []
    for name, b0, b1 in BREAKS:
        b0, b1 = max(pd.Timestamp(b0), start), min(pd.Timestamp(b1), end)
        if b0 <= b1:
            out.append((name, b0, b1))
    return out


FINAL_PATTERN = r"\bfinals?\b"  # "final" or "finals", not "finale"/"finalize"


def last_final_day(d: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.Timestamp | None:
    """Last local day in [start, end] with an entry whose description says 'final'."""
    days = d["start_local"].dt.normalize()
    hit = d["description"].str.contains(FINAL_PATTERN, case=False, regex=True, na=False)
    hits = days[hit & (days >= start) & (days <= end)]
    return hits.max() if len(hits) else None


def build_terms(d: pd.DataFrame) -> list[tuple[str, pd.Timestamp, pd.Timestamp]]:
    terms, prev_end = [], None
    for kind, start, reg_end in ACADEMIC_TERMS:
        start, reg_end = pd.Timestamp(start), pd.Timestamp(reg_end)
        logged = last_final_day(d, start, reg_end)
        end = logged if logged is not None else reg_end
        if prev_end is not None and start > prev_end + pd.Timedelta(days=1):
            gap = "Summer" if kind == "Fall" else "January"
            terms.append((f"{gap} {start.year}", prev_end + pd.Timedelta(days=1),
                          start - pd.Timedelta(days=1)))
        name = f"{kind} {start.year}"
        terms.append((name, start, end))
        if start <= d["start_local"].max():
            how = "last logged final" if logged is not None else "registrar's last exam day (no final logged)"
            print(f"  {name} ends {end:%a %b %-d} ({how})")
        prev_end = end
    return terms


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
    """Split entries at midnight -> (day, hours, project, tags), so an entry
    that crosses into a new week is counted in both weeks correctly."""
    rows = []
    for s, e, proj, tags in zip(d["start_local"], d["end_local"], d["project"], d["tags"]):
        cur = s
        while cur < e:
            day = cur.normalize()
            nxt = min(day + pd.Timedelta(days=1), e)
            rows.append((day, (nxt - cur).total_seconds() / 3600, proj, tags))
            cur = nxt
    out = pd.DataFrame(rows, columns=["day", "hours", "project", "tags"])
    out["week"] = out["day"] - pd.to_timedelta(out["day"].dt.dayofweek, unit="D")  # Monday
    return out


def weekly_table(parts: pd.DataFrame, key: str, all_weeks: pd.DatetimeIndex) -> pd.DataFrame:
    """weeks x categories table of hours."""
    t = parts.groupby(["week", key])["hours"].sum().unstack(fill_value=0.0)
    return t.reindex(all_weeks, fill_value=0.0)


def tag_parts(parts: pd.DataFrame) -> tuple[pd.DataFrame, float]:
    """Explode tags; an entry with k tags gives 1/k of its time to each, so the
    stacked bars add up to real hours. Untagged time is returned separately."""
    tagged = parts[parts["tags"] != ""].copy()
    untagged_hours = parts.loc[parts["tags"] == "", "hours"].sum()
    tagged["tag"] = tagged["tags"].str.split("|")
    tagged["hours"] = tagged["hours"] / tagged["tag"].str.len()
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


def color_of(i: int, col: str, palette: list[str]) -> str:
    return OTHER_GRAY if col == "Other" else palette[i]


def stacked_weeks(ax, t: pd.DataFrame, title: str, palette: list[str], xlabels: list[str],
                  breaks=()):
    import numpy as np
    x = np.arange(len(t))
    bottom = np.zeros(len(t))
    for i, col in enumerate(t.columns):
        ax.bar(x, t[col].values, bottom=bottom, width=0.8, color=color_of(i, col, palette),
               edgecolor="white", linewidth=1)
        bottom += t[col].values
    for xi, v in zip(x, bottom):       # weekly total above each bar
        if v > 0:
            ax.text(xi, v, f"{v:.0f}" if v >= 1 else f"{v:.1f}", ha="center", va="bottom", fontsize=7.5, color=TEXT2)
    ax.set_xticks(x, xlabels, rotation=45, ha="right", fontsize=8.5)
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


def average_bars(ax, t: pd.DataFrame, palette: list[str], n_weeks: float, title: str):
    """Average hours/week per category; same colors and order as the stack,
    so it doubles as the legend. n_weeks = days counted / 7, so partial weeks
    at the term's edges don't drag the average down."""
    avg = t.sum() / n_weeks
    y = range(len(avg))
    ax.barh(list(y), avg.values, height=0.7,
            color=[color_of(i, c, palette) for i, c in enumerate(avg.index)])
    ax.set_yticks(list(y), avg.index, fontsize=9.5, color=TEXT)
    ax.invert_yaxis()
    for yi, v in zip(y, avg.values):
        ax.text(v, yi, f"  {v:.1f} h", va="center", fontsize=9, color=TEXT2)
    ax.set_xlim(0, max(avg.max(), 0.1) * 1.35)
    ax.grid(axis="y", visible=False)
    ax.tick_params(axis="y", length=0)
    ax.set_xlabel("Hours per week")
    ax.set_title(title)


def analyze(df: pd.DataFrame, tz: str, out: Path):
    if df.empty:
        sys.exit("No time entries to analyze.")
    plt = setup_matplotlib()
    out.mkdir(parents=True, exist_ok=True)

    d = prepare(df, tz)
    terms = build_terms(d)
    parts = split_by_day(d)
    parts["term"] = parts["day"].map(lambda day: term_of(day, terms))   # each day -> its term
    last_day = parts["day"].max()

    outside = parts[parts["term"].isna()]
    if len(outside):
        print(f"  Note: {outside['hours'].sum():,.0f} h between {outside['day'].min():%Y-%m-%d} and "
              f"{outside['day'].max():%Y-%m-%d} fall outside ACADEMIC_TERMS; add those dates to chart them.")
    tags_exploded, _ = tag_parts(parts)

    for old in out.glob("weekly_*.png"):       # names depend on the terms; clear stale ones
        old.unlink()

    csv_rows = []
    for label, t_start, t_end in terms:
        sem = parts[parts["term"] == label]
        if sem.empty:
            continue
        end = min(t_end, last_day)                # a term in progress counts only up to today
        n_weeks = ((end - t_start).days + 1) / 7
        brks = breaks_within(t_start, end)
        break_days = set()
        for _, b0, b1 in brks:
            break_days.update(pd.date_range(b0, b1))
        avg_weeks = n_weeks - len(break_days) / 7   # averages leave break days out
        sem_nb = sem[~sem["day"].isin(break_days)]
        avg_title = "Average per week, excl. breaks" if brks else "Average per week"
        weeks = pd.date_range(t_start - pd.Timedelta(days=t_start.dayofweek),
                              end - pd.Timedelta(days=end.dayofweek), freq="7D")
        xlabels = []
        for w in weeks:
            partial = w < t_start or w + pd.Timedelta(days=6) > end
            xlabels.append(f"{max(w, t_start):%b %-d}" + ("*" if partial else ""))

        proj = weekly_table(sem, "project", weeks)
        sem_tags = tags_exploded[tags_exploded["term"] == label]
        tag = weekly_table(sem_tags, "tag", weeks) if len(sem_tags) else pd.DataFrame(index=weeks)
        untagged = sem.loc[sem["tags"] == "", "hours"].sum()

        for kind, t in (("project", proj), ("tag", tag)):
            long = t.stack().rename("hours").reset_index()
            long.columns = ["week_start", "name", "hours"]
            long = long[long["hours"] > 0]
            long.insert(0, "kind", kind)
            long.insert(0, "term", label)
            csv_rows.append(long)

        span = f"{t_start:%b %-d} – {end:%b %-d}" + (" so far" if end < t_end else "")
        n_tag_panels = 1 if tag.shape[1] else 0
        fig, axes = plt.subplots(1 + n_tag_panels, 2, figsize=(15, 5.2 * (1 + n_tag_panels)),
                                 squeeze=False, gridspec_kw={"width_ratios": [3.3, 1]})
        proj_nb = weekly_table(sem_nb, "project", weeks)
        p_fold = fold_other(proj, rank=proj_nb.sum())
        stacked_weeks(axes[0, 0], p_fold,
                      f"{label} ({span})  ·  hours per week by project  "
                      f"({sem['hours'].sum():,.0f} h over {n_weeks:.1f} weeks)", PROJECT_COLORS, xlabels, brks)
        average_bars(axes[0, 1], fold_like(proj_nb, p_fold.columns),
                     PROJECT_COLORS, avg_weeks, avg_title)
        notes = []
        if any(l.endswith("*") for l in xlabels):
            notes.append("* Partial week: the term starts or ends partway through it.")
        for name, b0, b1 in brks:
            hrs = sem.loc[sem["day"].between(b0, b1), "hours"].sum()
            notes.append(f"Shaded: {name} ({b0:%b %-d} – {b1:%b %-d}, {hrs:,.0f} h), "
                         "left out of the averages.")
        if n_tag_panels:
            sem_tags_nb = sem_tags[~sem_tags["day"].isin(break_days)]
            tag_nb = weekly_table(sem_tags_nb, "tag", weeks)
            t_fold = fold_other(tag, rank=tag_nb.sum())
            stacked_weeks(axes[1, 0], t_fold,
                          f"{label}  ·  hours per week by tag  "
                          f"(untagged time not shown: {untagged:,.0f} h)", TAG_COLORS, xlabels, brks)
            average_bars(axes[1, 1], fold_like(tag_nb, t_fold.columns),
                         TAG_COLORS, avg_weeks, avg_title)
            notes.append("An entry with several tags splits its time evenly between them.")
        axes[-1, 0].text(0, -0.2, "\n".join(notes), transform=axes[-1, 0].transAxes,
                         fontsize=8, color=TEXT2, va="top")
        fig.tight_layout()
        path = out / f"weekly_{t_start:%Y-%m-%d}_{label.split()[0].lower()}.png"
        fig.savefig(path, dpi=150)
        plt.close(fig)
        print(f"  {label:<13} {span:<22} {n_weeks:>4.1f} wk  {sem['hours'].sum():>7,.0f} h  -> {path.name}")

    pd.concat(csv_rows).round(2).to_csv(out / "weekly_hours.csv", index=False)
    print(f"\nCharts and weekly_hours.csv written to {out}")


# --------------------------------------------------------------------------- #
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--store-key", action="store_true",
                   help="prompt for your API key, save it to the macOS Keychain, and exit")
    p.add_argument("--offline", action="store_true", help="skip the API; use the cache only")
    p.add_argument("--refresh", action="store_true", help="ignore the cache and re-download everything")
    p.add_argument("--since", help="only download entries from this date (YYYY-MM-DD); default: all")
    p.add_argument("--overlap-days", type=int, default=7,
                   help="re-fetch this many days before the last sync to catch edits (default 7)")
    p.add_argument("--budget", type=int, default=28,
                   help="max requests per rolling hour (free plan allows 30; default 28 for headroom)")
    p.add_argument("--no-wait", action="store_true", help="exit instead of sleeping when the budget is used")
    p.add_argument("--tz", help="IANA time zone for charts (default: your Clockify setting)")
    p.add_argument("--cache-dir", type=Path, default=HERE / "cache")
    p.add_argument("--out-dir", type=Path, default=HERE / "charts")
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
    analyze(df, tz, args.out_dir)


if __name__ == "__main__":
    main()
