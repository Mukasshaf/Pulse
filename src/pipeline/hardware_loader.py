"""Map raw ESP32 CSV columns and 66.67 Hz sampling rate to pipeline arrays."""
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

HW_FS: float = 1000.0 / 15.0

COLUMN_MAP = {
    "pulse_raw": "bvp",
    "gsr_raw":   "eda",
}

REQUIRED_COLUMNS = {
    "sample_idx", "timestamp_ms", "pulse_raw", "gsr_raw",
    "acc_x", "acc_y", "acc_z",
}


def load_hardware_csv(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    df   = pd.read_csv(path)

    missing = REQUIRED_COLUMNS - set(df.columns)
    if missing:
        raise ValueError(
            f"hardware CSV missing expected columns: {missing}\n"
            f"  Found: {list(df.columns)}\n"
            f"  File:  {path}"
        )

    ts = df["timestamp_ms"].values.astype(np.int64)
    if np.any(np.diff(ts) < 0):
        n_backwards = int(np.sum(np.diff(ts) < 0))
        raise ValueError(
            f"timestamp_ms is not monotonically increasing in {path.name} "
            f"({n_backwards} backwards steps detected)"
        )

    idx_diffs = np.diff(df["sample_idx"].values)
    gap_events = int(np.sum(idx_diffs != 1))
    if gap_events > 0:
        missed = int(np.sum(idx_diffs[idx_diffs > 1] - 1))
        print(
            f"  [hardware_loader] WARNING: {gap_events} gap event(s) in {path.name} "
            f"({missed} missed sample(s))"
        )

    bvp = df["pulse_raw"].values.astype(np.float32)
    eda = df["gsr_raw"].values.astype(np.float32)
    acc = df[["acc_x", "acc_y", "acc_z"]].values.astype(np.float32)

    fs_dict = {"bvp": HW_FS, "eda": HW_FS, "acc": HW_FS}

    res = {
        "sid":          path.stem,
        "bvp":          bvp,
        "eda":          eda,
        "acc":          acc,
        "labels":       {"bvp": None, "eda": None, "acc": None},
        "fs":           fs_dict,
        "timestamp_ms": ts,
        "sample_idx":   df["sample_idx"].values.astype(np.int64),
    }

    if "unix_ts_ms" in df.columns:
        res["unix_ts_ms"] = df["unix_ts_ms"].values.astype(np.int64)

    return res


def load_condition_log(path: str | Path) -> pd.DataFrame:
    path = Path(path)
    df   = pd.read_csv(path)

    required = {"condition", "start_unix_ms", "end_unix_ms"}
    missing  = required - set(df.columns)
    if missing:
        raise ValueError(
            f"condition log CSV missing columns: {missing}\n"
            f"  Expected: condition, start_unix_ms, end_unix_ms\n"
            f"  Found:    {list(df.columns)}\n"
            f"  File:     {path}\n"
            f"  Produced by src/condition_logger.py — check it wrote correctly."
        )

    df["start_unix_ms"] = df["start_unix_ms"].astype(np.int64)
    df["end_unix_ms"]   = df["end_unix_ms"].astype(np.int64)
    return df


def load_labeled_hardware_csv(csv_path: str | Path,
                               log_path:  str | Path,
                               subject_id: str | None = None) -> dict[str, Any]:
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from condition_labels import CONDITION_TO_LABEL

    data   = load_hardware_csv(csv_path)
    log_df = load_condition_log(log_path)

    if subject_id is not None:
        data["sid"] = subject_id

    if "unix_ts_ms" in data:
        ts = data["unix_ts_ms"]
    else:
        print(
            "  [hardware_loader] WARNING: unix_ts_ms not found in data dict — "
            "falling back to timestamp_ms for condition join. "
            "This is less accurate; ensure serial_reader.py wrote unix_ts_ms."
        )
        ts = data["timestamp_ms"]

    n = len(ts)
    labels_arr = np.zeros(n, dtype=np.int32)

    for _, row in log_df.iterrows():
        cond_name = str(row["condition"]).strip().lower()
        label_id  = CONDITION_TO_LABEL.get(cond_name, 0)
        if label_id == 0:
            print(
                f"  [hardware_loader] WARNING: unknown condition '{cond_name}' "
                f"in log — samples in this interval will be labeled 0 (excluded)."
            )
        mask = (ts >= row["start_unix_ms"]) & (ts < row["end_unix_ms"])
        labels_arr[mask] = label_id

    labeled_n = int(np.sum(labels_arr > 0))
    print(
        f"  [hardware_loader] Label join: {labeled_n}/{n} samples labeled "
        f"({100*labeled_n/n:.1f}%), {n - labeled_n} unlabeled (label=0, will be excluded)"
    )

    data["labels"] = {
        "bvp": labels_arr,
        "eda": labels_arr,
        "acc": labels_arr,
    }
    return data


if __name__ == "__main__":
    import sys
    csv_path = sys.argv[1] if len(sys.argv) > 1 else "recorded_data_120s.csv"
    log_path = sys.argv[2] if len(sys.argv) > 2 else None

    if log_path:
        data = load_labeled_hardware_csv(csv_path, log_path)
        label_counts = {int(k): int(v) for k, v in
                        zip(*np.unique(data["labels"]["bvp"], return_counts=True))}
        print(f"  label distribution: {label_counts}")
    else:
        data = load_hardware_csv(csv_path)

    print(f"\n  hardware_loader -- {data['sid']}")
    print(f"  BVP  shape={data['bvp'].shape}  range=[{data['bvp'].min():.1f}, {data['bvp'].max():.1f}]")
    print(f"  EDA  shape={data['eda'].shape}  range=[{data['eda'].min():.1f}, {data['eda'].max():.1f}]")
    print(f"  ACC  shape={data['acc'].shape}")
    print(f"  fs   = {data['fs']}")
    print(f"  duration = {(data['timestamp_ms'][-1] - data['timestamp_ms'][0]) / 1000:.3f}s")
