"""Who is using the DAQ right now, and is archiving healthy.

Three small JSON files in a machine-wide state folder answer the questions a
person (or `pai hardware`) needs before starting a measurement:

* ``active_run.json`` - written by `pai hardware` for the life of a run. A
  second `pai hardware` on the same machine refuses to start while the
  recorded process is alive, naming the run, who started it and when. NI-DAQmx
  would refuse the second acquisition anyway (one analog-input task per
  device), but only after setup and against whichever run asked second, which
  can be the 12th hour of a campaign.
* ``reservation.json`` - written by `pai-campaign` (through `pai reserve`) for
  the whole campaign, cooldowns included, so nobody starts a run in the gap
  between two campaign runs. Runs started by the campaign carry the
  reservation token and pass; anyone else needs ``--during-campaign``.
  A paused campaign (`pai-campaign pause`) keeps its reservation record but
  marks it paused: it blocks nobody, and `pai status` says who paused it and
  why, so a short run can use the DAQ until the campaign resumes.
* ``archive_health.json`` - written by `pai archive push-ready`, so a failing
  Globus sweep shows up at login and in `pai runs list` instead of only in a
  journal.

The state folder is ``PAI_STATE_DIR`` if set, else ``<output_root>/.pai`` on
Linux (gamma2: shared by every lab member through the ``pai`` group) and
``%ProgramData%\\pai`` on Windows (the lab PC, where each person's runs live in
their own clone but the DAQ is shared). Nothing here ever blocks a run because
a file cannot be read or written: only a live holder blocks.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
from pathlib import Path

from .utils import atomic_replace_text, utc_now_iso

ACTIVE_RUN = "active_run.json"
RESERVATION = "reservation.json"
ARCHIVE_HEALTH = "archive_health.json"
TOKEN_ENV = "PAI_RESERVATION_TOKEN"


def state_dir(output_root: Path) -> Path:
    override = os.environ.get("PAI_STATE_DIR")
    if override:
        return Path(override)
    if os.name == "nt":
        return Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "pai"
    return Path(output_root) / ".pai"


def _read(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(path: Path, data: dict) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_replace_text(path, json.dumps(data, indent=2, sort_keys=True))
        return True
    except OSError:
        return False


def pid_alive(pid) -> bool:
    """Is process ``pid`` running on this machine?"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # alive, owned by someone else
    except OSError:
        return False
    return True


def _holder_alive(record: dict) -> bool:
    # A record from another machine cannot be checked; it is trusted until it
    # expires (reservations) or until someone clears it by hand.
    if record.get("host") and record.get("host") != socket.gethostname():
        return True
    return pid_alive(record.get("pid"))


def _parse_time(value) -> dt.datetime | None:
    try:
        stamp = dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)


def _since(value) -> str:
    stamp = _parse_time(value)
    if stamp is None:
        return "unknown time"
    return stamp.astimezone().strftime("%a %d %b %H:%M")


# --------------------------------------------------------------------------- run lock

class RunBlocked(RuntimeError):
    """Another measurement holds the DAQ (or the machine is reserved)."""


def active_run(folder: Path) -> dict | None:
    """The live active-run record, or None (a dead holder counts as none)."""
    record = _read(Path(folder) / ACTIVE_RUN)
    if record and _holder_alive(record):
        return record
    return None


def describe_run(record: dict) -> str:
    gpus = record.get("gpus") or "all GPUs"
    who = record.get("operator") or "unknown"
    text = f"{record.get('run_id', '?')} on {gpus}, started {_since(record.get('started_at'))} by {who}"
    if record.get("expected_end"):
        text += f", expected to end about {_since(record['expected_end'])}"
    if record.get("campaign"):
        text += f" (campaign {record['campaign']})"
    return text


def expected_end(seconds: float | None) -> str | None:
    """ISO UTC time ``seconds`` from now, or None when the length is unknown."""
    if not seconds or seconds <= 0:
        return None
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=float(seconds))).isoformat(timespec="seconds")


class RunLock:
    """Context manager held by `pai hardware` for the life of one run."""

    def __init__(self, folder: Path, *, run_id: str, operator: str = "", gpus: str = "",
                 test: bool = False, during_campaign: bool = False, expected_end: str | None = None):
        self.folder = Path(folder)
        self.path = self.folder / ACTIVE_RUN
        self.record = {
            "run_id": run_id, "operator": operator, "gpus": gpus, "test": bool(test),
            "pid": os.getpid(), "host": socket.gethostname(), "started_at": utc_now_iso(),
        }
        if expected_end:
            self.record["expected_end"] = expected_end
        self.during_campaign = during_campaign
        self.owned = False

    def __enter__(self) -> "RunLock":
        holder = active_run(self.folder)
        if holder:
            raise RunBlocked(
                f"Another measurement is using the DAQ: {describe_run(holder)}.\n"
                "Two acquisitions cannot share the DAQ; the second one fails and can take the "
                "first down with it. Wait for it to finish, or ask "
                f"{holder.get('operator') or 'whoever started it'}. "
                "If you are sure that run is gone, check with `pai status`."
            )
        reservation = active_reservation(self.folder)
        if reservation and reservation.get("paused") and os.environ.get(TOKEN_ENV) != reservation.get("token"):
            reservation = None  # paused for someone else's short run: the DAQ is free
        if reservation:
            token = os.environ.get(TOKEN_ENV)
            if token and token == reservation.get("token"):
                self.record["campaign"] = reservation.get("name")
            elif not self.during_campaign:
                raise RunBlocked(
                    f"This machine is reserved by campaign {describe_reservation(reservation)}.\n"
                    "Runs started now would collide with the campaign's next run. Ask "
                    f"{reservation.get('operator') or 'the campaign owner'} first; for a coordinated "
                    "test between campaign runs, add --during-campaign."
                )
        self.owned = _write(self.path, self.record)
        if not self.owned:
            print(f"[WARN] Could not record this run in {self.path}; "
                  "other users will not be warned about it.")
        return self

    def __exit__(self, *exc) -> None:
        if not self.owned:
            return
        current = _read(self.path)
        if current and current.get("pid") == self.record["pid"] and current.get("run_id") == self.record["run_id"]:
            try:
                self.path.unlink()
            except OSError:
                pass


# --------------------------------------------------------------------------- reservation

def active_reservation(folder: Path) -> dict | None:
    record = _read(Path(folder) / RESERVATION)
    if not record:
        return None
    until = _parse_time(record.get("until"))
    if until is not None and until < dt.datetime.now(dt.timezone.utc):
        return None
    if record.get("pid") is not None and not _holder_alive(record):
        return None
    return record


def describe_reservation(record: dict) -> str:
    text = f"{record.get('name', '?')} ({record.get('operator') or 'unknown'}"
    if record.get("gpus"):
        text += f", {record['gpus']}"
    until = record.get("until")
    text += f", until about {_since(until)})" if until else ")"
    return text


def set_reservation(folder: Path, *, name: str, token: str, until: str | None = None,
                    operator: str = "", gpus: str = "", pid: int | None = None) -> dict:
    existing = active_reservation(folder)
    if existing and existing.get("token") != token:
        raise RunBlocked(f"Already reserved: {describe_reservation(existing)}")
    record = {"name": name, "token": token, "until": until, "operator": operator, "gpus": gpus,
              "pid": pid, "host": socket.gethostname(), "created_at": utc_now_iso()}
    if not _write(Path(folder) / RESERVATION, record):
        raise OSError(f"cannot write {Path(folder) / RESERVATION}")
    return record


def pause_reservation(folder: Path, *, token: str, by: str = "", reason: str = "") -> bool:
    """Mark the campaign's reservation paused (it then blocks nobody)."""
    path = Path(folder) / RESERVATION
    record = _read(path)
    if not record or record.get("token") != token:
        return False
    record["paused"] = {"by": by, "reason": reason, "since": utc_now_iso()}
    return _write(path, record)


def resume_reservation(folder: Path, *, token: str) -> bool:
    path = Path(folder) / RESERVATION
    record = _read(path)
    if not record or record.get("token") != token:
        return False
    record.pop("paused", None)
    return _write(path, record)


def clear_reservation(folder: Path, token: str | None = None) -> bool:
    path = Path(folder) / RESERVATION
    record = _read(path)
    if record is None:
        return False
    if token is not None and record.get("token") != token:
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------- archive health

def record_archive_health(folder: Path, *, ok: bool, reason: str = "", fix: str = "") -> None:
    """Remember the latest sweep outcome; keeps the first failure time while failing."""
    path = Path(folder) / ARCHIVE_HEALTH
    previous = _read(path) or {}
    now = utc_now_iso()
    record = {"ok": ok, "checked_at": now,
              "last_success_at": now if ok else previous.get("last_success_at")}
    if not ok:
        record.update(reason=reason, fix=fix,
                      failing_since=previous.get("failing_since") if not previous.get("ok", True) else now)
    _write(path, record)


def archive_health(folder: Path) -> dict | None:
    return _read(Path(folder) / ARCHIVE_HEALTH)


def archive_problem(folder: Path) -> str | None:
    """One-line warning when archive pushes are failing, else None."""
    health = archive_health(folder)
    if not health or health.get("ok", True):
        return None
    line = f"Globus pushes failing since {_since(health.get('failing_since'))}: {health.get('reason', 'unknown')}"
    if health.get("fix"):
        line += f"\n  Fix: {health['fix']}"
    return line


# --------------------------------------------------------------------------- status text

def status_record(folder: Path) -> dict:
    """What `pai status --json` prints (read by pai-campaign)."""
    return {"active_run": active_run(folder), "reservation": active_reservation(folder),
            "archive_health": archive_health(folder)}


def status_lines(folder: Path, *, include_idle: bool = True) -> list[str]:
    lines = []
    run = active_run(folder)
    if run:
        lines.append(f"Measurement in progress: {describe_run(run)}.")
    reservation = active_reservation(folder)
    paused = bool(reservation and reservation.get("paused"))
    if paused:
        info = reservation["paused"]
        why = f": {info['reason']}" if info.get("reason") else ""
        lines.append(f"Campaign {reservation.get('name', '?')} is paused by {info.get('by') or 'someone'} "
                     f"since {_since(info.get('since'))}{why}. The DAQ is free for short runs; the campaign "
                     "waits for them to finish when it resumes.")
    elif reservation:
        lines.append(f"Reserved for campaign {describe_reservation(reservation)}.")
    if run or (reservation and not paused):
        lines.append("Please don't start pai hardware, or run jobs on the GPUs being measured, "
                     "without asking first.")
    problem = archive_problem(folder)
    if problem:
        lines.append(problem)
    if not lines and include_idle:
        lines.append("No measurement in progress; the DAQ is free.")
    return lines
