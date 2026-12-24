"""
evaluate.py
Reproducible evaluation harness for the current Phylax detection pipeline.

Reads test_videos/labels.csv (columns: clip,event_present,event_type), excludes
synthetic clips from all accuracy figures, performs a deterministic stratified
tuning/test split (~30% / ~70%), runs VehicleDetector + VehicleTracker + active
detector plugins, and outputs results.json and RESULTS.md.
"""

import argparse
import csv
import json
import os
import platform
import random
import time
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Tuple

import cv2
import torch

from backend.app.services import config
from backend.app.services.detector import VehicleDetector
from backend.app.services.tracker import VehicleTracker
from detectors import DetectorRegistry

KNOWN_SYNTHETIC_CLIPS = {"sample_crash.mp4", "normal_traffic.mp4"}
VALID_EVENT_TYPES = ("ACCIDENT", "FIGHT", "FALL", "FIRE", "NONE")
DEFAULT_DETECTOR_IDS = ["accident", "fight", "fall", "fire_smoke"]
MIN_SAMPLES_FOR_METRICS = 5


def load_labels(labels_path: str, videos_dir: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Load labels.csv and separate real labelled clips from excluded synthetic clips."""
    if not os.path.exists(labels_path):
        raise FileNotFoundError(
            f"Labels file not found at '{labels_path}'. "
            "Place real clips and labels.csv (clip,event_present,event_type) in test_videos/."
        )

    real_rows: List[Dict[str, Any]] = []
    synthetic_rows: List[Dict[str, Any]] = []

    with open(labels_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        required = {"clip", "event_present", "event_type"}
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            raise ValueError(f"labels.csv must contain columns: {sorted(required)}")

        for raw in reader:
            clip_name = (raw.get("clip") or "").strip()
            if not clip_name:
                continue

            event_present_raw = (raw.get("event_present") or "").strip().lower()
            event_present = event_present_raw in {"yes", "true", "1", "y"}
            event_type = (raw.get("event_type") or "NONE").strip().upper()
            if not event_present:
                event_type = "NONE"
            if event_type not in VALID_EVENT_TYPES:
                raise ValueError(f"Invalid event_type '{event_type}' for clip '{clip_name}'. Expected one of {VALID_EVENT_TYPES}.")

            synth_flag = (raw.get("synthetic") or "").strip().lower() in {"yes", "true", "1", "y"}
            is_synthetic = synth_flag or (os.path.basename(clip_name) in KNOWN_SYNTHETIC_CLIPS)

            clip_path = clip_name if os.path.isabs(clip_name) else os.path.join(videos_dir, clip_name)
            entry = {
                "clip": clip_name,
                "clip_path": clip_path,
                "event_present": event_present,
                "event_type": event_type,
                "synthetic": is_synthetic,
            }
            if is_synthetic:
                synthetic_rows.append(entry)
            else:
                real_rows.append(entry)

    return real_rows, synthetic_rows


def stratified_split(
    rows: List[Dict[str, Any]], tuning_ratio: float = 0.30, seed: int = 42
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deterministically split real clips into tuning (~30%) and test (~70%) sets stratified by event_type."""
    rng = random.Random(seed)
    by_type: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_type[row["event_type"]].append(dict(row))

    tuning: List[Dict[str, Any]] = []
    test: List[Dict[str, Any]] = []

    for event_type in sorted(by_type.keys()):
        group = by_type[event_type]
        rng.shuffle(group)
        if len(group) == 1:
            n_tune = 0
        else:
            n_tune = max(1, round(len(group) * tuning_ratio))
            if n_tune >= len(group):
                n_tune = len(group) - 1
        for item in group[:n_tune]:
            item["split"] = "tuning"
            tuning.append(item)
        for item in group[n_tune:]:
            item["split"] = "test"
            test.append(item)

    return tuning, test


def evaluate_clip(
    entry: Dict[str, Any],
    yolo_detector: VehicleDetector,
    detector_ids: List[str],
) -> Dict[str, Any]:
    """Run the current Phylax detection pipeline on a single video clip."""
    clip_path = entry["clip_path"]
    if not os.path.exists(clip_path):
        raise FileNotFoundError(f"Video clip not found: {clip_path}")

    cap = cv2.VideoCapture(clip_path)
    if not cap.isOpened():
        raise RuntimeError(f"Could not open video clip: {clip_path}")

    fps = cap.get(cv2.CAP_PROP_FPS)
    if not fps or fps <= 0:
        fps = 30.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

    tracker = VehicleTracker()
    plugins = DetectorRegistry.create_instances(enabled_ids=detector_ids)

    first_detection_by_type: Dict[str, Dict[str, Any]] = {}
    event_counts: Counter = Counter()
    first_overall: Optional[Dict[str, Any]] = None

    start_time = time.perf_counter()
    processed_frames = 0

    while True:
        ret, frame = cap.read()
        if not ret:
            break
        processed_frames += 1
        ts_sec = round((processed_frames - 1) / fps, 3)

        detections = yolo_detector.detect(frame)
        tracks = tracker.update(detections, frame)

        for plugin in plugins:
            incidents = plugin.process_frame(
                frame=frame,
                frame_idx=processed_frames,
                timestamp_sec=ts_sec,
                tracks=tracks,
                detections=detections,
                zones=[],
            )
            for inc in incidents:
                event_counts[inc.type] += 1
                info = {
                    "type": inc.type,
                    "detector_id": plugin.detector_id,
                    "frame": inc.frame,
                    "time_sec": inc.timestamp,
                    "confidence": round(float(inc.confidence), 4),
                }
                if first_overall is None:
                    first_overall = info
                if inc.type not in first_detection_by_type:
                    first_detection_by_type[inc.type] = info

    elapsed = time.perf_counter() - start_time
    cap.release()

    proc_fps = round(processed_frames / elapsed, 2) if elapsed > 0 else 0.0
    detected = len(first_detection_by_type) > 0
    primary_type = first_overall["type"] if first_overall else "NONE"
    primary_detector = first_overall["detector_id"] if first_overall else None
    ttfd = first_overall["time_sec"] if first_overall else None

    return {
        "clip": entry["clip"],
        "split": entry.get("split", "all"),
        "ground_truth_event_present": entry["event_present"],
        "ground_truth_event_type": entry["event_type"],
        "detected": detected,
        "detector_type": primary_detector,
        "predicted_primary_type": primary_type,
        "detected_types": sorted(first_detection_by_type.keys()),
        "time_to_first_detection_sec": ttfd,
        "first_detection_frame": first_overall["frame"] if first_overall else None,
        "first_detection_by_type": first_detection_by_type,
        "incident_counts_by_type": dict(event_counts),
        "video_resolution": f"{width}x{height}",
        "video_fps": round(fps, 2),
        "total_frames": processed_frames if total_frames <= 0 else total_frames,
        "processing_time_sec": round(elapsed, 2),
        "processing_fps": proc_fps,
    }


def compute_metrics(clip_results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute per-event-type TP/FP/FN/Precision/Recall/F1 and confusion counts."""
    eval_types = ["ACCIDENT", "FIGHT", "FALL", "FIRE"]
    per_event: Dict[str, Dict[str, Any]] = {}

    for ev_type in eval_types:
        actual_pos = [r for r in clip_results if r["ground_truth_event_type"] == ev_type]
        sample_count = len(actual_pos)

        tp = sum(
            1
            for r in clip_results
            if r["ground_truth_event_type"] == ev_type and ev_type in r["detected_types"]
        )
        fp = sum(
            1
            for r in clip_results
            if r["ground_truth_event_type"] != ev_type and ev_type in r["detected_types"]
        )
        fn = sum(
            1
            for r in clip_results
            if r["ground_truth_event_type"] == ev_type and ev_type not in r["detected_types"]
        )
        tn = sum(
            1
            for r in clip_results
            if r["ground_truth_event_type"] != ev_type and ev_type not in r["detected_types"]
        )

        if sample_count < MIN_SAMPLES_FOR_METRICS:
            per_event[ev_type] = {
                "sample_count": sample_count,
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "tn": tn,
                "precision": None,
                "recall": None,
                "f1": None,
                "status": "too few samples to report",
            }
        else:
            precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else 0.0
            recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else 0.0
            f1 = (
                round(2 * precision * recall / (precision + recall), 4)
                if (precision + recall) > 0
                else 0.0
            )
            per_event[ev_type] = {
                "sample_count": sample_count,
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "tn": tn,
                "precision": precision,
                "recall": recall,
                "f1": f1,
                "status": "ok",
            }

    # Confusion counts (actual ground_truth_event_type -> predicted_primary_type)
    confusion: Dict[str, Dict[str, int]] = {
        actual: {pred: 0 for pred in VALID_EVENT_TYPES} for actual in VALID_EVENT_TYPES
    }
    for r in clip_results:
        actual = r["ground_truth_event_type"]
        pred = r["predicted_primary_type"]
        if pred not in confusion[actual]:
            confusion[actual][pred] = 0
        confusion[actual][pred] += 1

    return {
        "total_clips": len(clip_results),
        "per_event_type": per_event,
        "confusion_counts": confusion,
    }


def collect_hardware_info() -> Dict[str, Any]:
    """Collect CPU/GPU and environment metadata without hardcoding."""
    cuda_available = torch.cuda.is_available()
    gpu_name = torch.cuda.get_device_name(0) if cuda_available else None
    return {
        "os": platform.platform(),
        "processor": platform.processor() or "unknown",
        "cpu_logical_cores": os.cpu_count(),
        "pytorch_version": torch.__version__,
        "cuda_available": cuda_available,
        "device": f"GPU ({gpu_name})" if cuda_available else "CPU",
        "yolo_model": config.YOLO_MODEL_PATH,
        "detect_classes": list(config.DETECT_CLASSES),
        "conf_threshold": config.CONF_THRESHOLD,
        "iou_nms_threshold": config.IOU_NMS_THRESHOLD,
    }


def render_results_markdown(report: Dict[str, Any], command_str: str) -> str:
    """Format RESULTS.md strictly from measured evaluation outputs."""
    hw = report["hardware"]
    counts = report["clip_counts"]
    test_metrics = report["test_metrics"]

    lines = [
        "# Phylax Evaluation Results",
        "",
        "## Exact Command",
        "```bash",
        command_str,
        "```",
        "",
        "## Hardware & Configuration",
        f"- **Compute Device**: {hw['device']}",
        f"- **Processor**: {hw['processor']} ({hw['cpu_logical_cores']} logical cores)",
        f"- **PyTorch**: `{hw['pytorch_version']}` (CUDA available: `{hw['cuda_available']}`)",
        f"- **YOLO Model**: `{hw['yolo_model']}` (`conf={hw['conf_threshold']}`, `iou_nms={hw['iou_nms_threshold']}`)",
        f"- **Detected Classes**: `{', '.join(hw['detect_classes'])}`",
        f"- **Clip Counts**: {counts['real_total']} real clips ({counts['tuning']} tuning, {counts['test']} test); {counts['synthetic_excluded']} synthetic clips excluded",
        "",
        "## Test Set Per-Event Metrics",
        "| Event Type | Samples | TP | FP | FN | Precision | Recall | F1 | Status |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]

    for ev_type, m in test_metrics["per_event_type"].items():
        if m["status"] != "ok":
            p_str = r_str = f_str = "N/A"
        else:
            p_str = f"{m['precision']:.4f}"
            r_str = f"{m['recall']:.4f}"
            f_str = f"{m['f1']:.4f}"
        lines.append(
            f"| {ev_type} | {m['sample_count']} | {m['tp']} | {m['fp']} | {m['fn']} | "
            f"{p_str} | {r_str} | {f_str} | {m['status']} |"
        )

    lines.extend([
        "",
        "## Test Set Confusion Counts (Actual vs. Primary Predicted)",
        "| Actual \\ Predicted | " + " | ".join(VALID_EVENT_TYPES) + " |",
        "|---|" + "|".join(["---:"] * len(VALID_EVENT_TYPES)) + "|",
    ])
    for actual in VALID_EVENT_TYPES:
        row_vals = [str(test_metrics["confusion_counts"][actual].get(pred, 0)) for pred in VALID_EVENT_TYPES]
        lines.append(f"| {actual} | " + " | ".join(row_vals) + " |")

    lines.extend([
        "",
        "## Per-Clip Test Results",
        "| Clip | GT Present | GT Type | Detected | Detector Type | Pred Primary | All Fired | TTFI (s) | Resolution | Proc FPS |",
        "|---|---|---|---|---|---|---|---:|---|---:|",
    ])
    for r in report["test_clips"]:
        ttfd = f"{r['time_to_first_detection_sec']:.3f}" if r["time_to_first_detection_sec"] is not None else "-"
        fired = ", ".join(r["detected_types"]) if r["detected_types"] else "NONE"
        lines.append(
            f"| {r['clip']} | {r['ground_truth_event_present']} | {r['ground_truth_event_type']} | "
            f"{r['detected']} | {r['detector_type'] or '-'} | {r['predicted_primary_type']} | "
            f"{fired} | {ttfd} | {r['video_resolution']} | {r['processing_fps']:.2f} |"
        )

    lines.extend([
        "",
        "## Limitations",
        "- `AccidentDetector` evaluates all tracked objects without filtering to `VEHICLE_CLASSES`, so overlapping `person` and vehicle/item tracks can trigger false `ACCIDENT` detections.",
        "- Detector cooldowns use wall-clock `time.time()` instead of video `timestamp_sec`, causing cooldown intervals to vary with CPU/GPU processing speed.",
        "- `FireSmokeDetector` relies on HSV color thresholds (`cv2.inRange`) without temporal flame/smoke verification.",
        "- All event detectors are rule-based heuristics over YOLOv8n + DeepSORT outputs rather than trained spatio-temporal classifiers.",
    ])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Evaluate Phylax detectors on real labelled clips.")
    parser.add_argument("--videos-dir", default="test_videos", help="Directory containing video clips.")
    parser.add_argument("--labels", default="test_videos/labels.csv", help="Path to labels.csv.")
    parser.add_argument("--tuning-ratio", type=float, default=0.30, help="Fraction of real clips for tuning set.")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for stratified split.")
    parser.add_argument(
        "--detectors",
        default=",".join(DEFAULT_DETECTOR_IDS),
        help="Comma-separated detector IDs or 'all'.",
    )
    parser.add_argument("--output-json", default="results.json", help="Output JSON report path.")
    parser.add_argument("--output-md", default="RESULTS.md", help="Output Markdown report path.")
    args = parser.parse_args()

    real_rows, synthetic_rows = load_labels(args.labels, args.videos_dir)
    if not real_rows:
        raise RuntimeError(
            "No non-synthetic labelled clips found in labels.csv. "
            "Synthetic videos are excluded from accuracy figures."
        )

    if args.detectors.strip().lower() == "all":
        detector_ids = list(DetectorRegistry.get_all().keys())
    else:
        detector_ids = [d.strip() for d in args.detectors.split(",") if d.strip()]

    tuning_rows, test_rows = stratified_split(real_rows, tuning_ratio=args.tuning_ratio, seed=args.seed)
    yolo_detector = VehicleDetector()

    tuning_results = [evaluate_clip(row, yolo_detector, detector_ids) for row in tuning_rows]
    test_results = [evaluate_clip(row, yolo_detector, detector_ids) for row in test_rows]

    report = {
        "hardware": collect_hardware_info(),
        "detectors_evaluated": detector_ids,
        "clip_counts": {
            "real_total": len(real_rows),
            "tuning": len(tuning_rows),
            "test": len(test_rows),
            "synthetic_excluded": len(synthetic_rows),
            "synthetic_clips": [s["clip"] for s in synthetic_rows],
        },
        "resolutions_seen": sorted({r["video_resolution"] for r in (tuning_results + test_results)}),
        "tuning_clips": tuning_results,
        "tuning_metrics": compute_metrics(tuning_results),
        "test_clips": test_results,
        "test_metrics": compute_metrics(test_results),
    }

    with open(args.output_json, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    cmd_str = f".\\venv\\Scripts\\python.exe evaluate.py --labels {args.labels} --detectors {args.detectors}"
    md_content = render_results_markdown(report, cmd_str)
    with open(args.output_md, "w", encoding="utf-8") as f:
        f.write(md_content)

    print(f"Evaluation complete. Saved {args.output_json} and {args.output_md}.")


if __name__ == "__main__":
    main()
