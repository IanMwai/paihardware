import csv
import json

from gpu_power_monitor import cli
from gpu_power_monitor.dataset import build_index, load_exclusions


def put(root, name, **manifest):
    d = root / name
    d.mkdir()
    (d / "manifest.json").write_text(json.dumps(dict(run_id=name, **manifest)))
    return d


def test_index_partial_excluded(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    put(runs, "g2_ok_20261115_000000", status="completed", run_kind="archive", machine="gamma2",
        sample_rate_hz=10000.0, channels={"gpus": [{"label": "GPU2"}]},
        gpus=[{"index": 1, "name": "NVIDIA TITAN RTX"}],
        workload={"workload": "nhpp-load", "type": "inference", "model": "Qwen", "seed": 17},
        stats={"average_power_w": 120.5, "energy_j": 9.0},
        files=[{"path": "a", "size_bytes": 10}, {"path": "b", "size_bytes": 5}],
        nvml={"gpu_ids": ["GPU-x"], "gpu_processes": [{"process_name": "python"}, {"process_name": "python"}]})
    put(runs, "g2_part_20261115_000001", status="error", run_kind="partial",
        partial={"recorded_seconds": 7200, "valid_until": "2026-11-15T22:00:00", "error": "overrun"})
    put(runs, "g2_test_20261115_000002", status="completed", run_kind="test")
    put(runs, "g2_err_20261115_000003", status="error")
    put(runs, "g2_bad_20261115_000004", status="completed")
    (runs / "no_manifest").mkdir()
    tables = build_index(runs, {"g2_bad_20261115_000004": "saturated replay"})
    assert [r["run_id"] for r in tables["index"]] == ["g2_ok_20261115_000000"]
    row = tables["index"][0]
    assert row["daq_gpus"] == "GPU2" and row["gpu_models"] == "NVIDIA TITAN RTX" and row["total_bytes"] == 15
    assert row["gpu_process_names"] == "python" and row["n_gpu_processes"] == 2
    assert tables["partial"][0]["recorded_seconds"] == 7200
    reasons = {r["run_id"]: r["reason"] for r in tables["excluded"]}
    assert reasons == {"g2_test_20261115_000002": "test run", "g2_err_20261115_000003": "status error",
                       "g2_bad_20261115_000004": "saturated replay", "no_manifest": "no readable manifest"}


def test_cli_writes_three_tables_with_repo_exclusions(tmp_path, capsys):
    runs = tmp_path / "runs"
    runs.mkdir()
    put(runs, "g2_replay_qwen7b_azure2024_code_d1_24h_20261019_094253", status="completed")
    put(runs, "g2_ok_20261115_000000", status="completed")
    out = tmp_path / "idx"
    assert cli.run_dataset_index(runs, out=out, exclusions=None) == 0
    rows = list(csv.DictReader((out / "index.csv").open()))
    assert [r["run_id"] for r in rows] == ["g2_ok_20261115_000000"]
    excluded = list(csv.DictReader((out / "excluded.csv").open()))
    assert "fleet rate" in excluded[0]["reason"]
    assert (out / "partial.csv").exists()


def test_exclusions_file_formats(tmp_path):
    p = tmp_path / "x.yaml"
    p.write_text("exclude:\n  run_a: because\n")
    assert load_exclusions(p) == {"run_a": "because"}
    assert load_exclusions(tmp_path / "missing.yaml") == {}


def test_local_test_folder_is_not_listed_as_a_run(tmp_path):
    (tmp_path / "test" / "some_test_run").mkdir(parents=True)
    tables = build_index(tmp_path)
    assert tables["excluded"] == [] and tables["index"] == []
