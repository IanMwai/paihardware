"""Listing, summarising and tidying the runs on this machine.

`pai runs list` used to print every run ever recorded, sorted by when its
manifest last changed, so an archive status update moved a month-old run to
the top. This module sorts by the time in the run id, shows a short default
view (counts, what needs attention, the most recent), and implements
`pai runs summary` (one line per campaign prefix) and `pai runs clean`
(old test runs and errored runs that recorded almost nothing).

Errored runs are triaged rather than all kept or all deleted. Data written
before an error is valid up to the error, so a run that recorded a useful
amount becomes ``run_kind: partial`` with ``valid_until`` and is archived like
any other run (same-seed reruns make those hours a repeatability check). A
run that recorded only a few seconds (a refused start, a collision) is a
cleanup candidate.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from pathlib import Path

# Run folders end in _YYYYMMDD_HHMMSS (optionally _N for a same-second clash).
_STAMP = re.compile(r"_(\d{8})_(\d{6})(?:_\d+)?$")
# Chunk names: <prefix>_YYYYMMDD_HHMMSSmmm_to_HHMMSSmmm.csv[.gz]
_CHUNK = re.compile(r"_(\d{8})_(\d{9})_to_(\d{9})\.csv(?:\.gz)?$")

TRIVIAL_SECONDS = 300.0       # errored runs shorter than this are cleanup candidates
TRIVIAL_FRACTION = 0.05       # ... or shorter than 5% of the planned length
ERRORED_GRACE_DAYS = 7
TEST_MAX_AGE_DAYS = 14

CATEGORY_ORDER = ("in progress", "needs attention", "waiting for archive", "archived", "partial", "test", "other")


def run_started(run: Path) -> dt.datetime:
    """Start time from the run id, else the manifest, else the folder time."""
    match = _STAMP.search(run.name)
    if match:
        try:
            return dt.datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            pass
    try:
        from .manifest import load_manifest

        started = load_manifest(run).get("started_at")
        if started:
            stamp = dt.datetime.fromisoformat(started)
            return stamp.astimezone().replace(tzinfo=None) if stamp.tzinfo else stamp
    except (OSError, ValueError):
        pass
    try:
        return dt.datetime.fromtimestamp(run.stat().st_mtime)
    except OSError:
        return dt.datetime.min


def run_base(name: str) -> str:
    """The name without its _YYYYMMDD_HHMMSS suffix."""
    return _STAMP.sub("", name)


def run_prefix(name: str, parts: int = 3) -> str:
    """Campaign-level prefix, e.g. g2_research_v1_tokens_p128_o32_s29 -> g2_research_v1."""
    return "_".join(run_base(name).split("_")[:max(1, parts)])


def category(label: str) -> str:
    """Group a `pai runs list` label into a section."""
    label = label.lower()
    if "in progress" in label or label.startswith("run ") and any(
            word in label for word in ("starting", "stopping", "finalizing", "exporting")):
        return "in progress"
    if any(word in label for word in ("errored", "interrupted", "failed", "error", "stale", "no manifest")):
        return "needs attention"
    if label in ("ready to archive", "transfer pending"):
        return "waiting for archive"
    if label.startswith("archived"):
        return "archived"
    if label.startswith("partial"):
        return "partial"
    if label.startswith("test run"):
        return "test"
    return "other"


@dataclass
class Entry:
    path: Path
    label: str
    started: dt.datetime
    note: str = ""

    @property
    def category(self) -> str:
        return category(self.label)


def sort_runs(runs: list[Path]) -> list[Path]:
    return sorted(runs, key=run_started, reverse=True)


def filter_entries(entries: list[Entry], *, state: str | None = None, since: dt.datetime | None = None,
                   match: str | None = None) -> list[Entry]:
    out = entries
    if state:
        wanted = {
            "errored": ("needs attention",), "attention": ("needs attention",),
            "pending": ("waiting for archive",), "archived": ("archived",), "test": ("test",),
            "partial": ("partial",), "running": ("in progress",), "in-progress": ("in progress",),
        }.get(state, (state,))
        out = [e for e in out if e.category in wanted]
    if since:
        out = [e for e in out if e.started >= since]
    if match:
        out = [e for e in out if match.lower() in e.path.name.lower()]
    return out


def counts_line(entries: list[Entry]) -> str:
    counts: dict[str, int] = {}
    for e in entries:
        counts[e.category] = counts.get(e.category, 0) + 1
    parts = [f"{counts[c]} {c}" for c in CATEGORY_ORDER if counts.get(c)]
    return f"{len(entries)} runs: " + ", ".join(parts) if parts else "no runs"


def _line(e: Entry) -> str:
    return f"  {e.path.name}   [{e.label}]{e.note}"


def render_list(entries: list[Entry], *, show_all: bool = False, limit: int = 15,
                filtered: bool = False) -> list[str]:
    """Default view: counts, runs needing attention, then the most recent."""
    if not entries:
        return ["  (no matching runs)"]
    if show_all or filtered:
        return [_line(e) for e in entries]
    lines = [counts_line(entries)]
    urgent = [e for e in entries if e.category in ("in progress", "needs attention")]
    shown = set()
    if urgent:
        lines.append("")
        lines.append("Needs a look:")
        for e in urgent:
            lines.append(_line(e))
            shown.add(e.path)
    recent = [e for e in entries if e.path not in shown][:limit]
    if recent:
        lines.append("")
        lines.append("Most recent:")
        lines += [_line(e) for e in recent]
    rest = len(entries) - len(shown) - len(recent)
    if rest > 0:
        lines.append(f"  ... {rest} more: pai runs list --all   (or --state, --since, --match)")
    return lines


def render_summary(entries: list[Entry], parts: int = 3) -> list[str]:
    groups: dict[str, list[Entry]] = {}
    for e in entries:
        groups.setdefault(run_prefix(e.path.name, parts), []).append(e)
    rows = []
    for prefix, items in sorted(groups.items(), key=lambda kv: max(e.started for e in kv[1]), reverse=True):
        counts: dict[str, int] = {}
        for e in items:
            counts[e.category] = counts.get(e.category, 0) + 1
        first = min(e.started for e in items).strftime("%d %b")
        last = max(e.started for e in items).strftime("%d %b")
        span = first if first == last else f"{first} - {last}"
        detail = ", ".join(f"{counts[c]} {c}" for c in CATEGORY_ORDER if counts.get(c))
        rows.append(f"  {prefix:<28} {len(items):>4} runs  ({span})  {detail}")
    return rows


# --------------------------------------------------------------------------- errored-run triage

def recorded_seconds(run: Path) -> float:
    """How much data a run recorded, from its chunk names (no file reading)."""
    total = 0.0
    for path in run.iterdir() if run.is_dir() else ():
        match = _CHUNK.search(path.name)
        if not match:
            continue
        day = dt.datetime.strptime(match.group(1), "%Y%m%d")
        start = day + _hms_ms(match.group(2))
        end = day + _hms_ms(match.group(3))
        if end < start:
            end += dt.timedelta(days=1)
        total += (end - start).total_seconds()
    return total


def _hms_ms(text: str) -> dt.timedelta:
    return dt.timedelta(hours=int(text[0:2]), minutes=int(text[2:4]), seconds=int(text[4:6]),
                        milliseconds=int(text[6:9]))


def last_sample_time(run: Path) -> str | None:
    """Wall time of the end of the last closed chunk (ISO, local), if any."""
    latest = None
    for path in run.iterdir() if run.is_dir() else ():
        match = _CHUNK.search(path.name)
        if not match:
            continue
        day = dt.datetime.strptime(match.group(1), "%Y%m%d")
        start = day + _hms_ms(match.group(2))
        end = day + _hms_ms(match.group(3))
        if end < start:
            end += dt.timedelta(days=1)
        latest = end if latest is None or end > latest else latest
    return latest.isoformat(timespec="milliseconds") if latest else None


def planned_seconds(data: dict) -> float | None:
    for key in ("planned_seconds", "workload_seconds", "duration_sec"):
        value = data.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return float(value)
    meta = data.get("workload") or {}
    hours = meta.get("wall_hours") if isinstance(meta, dict) else None
    if isinstance(hours, (int, float)) and hours > 0:
        return float(hours) * 3600
    return None


def is_trivial(seconds: float, planned: float | None) -> bool:
    if seconds < TRIVIAL_SECONDS:
        return True
    return bool(planned) and seconds < TRIVIAL_FRACTION * planned


def triage_errored(run: Path) -> str | None:
    """Mark an errored/interrupted archive run as partial if it recorded enough.

    Returns "partial", "trivial", or None (not an errored archive run / left
    alone). Never deletes anything; `pai runs clean` does that, on request.
    """
    from .manifest import build_file_inventory, load_manifest, update_manifest

    try:
        data = load_manifest(run)
    except (OSError, ValueError):
        return None
    if data.get("status") not in ("error", "interrupted") or data.get("run_kind", "archive") != "archive":
        return None
    seconds = recorded_seconds(run)
    if is_trivial(seconds, planned_seconds(data)):
        return "trivial"
    try:
        files = build_file_inventory(run)
    except Exception as exc:  # e.g. a corrupt chunk: leave the run for a person to look at
        print(f"[WARN] {run.name}: not queued as a partial run, its files did not verify ({exc})")
        return None
    update_manifest(
        run, run_kind="partial", archive_status="ready_to_archive", files=files,
        partial={"recorded_seconds": round(seconds, 3), "valid_until": last_sample_time(run),
                 "original_status": data.get("status"), "error": data.get("error"),
                 "planned_seconds": planned_seconds(data)},
    )
    return "partial"


def cleanup_candidates(entries: list[Entry], *, tests: bool, errored: bool,
                       test_age_days: float = TEST_MAX_AGE_DAYS,
                       errored_age_days: float = ERRORED_GRACE_DAYS) -> list[tuple[Entry, str]]:
    """(entry, reason) for runs `pai runs clean` would delete. Nothing archived,
    nothing in progress, nothing partial."""
    from .manifest import load_manifest

    now = dt.datetime.now()
    out = []
    for e in entries:
        if e.category == "in progress":
            continue
        age = (now - e.started).total_seconds() / 86400
        try:
            data = load_manifest(e.path)
        except (OSError, ValueError):
            data = {}
        if data.get("archive_status") in ("transfer_pending", "archived_verified", "cleanup_eligible"):
            continue
        kind = data.get("run_kind", "archive")
        if tests and kind == "test" and data.get("status") != "running" and age >= test_age_days:
            out.append((e, f"test run, {age:.0f} days old"))
            continue
        if errored and kind == "archive" and data.get("status") in ("error", "interrupted") \
                and age >= errored_age_days:
            seconds = recorded_seconds(e.path)
            if is_trivial(seconds, planned_seconds(data)):
                out.append((e, f"errored after {seconds:.0f} s of data, {age:.0f} days old"))
        if errored and kind == "test" and data.get("status") in ("error", "interrupted") \
                and age >= errored_age_days and not tests:
            out.append((e, f"errored test run, {age:.0f} days old"))
    return out
