"""Always-Free GCE e2-micro runner for TPU watchdog + hourly/issue GCP Monitoring email alerts.

Runs `tpus.launch_parallel_instruct_stem watchdog` (adopting any open TPU run cleanly) while
emitting structured Cloud Logging events to `ganesh-watchdog` that trigger GCP Cloud Monitoring
email alerts to the user every hour and immediately on preemption, error, or completion.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


ROOT = Path(__file__).resolve().parents[1]


def _write_cloud_log(project: str, payload: dict, *, severity: str = "INFO") -> None:
    try:
        subprocess.run(
            [
                "gcloud",
                "logging",
                "write",
                "ganesh-watchdog",
                json.dumps(payload),
                f"--project={project}",
                "--payload-type=json",
                f"--severity={severity}",
                "--quiet",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        pass


def _read_gcs_text(uri: str, timeout: int = 25) -> str:
    try:
        cp = subprocess.run(
            ["gcloud", "storage", "cat", uri],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return cp.stdout if cp.returncode == 0 else ""
    except Exception:
        return ""


def _sync_ledger_to_gcs(ledger_path: Path, gcs_dest: str) -> None:
    if not ledger_path.is_file():
        return
    try:
        subprocess.run(
            ["gcloud", "storage", "cp", str(ledger_path), gcs_dest, "--quiet"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        pass


def _collect_snapshot(ledger_path: Path, campaign_gcs: str) -> dict:
    snap = {
        "phase": "unknown",
        "step": "0",
        "loss": "n/a",
        "tok_s": "n/a",
        "spend_usd": "$0.00",
        "eta": "calculating",
        "vm_name": "none",
        "zone": "none",
        "accel": "none",
        "vm_state": "unknown",
        "stale_min": 0.0,
        "runs_count": 0,
    }
    if not ledger_path.is_file():
        return snap
    try:
        d = json.loads(ledger_path.read_text(encoding="utf-8"))
    except Exception:
        return snap

    runs = d.get("runs") or []
    snap["runs_count"] = len(runs)
    accrued = float(d.get("accrued_usd", 0.0))
    cap = float(d.get("hard_cap_usd", 150.0))
    open_runs = [r for r in runs if not r.get("closed")]
    active = open_runs[-1] if open_runs else (runs[-1] if runs else None)
    if active:
        snap["vm_name"] = str(active.get("vm_name", "none"))
        snap["zone"] = str(active.get("zone", "none"))
        snap["accel"] = str(active.get("accelerator_type", d.get("accelerator_type", "none")))
    # `tpus/watchdog.py` updates `accrued_usd` live on every poll tick via `account()`.
    snap["spend_usd"] = f"${accrued:.2f} / ${cap:.2f}"

    run_id = d.get("run_id")
    if run_id and active and active.get("vm_name"):
        att_base = f"{campaign_gcs.rstrip('/')}/runs/{run_id}/attempts/{active['vm_name']}"
        st_raw = _read_gcs_text(f"{att_base}/status.json")
        if st_raw.strip():
            try:
                st = json.loads(st_raw)
                snap["phase"] = str(st.get("phase", "unknown"))
                snap["vm_state"] = str(st.get("vm_state", "unknown"))
                upd = float(st.get("updated_at", 0.0))
                if upd > 0:
                    snap["stale_min"] = round(max(0.0, (time.time() - upd) / 60.0), 1)
            except Exception:
                pass
        log_raw = _read_gcs_text(f"{att_base}/startup.log")
        if log_raw:
            for ln in reversed(log_raw.splitlines()[-80:]):
                ln = ln.strip()
                if not ln.startswith("{"):
                    continue
                try:
                    ev = json.loads(ln)
                except Exception:
                    continue
                if "step" in ev and "loss" in ev:
                    step_i = int(ev["step"])
                    loss_f = float(ev["loss"])
                    step_s = float(ev.get("step_seconds", 4.3))
                    tps = float(ev.get("tokens_per_sec", 0.0))
                    phase_totals = {"warmup": 2288, "pretrain": 33569, "sft": 731}
                    ph = snap["phase"]
                    ph_tot = phase_totals.get(ph, 0)
                    snap["step"] = f"{step_i}/{ph_tot}" if ph_tot else str(step_i)
                    snap["loss"] = f"{loss_f:.4f}"
                    snap["tok_s"] = f"{tps/1000:.1f}k" if tps > 0 else "n/a"
                    # Remaining steps across current + future phases
                    rem_steps = max(0, ph_tot - step_i)
                    if ph == "warmup":
                        rem_steps += 33569 + 731
                    elif ph == "pretrain":
                        rem_steps += 731
                    rem_hrs = (rem_steps * max(step_s, 1.5)) / 3600.0
                    snap["eta"] = f"~{rem_hrs:.1f} hrs ({rem_steps} steps left)"
                    break
    return snap


def _self_delete_vm(project: str) -> None:
    try:
        cp_name = subprocess.run(
            ["curl", "-s", "-H", "Metadata-Flavor: Google", "http://metadata.google.internal/computeMetadata/v1/instance/name"],
            capture_output=True, text=True, timeout=10,
        )
        cp_zone = subprocess.run(
            ["curl", "-s", "-H", "Metadata-Flavor: Google", "http://metadata.google.internal/computeMetadata/v1/instance/zone"],
            capture_output=True, text=True, timeout=10,
        )
        vm_name = cp_name.stdout.strip()
        zone = cp_zone.stdout.strip().split("/")[-1]
        if vm_name and zone:
            subprocess.run(
                ["gcloud", "compute", "instances", "delete", vm_name, f"--zone={zone}", f"--project={project}", "--quiet"],
                check=False, timeout=60,
            )
    except Exception:
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default="gen-lang-client-0576435425")
    ap.add_argument("--bucket", default="gs://ganesh-stem-0576435425")
    ap.add_argument("--target", default="stem_497m_10b_v6e8")
    ap.add_argument("--campaign", default="ganesh-stem-497m-10b-v1")
    ap.add_argument("--ledger", default="runs/tpu_stem_497m_10b_v1_ledger.json")
    ap.add_argument("--hard-cap-usd", type=float, default=150.0)
    ap.add_argument("--hourly-sec", type=int, default=3600)
    ap.add_argument("--self-delete", action="store_true")
    args = ap.parse_args()

    ledger_path = ROOT / args.ledger
    campaign_gcs = f"{args.bucket.rstrip('/')}/{args.campaign}"
    ledger_gcs = f"{campaign_gcs}/watchdog_ledger_latest.json"

    stop_ev = threading.Event()

    def _reporter() -> None:
        # Send immediate startup confirmation update 20s after boot, then every `hourly_sec`
        time.sleep(20)
        last_hourly = 0.0
        last_runs_count = -1
        last_stall_alert = 0.0
        while not stop_ev.is_set():
            snap = _collect_snapshot(ledger_path, campaign_gcs)
            _sync_ledger_to_gcs(ledger_path, ledger_gcs)
            now = time.time()

            # Immediate alert if watchdog launched a new retry/preemption attempt
            if last_runs_count != -1 and snap["runs_count"] > last_runs_count:
                summary = (
                    f"TPU failover/preemption detected -> switched to {snap['accel']} in {snap['zone']} "
                    f"(vm={snap['vm_name']}, phase={snap['phase']}, spend={snap['spend_usd']})."
                )
                _write_cloud_log(
                    args.project,
                    {"event": "PREEMPTED", "phase": snap["phase"], "spend_usd": snap["spend_usd"], "summary": summary},
                    severity="WARNING",
                )
            last_runs_count = snap["runs_count"]

            # Immediate alert if worker heartbeat is stale > 20 min while running
            if snap["vm_state"] == "RUNNING" and snap["stale_min"] >= 20.0 and (now - last_stall_alert) > 1800:
                summary = (
                    f"TPU worker heartbeat stale for {snap['stale_min']} min on {snap['accel']} ({snap['zone']}, "
                    f"phase={snap['phase']}, step={snap['step']}, spend={snap['spend_usd']}). Watchdog monitoring for auto-recovery."
                )
                _write_cloud_log(
                    args.project,
                    {"event": "ISSUE", "phase": snap["phase"], "spend_usd": snap["spend_usd"], "summary": summary},
                    severity="ERROR",
                )
                last_stall_alert = now

            # Regular hourly email update
            if now - last_hourly >= args.hourly_sec:
                summary = (
                    f"{snap['accel']} ({snap['zone']}, {snap['vm_state']}) | Phase={snap['phase']} | "
                    f"Step={snap['step']} | Loss={snap['loss']} | Speed={snap['tok_s']} tok/s | "
                    f"Spend={snap['spend_usd']} | ETA={snap['eta']}"
                )
                _write_cloud_log(
                    args.project,
                    {
                        "event": "HOURLY_UPDATE",
                        "phase": snap["phase"],
                        "step": snap["step"],
                        "loss": snap["loss"],
                        "spend_usd": snap["spend_usd"],
                        "eta": snap["eta"],
                        "summary": summary,
                    },
                    severity="INFO",
                )
                last_hourly = now

            stop_ev.wait(300)

    rep_t = threading.Thread(target=_reporter, daemon=True)
    rep_t.start()

    cmd = [
        sys.executable,
        "-m",
        "tpus.launch_parallel_instruct_stem",
        "watchdog",
        "--target",
        args.target,
        "--project",
        args.project,
        "--bucket",
        args.bucket,
        "--hard-cap-usd",
        str(args.hard_cap_usd),
        "--interval",
        "60",
        "--approve-paid-gcp",
    ]
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    stop_ev.set()
    rep_t.join(timeout=10)

    snap = _collect_snapshot(ledger_path, campaign_gcs)
    _sync_ledger_to_gcs(ledger_path, ledger_gcs)

    if proc.returncode == 0:
        summary = (
            f"Ganesh-STEM 497.1M 9.59B TPU training COMPLETED cleanly! "
            f"Final spend={snap['spend_usd']}. Model saved in {campaign_gcs}/finished/sft/."
        )
        _write_cloud_log(
            args.project,
            {"event": "COMPLETED", "phase": "sft_done", "spend_usd": snap["spend_usd"], "summary": summary},
            severity="NOTICE",
        )
    else:
        tail_err = (proc.stderr or proc.stdout or "").strip().splitlines()[-8:]
        err_msg = " | ".join(tail_err)[-380:]
        summary = (
            f"TPU watchdog exited with code {proc.returncode} (TPU cleaned up). "
            f"Spend={snap['spend_usd']}. Tail: {err_msg}"
        )
        _write_cloud_log(
            args.project,
            {"event": "ISSUE", "phase": snap["phase"], "spend_usd": snap["spend_usd"], "summary": summary},
            severity="ERROR",
        )

    if args.self_delete:
        time.sleep(60)
        _self_delete_vm(args.project)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
