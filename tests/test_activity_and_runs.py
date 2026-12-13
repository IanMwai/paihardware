"""Run lock, campaign reservation, archive health, and the shorter run listing."""
import datetime as dt
import json
import os
import socket
import subprocess
import sys

import pytest

from gpu_power_monitor import activity, cli, runs_view
from gpu_power_monitor.config import AcquisitionConfig
from gpu_power_monitor.manifest import create_manifest, finalize_manifest, load_manifest, update_manifest
from gpu_power_monitor.utils import TEST_RUNS_SUBDIR


@pytest.fixture
def state(tmp_path, monkeypatch):
    folder = tmp_path / "state"
    monkeypatch.setenv("PAI_STATE_DIR", str(folder))
    monkeypatch.delenv(activity.TOKEN_ENV, raising=False)
    return folder


@pytest.fixture
def output_root(tmp_path, monkeypatch):
    root = tmp_path / "output"
    root.mkdir()
    monkeypatch.setattr(cli, "_output_root", lambda: root)
    return root


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def make_run(parent, name, *, test=False, status="completed", chunk_seconds=None):
    run = parent / name
    run.mkdir(parents=True)
    create_manifest(run, AcquisitionConfig(measurement_name=name, test_run=test))
    (run / "data.csv").write_text("time_s,total_power_w\n0,5\n", encoding="utf-8")
    if chunk_seconds is not None:
        end = dt.datetime(2026, 11, 15, 20, 0, 0) + dt.timedelta(seconds=chunk_seconds)
        import gzip
        (run / f"nidaq_Dev1_20261115_200000000_to_{end:%H%M%S}000.csv.gz").write_bytes(gzip.compress(b"time_s\n0\n"))
    if status == "completed":
        finalize_manifest(run, 1.0)
    else:
        update_manifest(run, status=status, archive_status="archive_error", error="boom")
    return run


# --------------------------------------------------------------------------- lock

def test_lock_blocks_while_holder_alive_and_releases(state):
    with activity.RunLock(state, run_id="a_run", operator="ian", gpus="GPU2"):
        assert activity.active_run(state)["run_id"] == "a_run"
        # Same process is "alive", so a second lock is refused with the details.
        with pytest.raises(activity.RunBlocked) as err:
            with activity.RunLock(state, run_id="b_run"):
                pass
        assert "a_run" in str(err.value) and "ian" in str(err.value)
    assert activity.active_run(state) is None
    assert not (state / activity.ACTIVE_RUN).exists()


def test_stale_lock_from_dead_process_is_ignored(state):
    state.mkdir()
    (state / activity.ACTIVE_RUN).write_text(json.dumps(
        {"run_id": "old", "pid": dead_pid(), "host": socket.gethostname()}))
    assert activity.active_run(state) is None
    with activity.RunLock(state, run_id="new"):
        assert activity.active_run(state)["run_id"] == "new"


def test_reservation_blocks_others_but_not_its_campaign(state, monkeypatch):
    activity.set_reservation(state, name="gamma2-research", token="t0k", operator="ian",
                             until=(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2)).isoformat(),
                             pid=os.getpid())
    with pytest.raises(activity.RunBlocked) as err:
        with activity.RunLock(state, run_id="intruder"):
            pass
    assert "gamma2-research" in str(err.value) and "--during-campaign" in str(err.value)
    with activity.RunLock(state, run_id="coordinated", during_campaign=True):
        pass
    monkeypatch.setenv(activity.TOKEN_ENV, "t0k")
    with activity.RunLock(state, run_id="campaign_run") as lock:
        assert lock.record["campaign"] == "gamma2-research"
    assert activity.clear_reservation(state, "wrong") is False
    assert activity.clear_reservation(state, "t0k") is True
    assert activity.active_reservation(state) is None


def test_expired_or_orphaned_reservation_lapses(state):
    past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).isoformat()
    activity.set_reservation(state, name="old", token="x", until=past)
    assert activity.active_reservation(state) is None
    activity.set_reservation(state, name="orphan", token="y", pid=dead_pid())
    assert activity.active_reservation(state) is None


def test_archive_health_keeps_first_failure_and_clears(state):
    activity.record_archive_health(state, ok=False, reason="session expired")
    first = activity.archive_health(state)["failing_since"]
    activity.record_archive_health(state, ok=False, reason="still expired")
    assert activity.archive_health(state)["failing_since"] == first
    assert "still expired" in activity.archive_problem(state)
    activity.record_archive_health(state, ok=True)
    assert activity.archive_problem(state) is None


def test_status_banner_quiet_when_idle(state, output_root, capsys):
    assert cli.run_status(banner=True) == 0
    assert capsys.readouterr().out == ""
    assert cli.run_status() == 0
    assert "DAQ is free" in capsys.readouterr().out
    with activity.RunLock(state, run_id="busy_run", operator="admin"):
        cli.run_status(banner=True)
    out = capsys.readouterr().out
    assert "busy_run" in out and "admin" in out


def test_pai_hardware_refuses_while_another_run_holds_the_daq(state, output_root, capsys, monkeypatch):
    called = []
    monkeypatch.setattr(cli, "_hardware_body", lambda *a, **k: called.append(1) or 0)
    with activity.RunLock(state, run_id="research_run", operator="ian"):
        code = cli.run_hardware(simulate=False, display=False, name="kernels", test=True)
    assert code == 3 and not called
    assert "research_run" in capsys.readouterr().out
    # Simulated runs never touch the DAQ, so they are never blocked.
    with activity.RunLock(state, run_id="research_run"):
        assert cli.run_hardware(simulate=True, display=False, name="sim", test=True) == 0


def test_reserve_cli_round_trip(state, output_root, capsys):
    assert cli.run_reserve("set", name="camp", token="abc", until=None, hours=1, gpus="GPU2",
                           pid=os.getpid(), operator="ian") == 0
    assert activity.active_reservation(state)["name"] == "camp"
    assert cli.run_reserve("set", name="other", token="zzz", until=None, hours=1, gpus=None,
                           pid=None, operator=None) == 1
    assert cli.run_reserve("clear", name=None, token="abc", until=None, hours=None, gpus=None,
                           pid=None, operator=None) == 0
    assert activity.active_reservation(state) is None


# --------------------------------------------------------------------------- listing

def test_runs_sorted_by_start_time_not_mtime(output_root):
    old = make_run(output_root, "g2_a_20261026_020021")
    new = make_run(output_root, "g2_b_20261115_200721")
    os.utime(old / "manifest.json")  # an archive update touches the old run
    os.utime(old)
    assert [r.name for r in cli._list_runs()] == [new.name, old.name]


def test_default_list_is_short_with_attention_first(output_root, state, capsys):
    for day in range(1, 31):
        make_run(output_root, f"g2_research_v1_x{day}_s17_202611{day:02d}_010101")
    make_run(output_root, "g2_research_v1_four_s41_20261101_000000", status="error")
    assert cli.run_runs("list", None) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("31 runs:")
    assert "Needs a look:" in out and "four_s41" in out.split("Most recent:")[0]
    assert "... 15 more: pai runs list --all" in out
    assert cli.run_runs("list", None, show_all=True) == 0
    assert len([l for l in capsys.readouterr().out.splitlines() if l.startswith("  g2_")]) == 31
    assert cli.run_runs("list", None, state="errored") == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1 and lines[0].startswith("g2_research_v1_four_s41")


def test_list_filters_and_summary(output_root, state, capsys):
    make_run(output_root, "g2_research_v1_qa_s17_20261026_043750")
    make_run(output_root, "g2_research_v1_qa_s29_20261114_110203")
    make_run(output_root / TEST_RUNS_SUBDIR, "g2_kernels_20261115_200606", test=True)
    assert cli.run_runs("list", None, match="kernels") == 0
    out = capsys.readouterr().out
    assert "g2_kernels" in out and "research" not in out
    assert cli.run_runs("list", None, since="2026-11-01") == 0
    out = capsys.readouterr().out
    assert "s29" in out and "s17" not in out
    assert cli.run_runs("summary", None) == 0
    out = capsys.readouterr().out
    assert "g2_research_v1" in out and "2 runs" in out and "g2_kernels" in out


def test_list_shows_archive_problem_first(output_root, state, capsys):
    make_run(output_root, "g2_x_20261115_000000")
    activity.record_archive_health(state, ok=False, reason="The Globus session expired. Renew it: X")
    cli.run_runs("list", None)
    assert capsys.readouterr().out.startswith("[WARN] Globus pushes failing since")


# --------------------------------------------------------------------------- errored runs

def test_triage_marks_long_errored_runs_partial(output_root):
    long_run = make_run(output_root, "g2_long_20261115_000000", status="error", chunk_seconds=7200)
    short_run = make_run(output_root, "g2_short_20261115_000001", status="error", chunk_seconds=5)
    assert runs_view.triage_errored(long_run) == "partial"
    data = load_manifest(long_run)
    assert data["run_kind"] == "partial" and data["archive_status"] == "ready_to_archive"
    assert data["partial"]["recorded_seconds"] == 7200 and data["partial"]["valid_until"]
    assert data["files"]
    assert runs_view.triage_errored(short_run) == "trivial"
    assert load_manifest(short_run)["run_kind"] == "archive"
    assert cli._archive_label(long_run).startswith("partial, 2.0 h of data")


def test_clean_lists_then_deletes_only_eligible_runs(output_root, state, capsys, monkeypatch):
    old_test = make_run(output_root / TEST_RUNS_SUBDIR, "g2_sync_test_20261001_000000", test=True)
    new_test = make_run(output_root / TEST_RUNS_SUBDIR, "g2_new_test_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S"),
                        test=True)
    refused = make_run(output_root, "g2_refused_20261001_000001", status="error", chunk_seconds=3)
    partial = make_run(output_root, "g2_partial_20261001_000002", status="error", chunk_seconds=7200)
    keeper = make_run(output_root, "g2_keeper_20261001_000003")
    assert cli.run_runs("clean", None) == 0
    out = capsys.readouterr().out
    assert old_test.name in out and refused.name in out
    assert new_test.name not in out and partial.name not in out and keeper.name not in out
    assert old_test.exists()  # listing only
    assert cli.run_runs("clean", None, yes=True) == 0
    assert not old_test.exists() and not refused.exists()
    assert new_test.exists() and partial.exists() and keeper.exists()


def test_push_ready_records_health_and_queues_partials(output_root, state, monkeypatch, capsys):
    from gpu_power_monitor import globus_push

    make_run(output_root, "g2_done_20261115_000000")
    make_run(output_root, "g2_partial_20261115_000001", status="error", chunk_seconds=7200)
    monkeypatch.setattr(globus_push, "globus_unready_reason", lambda cfg: None)

    def expired(run, cfg, root):
        raise globus_push.GlobusUnavailable("The Globus session expired. Renew it: globus session update x",
                                            kind="session")

    monkeypatch.setattr(globus_push, "push_run", expired)
    assert cli.run_push_ready() == 1
    out = capsys.readouterr().out
    assert "partial run" in out and "Skipping the other 1 run(s)" in out
    assert "session expired" in activity.archive_problem(state)

    submitted = []
    monkeypatch.setattr(globus_push, "push_run", lambda run, cfg, root: submitted.append(run.name) or "task-1")
    assert cli.run_push_ready() == 0
    assert sorted(submitted) == ["g2_done_20261115_000000", "g2_partial_20261115_000001"]
    assert activity.archive_problem(state) is None


def test_broken_pipe_is_quiet(output_root, state):
    for i in range(40):
        make_run(output_root, f"g2_r{i}_202611{(i % 28) + 1:02d}_0{i % 10}0000")
    proc = subprocess.run(
        f"{sys.executable} -c \"import sys; from gpu_power_monitor import cli; "
        f"cli._output_root=lambda: __import__('pathlib').Path(r'{output_root}'); "
        f"sys.argv=['pai','runs','list','--all']; raise SystemExit(cli.entry())\" | head -2",
        shell=True, capture_output=True, text=True,
        env=dict(os.environ, PAI_STATE_DIR=str(state)),
    )
    assert "BrokenPipeError" not in proc.stderr and "Traceback" not in proc.stderr


# --------------------------------------------------------------------------- pause and expected end

def test_paused_reservation_frees_the_daq_for_others_only(state, monkeypatch, capsys):
    activity.set_reservation(state, name="camp", token="tok", operator="pai", pid=os.getpid())
    with pytest.raises(activity.RunBlocked):
        with activity.RunLock(state, run_id="short"):
            pass
    assert activity.pause_reservation(state, token="tok", by="ian", reason="20-minute check")
    with activity.RunLock(state, run_id="short") as lock:  # someone else's short run now starts
        assert "campaign" not in lock.record
        lines = activity.status_lines(state)
    text = "\n".join(lines)
    assert "paused by ian" in text and "20-minute check" in text and "Measurement in progress: short" in text
    assert not activity.pause_reservation(state, token="wrong")
    assert activity.resume_reservation(state, token="tok")
    with pytest.raises(activity.RunBlocked):
        with activity.RunLock(state, run_id="short"):
            pass


def test_status_shows_expected_end(state):
    end = activity.expected_end(3600)
    with activity.RunLock(state, run_id="long_run", operator="ian", expected_end=end):
        text = "\n".join(activity.status_lines(state))
    assert "expected to end about" in text
    assert activity.expected_end(None) is None


def test_status_json_and_reserve_pause_cli(state, output_root, capsys):
    assert cli.run_reserve("set", name="camp", token="abc", until=None, hours=1, gpus=None,
                           pid=os.getpid(), operator="pai") == 0
    assert cli.run_reserve("pause", name=None, token="abc", until=None, hours=None, gpus=None, pid=None,
                           operator=None, by="ian", reason="quick test") == 0
    capsys.readouterr()
    assert cli.run_status(as_json=True) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["active_run"] is None
    assert record["reservation"]["paused"]["by"] == "ian" and "token" not in record["reservation"]
    assert cli.run_reserve("resume", name=None, token="abc", until=None, hours=None, gpus=None, pid=None,
                           operator=None) == 0
    assert "paused" not in activity.active_reservation(state)
    assert cli.main(["reserve", "pause", "--token", "nope", "--by", "x"]) == 1
