"""`pai dataset index`: turn a folder of archived runs into a dataset index.

Every run lands untouched in the flat archive
(``/n/holylabs/lexie_lab/Lab/gpu_power_logs/<run_id>/``). A dataset release is
a query over the runs' manifests, not a reorganisation, so this reads every
``<root>/*/manifest.json`` and writes three tables:

* ``index.csv`` - completed archive runs, one row each: machine, GPUs,
  workload description, power statistics, file count and size.
* ``partial.csv`` - errored runs kept as ``run_kind: partial``, with how much
  they recorded and until when the data is valid.
* ``excluded.csv`` - everything left out, with the reason (test runs, runs
  still open or errored, runs named in the exclusions file).

Run it where the archive is mounted (a FASRC login or compute node) or on a
local folder of runs. Standard library only, apart from PyYAML for the
exclusions file.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

INDEX_COLUMNS = [
    "run_id", "machine", "operator", "started_at", "ended_at", "duration_s", "sample_rate_hz",
    "daq_gpus", "gpu_models", "nvml_gpus", "workload", "workload_type", "model", "profile",
    "experiment_hours", "compress", "rate_scale", "seed", "average_power_w", "peak_power_w",
    "energy_j", "sample_count", "n_files", "total_bytes", "archive_status", "manifest_version",
    "gpu_process_names", "n_gpu_processes", "pipeline_commit", "workload_version", "manifest_sha256",
]
PARTIAL_COLUMNS = INDEX_COLUMNS + ["recorded_seconds", "valid_until", "original_status", "error"]
EXCLUDED_COLUMNS = ["run_id", "reason"]


def load_exclusions(path: Path | None) -> dict[str, str]:
    """``run_id: reason`` pairs (YAML or JSON mapping). Missing file = none."""
    if path is None or not Path(path).exists():
        return {}
    text = Path(path).read_text(encoding="utf-8")
    try:
        import yaml

        data = yaml.safe_load(text) or {}
    except ImportError:
        data = json.loads(text or "{}")
    if isinstance(data, dict) and "exclude" in data:
        data = data["exclude"]
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping of run_id: reason")
    return {str(k): str(v) for k, v in data.items()}


def _join(values) -> str:
    out = []
    for value in values:
        if value not in (None, "") and str(value) not in out:
            out.append(str(value))
    return ";".join(out)


def row_for(run_dir: Path, data: dict, raw: bytes) -> dict:
    workload = data.get("workload") if isinstance(data.get("workload"), dict) else {}
    stats = data.get("stats") or {}
    nvml = data.get("nvml") or {}
    files = data.get("files") or []
    processes = nvml.get("gpu_processes") or []
    channels = data.get("channels") or {}
    row = {
        "run_id": data.get("run_id") or run_dir.name,
        "machine": data.get("machine"),
        "operator": data.get("operator"),
        "started_at": data.get("started_at"),
        "ended_at": data.get("ended_at"),
        "duration_s": data.get("duration_s"),
        "sample_rate_hz": data.get("sample_rate_hz"),
        "daq_gpus": _join(g.get("label") for g in channels.get("gpus") or [] if isinstance(g, dict)),
        "gpu_models": _join(g.get("name") for g in data.get("gpus") or [] if isinstance(g, dict)),
        "nvml_gpus": _join(nvml.get("gpu_ids") or []),
        "workload": workload.get("workload"),
        "workload_type": workload.get("type"),
        "model": workload.get("model"),
        "profile": workload.get("profile"),
        "experiment_hours": workload.get("experiment_hours"),
        "compress": workload.get("compress"),
        "rate_scale": workload.get("rate_scale"),
        "seed": workload.get("seed"),
        "average_power_w": stats.get("average_power_w"),
        "peak_power_w": stats.get("peak_power_w"),
        "energy_j": stats.get("energy_j"),
        "sample_count": stats.get("sample_count"),
        "n_files": len(files),
        "total_bytes": sum(int(f.get("size_bytes") or 0) for f in files if isinstance(f, dict)),
        "archive_status": data.get("archive_status"),
        "manifest_version": data.get("manifest_version", 1),
        "gpu_process_names": _join(p.get("process_name") for p in processes if isinstance(p, dict)),
        "n_gpu_processes": len(processes) if processes else "",
        "pipeline_commit": (data.get("software") or {}).get("pipeline_commit"),
        "workload_version": (data.get("software") or {}).get("workload_version"),
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
    }
    partial = data.get("partial") or {}
    row.update(recorded_seconds=partial.get("recorded_seconds"), valid_until=partial.get("valid_until"),
               original_status=partial.get("original_status"), error=partial.get("error"))
    return row


def build_index(root: Path, exclusions: dict[str, str] | None = None) -> dict[str, list[dict]]:
    exclusions = exclusions or {}
    tables: dict[str, list[dict]] = {"index": [], "partial": [], "excluded": []}
    from .utils import TEST_RUNS_SUBDIR

    # A local output/ folder keeps test runs in output/test/; that folder is
    # not a run (and the archive never has one, since test runs stay local).
    for run_dir in sorted(p for p in Path(root).iterdir()
                          if p.is_dir() and not p.name.startswith(".") and p.name != TEST_RUNS_SUBDIR):
        path = run_dir / "manifest.json"
        try:
            raw = path.read_bytes()
            data = json.loads(raw)
        except (OSError, ValueError):
            tables["excluded"].append({"run_id": run_dir.name, "reason": "no readable manifest"})
            continue
        run_id = data.get("run_id") or run_dir.name
        if run_id in exclusions or run_dir.name in exclusions:
            tables["excluded"].append({"run_id": run_id,
                                       "reason": exclusions.get(run_id) or exclusions.get(run_dir.name)})
            continue
        kind = data.get("run_kind", "archive")
        if kind == "test":
            tables["excluded"].append({"run_id": run_id, "reason": "test run"})
        elif kind == "partial":
            tables["partial"].append(row_for(run_dir, data, raw))
        elif data.get("status") != "completed":
            tables["excluded"].append({"run_id": run_id, "reason": f"status {data.get('status')}"})
        else:
            tables["index"].append(row_for(run_dir, data, raw))
    return tables


def write_index(tables: dict[str, list[dict]], out: Path) -> dict[str, Path]:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    written = {}
    for name, columns in (("index", INDEX_COLUMNS), ("partial", PARTIAL_COLUMNS), ("excluded", EXCLUDED_COLUMNS)):
        path = out / f"{name}.csv"
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            for row in tables[name]:
                writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in columns})
        written[name] = path
    return written
