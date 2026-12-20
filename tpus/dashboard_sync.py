"""Zero-LLM-Token Live Tactical HUD Telemetry Collector & Firebase Hosting Deployer.

Deploys `dashboard/index.html` + live `live_status.json` directly to:
  https://ganesh-ops-hud.web.app

Supports:
  - `.venv/bin/python -m tpus.dashboard_sync --once` (instant push after any eval or milestone)
  - `.venv/bin/python -m tpus.dashboard_sync --daemon --interval 45` (continuous 45s zero-token live sync)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import time
from typing import Any
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
DASH_DIR = ROOT / "dashboard"
DEFAULT_PROJECT = "gen-lang-client-0576435425"
DEFAULT_BUCKET = "ganesh-stem-0576435425"
DEFAULT_SITE = "ganesh-ops-hud"
IST = timezone(timedelta(hours=5, minutes=30))


def _tok() -> str:
    res = subprocess.run(["gcloud", "auth", "print-access-token"], capture_output=True, text=True, timeout=25, check=True)
    return res.stdout.strip()


def _curl_json(method: str, url: str, tok: str, project: str, body: dict | None = None, timeout: int = 30) -> dict[str, Any]:
    cmd = [
        "curl", "-4", "--http1.1", "-sS", "--fail",
        "-X", method,
        "-H", f"Authorization: Bearer {tok}",
        "-H", f"x-goog-user-project: {project}",
    ]
    if body is not None:
        cmd.extend(["-H", "Content-Type: application/json", "-d", json.dumps(body)])
    cmd.append(url)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"HTTP call failed ({url}): {res.stderr or res.stdout}")
    return json.loads(res.stdout) if res.stdout.strip() else {}


def _gcs_get_text(bucket: str, key: str, tok: str, tail_bytes: int | None = None) -> str | None:
    enc = urllib.parse.quote(key, safe="")
    url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{enc}?alt=media"
    cmd = ["curl", "-4", "--http1.1", "-sS", "--fail", "-H", f"Authorization: Bearer {tok}"]
    if tail_bytes:
        cmd.extend(["-H", f"Range: bytes=-{tail_bytes}"])
    cmd.append(url)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    return res.stdout if res.returncode == 0 else None


def _gcs_count_prefix(bucket: str, prefix: str, tok: str) -> int:
    enc = urllib.parse.quote(prefix, safe="")
    url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o?prefix={enc}&maxResults=200"
    res = subprocess.run(["curl", "-4", "--http1.1", "-sS", "-H", f"Authorization: Bearer {tok}", url], capture_output=True, text=True, timeout=15)
    if res.returncode != 0:
        return 0
    try:
        return len(json.loads(res.stdout).get("items", []))
    except Exception:
        return 0


def _collect_pod_telemetry(
    *,
    pod_tag: str,
    campaign_name: str,
    ledger_path: Path,
    total_steps_default: int,
    hard_cap_default: float,
    baseline_val_loss: float,
    bucket: str,
    tok: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, str]]]:
    loss_pts: list[dict[str, Any]] = []
    logs: list[dict[str, str]] = []
    now_ts = datetime.now(IST).strftime("%H:%M:%S")

    if not ledger_path.is_file():
        staged_n = _gcs_count_prefix(bucket, f"{campaign_name}/inputs/", tok)
        state = "STAGING SHARDS" if staged_n > 0 else "ARMED // QUEUED"
        logs.append({"ts": now_ts, "pod": pod_tag, "msg": f"GCS input staging active: {staged_n} shard/archive objects verified in gs://{bucket}/{campaign_name}/inputs/"})
        return (
            {
                "campaign": campaign_name,
                "state": state,
                "state_class": "STAGING",
                "phase": f"gcs_staging ({staged_n} objs)",
                "step": 0,
                "total_steps": total_steps_default,
                "loss": None,
                "val_loss": baseline_val_loss,
                "grad_norm": None,
                "tokens_per_sec": None,
                "zone": "staging->v6e-4",
                "sku": "v6e-4",
                "accrued_usd": 0.0,
                "hard_cap_usd": hard_cap_default,
                "hourly_rate": 0.0,
                "eta_display": f"staged {staged_n} files",
            },
            [{"step": 0, "loss": baseline_val_loss}],
            logs,
        )

    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    accrued = float(ledger.get("accrued_usd", 0.0))
    cap = float(ledger.get("hard_cap_usd", hard_cap_default))
    runs = ledger.get("runs") or []
    active_run = runs[-1] if runs else {}
    vm_name = active_run.get("vm_name", "")
    zone = active_run.get("zone", "scanning")
    sku = active_run.get("accelerator_type") or ledger.get("accelerator_type", "v6e-4")
    last_state = active_run.get("last_state") or ("COMPLETED" if ledger.get("completed") else "PROVISIONING")
    is_open = bool(runs and not active_run.get("closed"))
    hr_rate = float(active_run.get("hourly_rate_usd", 4.32)) if (is_open and active_run.get("billable_started_at")) else 0.0

    phases = ledger.get("phases") or []
    phase_steps: dict[str, int] = {}
    for p in phases:
        fl = p.get("flags") or []
        if "--steps" in fl:
            phase_steps[p["name"]] = int(fl[fl.index("--steps") + 1])
    total_steps = sum(phase_steps.values()) or total_steps_default

    phase_name = "bootstrap"
    cur_step = 0
    cur_loss = None
    cur_val = baseline_val_loss
    cur_gnorm = None
    cur_tps = None

    run_id = ledger.get("run_id")
    # 1. Always read exact latest committed snapshot metadata from GCS so step & val_loss stay accurate across log rotation / Spot restarts.
    snap_phase = None
    snap_step = 0
    if run_id:
        for ph_info in reversed(phases):
            pname = ph_info["name"]
            lat_raw = _gcs_get_text(bucket, f"{campaign_name}/runs/{run_id}/snapshots/{pname}/latest.json", tok)
            if not lat_raw:
                continue
            try:
                lat_obj = json.loads(lat_raw)
                pref = str(lat_obj.get("prefix", "")).replace(f"gs://{bucket}/", "").strip("/")
                if not pref:
                    continue
                meta_raw = _gcs_get_text(bucket, f"{pref}/metadata.json", tok)
                if meta_raw:
                    meta = json.loads(meta_raw)
                    snap_phase = pname
                    snap_step = int(meta.get("step", lat_obj.get("step", 0)))
                    if meta.get("loss") is not None:
                        cur_loss = float(meta["loss"])
                    if meta.get("val_loss") is not None:
                        cur_val = float(meta["val_loss"])
                    if meta.get("grad_norm") is not None:
                        cur_gnorm = float(meta["grad_norm"])
                    if meta.get("step_seconds", 0) > 0:
                        cur_tps = 262144.0 / float(meta["step_seconds"])
                    break
            except Exception:
                continue

    if run_id and vm_name:
        st_raw = _gcs_get_text(bucket, f"{campaign_name}/runs/{run_id}/attempts/{vm_name}/status.json", tok)
        if st_raw:
            try:
                st_obj = json.loads(st_raw)
                phase_name = st_obj.get("phase") or phase_name
                if st_obj.get("vm_state") in ("RUNNING", "BOOTSTRAPPING", "STAGING", "COMPLETED"):
                    last_state = st_obj["vm_state"]
            except Exception:
                pass

        log_tail = _gcs_get_text(bucket, f"{campaign_name}/runs/{run_id}/attempts/{vm_name}/startup.log", tok, tail_bytes=65536)
        if log_tail:
            raw_lines = [ln.strip() for ln in log_tail.splitlines() if ln.strip()]
            step_events = []
            for ln in raw_lines:
                if ln.startswith("{") and ln.endswith("}"):
                    try:
                        ev = json.loads(ln)
                    except Exception:
                        continue
                    if ev.get("event") == "step_complete":
                        step_events.append(ev)
                    elif "val_loss" in ev and "step" in ev:
                        cur_val = float(ev["val_loss"])
                    elif "tokens_per_sec" in ev and ev.get("tokens_per_sec"):
                        cur_tps = float(ev["tokens_per_sec"])
                    elif ev.get("event") in ("compile_start", "compile_complete", "snapshot_committed"):
                        logs.append({"ts": now_ts, "pod": pod_tag, "msg": ln[:160]})
            if step_events:
                stride = max(1, len(step_events) // 90)
                for ev in step_events[::stride]:
                    loss_pts.append({"step": int(ev["step"]), "loss": round(float(ev["loss"]), 4)})
                last_ev = step_events[-1]
                if not loss_pts or loss_pts[-1]["step"] != int(last_ev["step"]):
                    loss_pts.append({"step": int(last_ev["step"]), "loss": round(float(last_ev["loss"]), 4)})
                cur_step = int(last_ev["step"])
                cur_loss = float(last_ev["loss"])
                cur_gnorm = float(last_ev.get("grad_norm", 0.0))
                if not cur_tps and last_ev.get("step_seconds", 0) > 0:
                    cur_tps = 262144.0 / float(last_ev["step_seconds"])
                for ev in step_events[-4:]:
                    logs.append({
                        "ts": now_ts,
                        "pod": pod_tag,
                        "msg": f"phase={phase_name} step={ev['step']} loss={ev['loss']:.4f} grad={ev.get('grad_norm',0):.3f} dt={ev.get('step_seconds',0):.2f}s ({zone})",
                    })

    # Fall back to verified GCS snapshot phase/step during Spot restart or before first live log line
    eff_phase = phase_name if phase_name in phase_steps else (snap_phase or phase_steps and phases[0]["name"] or "pretrain")
    if cur_step == 0 and snap_step > 0:
        cur_step = snap_step
        if eff_phase == snap_phase:
            logs.append({"ts": now_ts, "pod": pod_tag, "msg": f"Resuming from verified snapshot {snap_phase} step={snap_step} val_loss={cur_val:.4f}"})

    # Add completed prior-phase offsets only when phase is known
    done_offset = 0
    if eff_phase in phase_steps:
        for p in phases:
            if p["name"] == eff_phase:
                break
            done_offset += phase_steps.get(p["name"], 0)
    global_step = total_steps if ledger.get("completed") else min(total_steps, done_offset + cur_step)
    phase_name = eff_phase

    if ledger.get("completed"):
        state_cls = "COMPLETED"
        eta_disp = "DONE"
    elif last_state in ("RUNNING", "READY"):
        state_cls = "ENGAGED"
        rem_steps = max(0, total_steps - global_step)
        if cur_tps and cur_tps > 0:
            rem_hr = (rem_steps * 262144.0 / cur_tps) / 3600.0
            eta_disp = f"~{rem_hr:.1f}h left"
        else:
            eta_disp = "XLA compile"
    else:
        state_cls = "PROVISIONING"
        eta_disp = last_state[:12]

    if not logs:
        logs.append({"ts": now_ts, "pod": pod_tag, "msg": f"state={last_state} zone={zone} sku={sku} accrued=${accrued:.2f}/${cap:.2f}"})
    if not loss_pts:
        loss_pts.append({"step": 0, "loss": baseline_val_loss})

    return (
        {
            "campaign": campaign_name,
            "state": "COMPLETED" if ledger.get("completed") else last_state,
            "state_class": state_cls,
            "phase": phase_name,
            "step": global_step,
            "total_steps": total_steps,
            "loss": cur_loss,
            "val_loss": cur_val,
            "grad_norm": cur_gnorm,
            "tokens_per_sec": cur_tps,
            "zone": zone,
            "sku": sku,
            "accrued_usd": round(accrued, 3),
            "hard_cap_usd": cap,
            "hourly_rate": hr_rate,
            "eta_display": eta_disp,
        },
        loss_pts,
        logs,
    )


def build_live_payload(project: str, bucket: str, tok: str) -> dict[str, Any]:
    alpha_pod, alpha_pts, alpha_logs = _collect_pod_telemetry(
        pod_tag="ALPHA",
        campaign_name="ganesh-stem-497m-v3",
        ledger_path=ROOT / "runs/tpu_stem_497m_v3_ledger.json",
        total_steps_default=8429,
        hard_cap_default=31.90,
        baseline_val_loss=1.8622,
        bucket=bucket,
        tok=tok,
    )
    bravo_pod, bravo_pts, bravo_logs = _collect_pod_telemetry(
        pod_tag="BRAVO",
        campaign_name="ganesh-fleet-360m-v4",
        ledger_path=ROOT / "runs/tpu_fleet_360m_v4_ledger.json",
        total_steps_default=8511,
        hard_cap_default=24.40,
        baseline_val_loss=1.7371,
        bucket=bucket,
        tok=tok,
    )

    active_spend = round(alpha_pod["accrued_usd"] + bravo_pod["accrued_usd"], 2)
    active_cap = round(alpha_pod["hard_cap_usd"] + bravo_pod["hard_cap_usd"], 2)
    active_burn = round(alpha_pod["hourly_rate"] + bravo_pod["hourly_rate"], 2)

    tot_done = alpha_pod["step"] + bravo_pod["step"]
    tot_target = max(1, alpha_pod["total_steps"] + bravo_pod["total_steps"])
    xp_pct = round(100.0 * tot_done / tot_target, 1)
    lvl = 28 + (1 if xp_pct >= 50.0 else 0) + (1 if xp_pct >= 99.9 else 0)

    # Historical v2 reference trajectory (2.0107 -> 1.8622)
    v2_ref = [
        {"step": 0, "loss": 2.0107},
        {"step": 5000, "loss": 1.9759},
        {"step": 11000, "loss": 1.9496},
        {"step": 17000, "loss": 1.9120},
        {"step": 22569, "loss": 1.8622},
    ]

    best_val_alpha = float(alpha_pod["val_loss"] or 1.8622)
    loss_progress_score = max(5.0, min(100.0, 100.0 * (2.05 - best_val_alpha) / (2.05 - 0.85)))

    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    term_logs = sorted(alpha_logs + bravo_logs, key=lambda x: x["ts"])[-18:]

    return {
        "updated_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "updated_ist": now_ist.strftime("%d %b %H:%M:%S IST"),
        "campaign_level": lvl,
        "campaign_xp_pct": xp_pct,
        "campaign_banner": f"DUAL TRILLIUM v6e-4 STRIKE: {tot_done:,} / {tot_target:,} STEPS ({xp_pct}%)",
        "active_spend_usd": active_spend,
        "active_cap_usd": active_cap,
        "active_burn_hr": active_burn,
        "cumulative_project_usd": round(368.75 + active_spend, 2),
        "pod_alpha": alpha_pod,
        "pod_bravo": bravo_pod,
        "loss_history_alpha": alpha_pts,
        "loss_history_bravo": bravo_pts,
        "loss_history_v2_ref": v2_ref,
        "radar_axes": {
            "cot": [
                {"label": "MATH-500", "m360": 14.0, "m497": 15.0, "target": 18.0, "max": 25.0},
                {"label": "GSM8K", "m360": 12.0, "m497": 13.0, "target": 18.0, "max": 30.0},
                {"label": "MMLU-19", "m360": 31.58, "m497": 24.21, "target": 34.0, "max": 42.0},
                {"label": "GATE-40", "m360": 45.0, "m497": 40.0, "target": 52.5, "max": 65.0},
                {"label": "JEE /360", "m360": 39.3, "m497": 27.8, "target": 55.0, "max": 90.0},
                {"label": "NEET /720", "m360": 99.0, "m497": 94.5, "target": 190.0, "max": 260.0},
            ],
            "tir": [
                {"label": "MATH-500", "m360": 7.0, "m497": 11.0, "target": 22.0, "max": 28.0},
                {"label": "GSM8K", "m360": 19.0, "m497": 5.0, "target": 25.0, "max": 32.0},
                {"label": "MMLU-19", "m360": 27.37, "m497": 16.84, "target": 32.0, "max": 42.0},
                {"label": "GATE-40", "m360": 32.5, "m497": 32.5, "target": 50.0, "max": 65.0},
                {"label": "JEE /360", "m360": 16.4, "m497": 42.5, "target": 78.0, "max": 100.0},
                {"label": "NEET /720", "m360": 69.8, "m497": 33.8, "target": 190.0, "max": 260.0},
            ],
        },
        "scorecard": [
            {"suite": "MATH-500 (n=100)", "c360_cot": "14.0%", "c360_tir": "7.0%", "c497_cot": "15.0% ★", "c497_tir": "11.0% ★", "v3_gate": ">=18% / >=22%"},
            {"suite": "GSM8K (n=100)", "c360_cot": "9.0% (12%)", "c360_tir": "4.0% (19%)", "c497_cot": "13.0% ★", "c497_tir": "5.0% (Bug C1)", "v3_gate": ">=18% / >=25%"},
            {"suite": "MMLU-STEM-19", "c360_cot": "31.58% ★", "c360_tir": "23.16%", "c497_cot": "24.21%", "c497_tir": "16.84%", "v3_gate": ">=34% / >=32%"},
            {"suite": "Precision Gate 40", "c360_cot": "30.0% (45%)", "c360_tir": "15.0% (32.5%)", "c497_cot": "40.0%", "c497_tir": "32.5% ★", "v3_gate": ">=52.5% / >=50%"},
            {"suite": "IIT-JEE Adv (/360)", "c360_cot": "39.3", "c360_tir": "9.8", "c497_cot": "27.8", "c497_tir": "42.5 ★ (4.3x)", "v3_gate": ">=55 / >=78 CRL"},
            {"suite": "NTA NEET (/720)", "c360_cot": "51.8 (99.0)", "c360_tir": "69.8", "c497_cot": "94.5 ★ (37.5% box)", "c497_tir": "33.8", "v3_gate": ">=190 / >=190"},
            {"suite": "Orchestrator-600 (360M)", "c360_cot": "52.20% 6-Bench", "c360_tir": "383/600 (77.6% turns)", "c497_cot": "--", "c497_tir": "--", "v3_gate": ">=395/600"},
        ],
        "bosses": [
            {"name": "BOSS 1 // SUB-1.0 DOMAIN LOSS LOCK", "current": loss_progress_score, "target": 100.0, "display": f"cur {best_val_alpha:.4f} -> target < 0.85"},
            {"name": "BOSS 2 // IIT-JEE GENERAL CRL CUTOFF", "current": 42.5, "target": 78.0, "display": "42.5 / 78.0 (/360)"},
            {"name": "BOSS 3 // NTA NEET 50th-PCT QUALIFIER", "current": 94.5, "target": 162.0, "display": "94.5 / 162.0 (/720)"},
            {"name": "BOSS 4 // CoT NON-REGRESSION SHIELD", "current": 100.0, "target": 100.0, "display": "ARMED (48/48 TESTS GREEN)"},
        ],
        "medals": [
            "100% FROM-SCRATCH (0 OPEN WEIGHTS)",
            "BUG C1 EXTERMINATED (-100 MASK)",
            "2.00B ZERO-FINEWEB COOLDOWN PACKED",
            "39 GiB LOCAL SSD PURGED",
            "HARD CoT NON-REGRESSION LOCK",
            "TRILLIUM v6e-4 DUAL STRIKE",
        ],
        "terminal_logs": term_logs,
    }


def deploy_to_firebase_hosting(site_id: str, project: str, files: dict[str, bytes], tok: str) -> str:
    """Pure-Python Firebase Hosting REST deployer (`0` Node/npm dependencies, SHA256 gzip deduplicated)."""
    gz_map: dict[str, bytes] = {}
    hash_map: dict[str, str] = {}
    by_hash: dict[str, bytes] = {}
    for rel_path, raw_bytes in files.items():
        gz = gzip.compress(raw_bytes, compresslevel=6)
        h = hashlib.sha256(gz).hexdigest()
        gz_map[rel_path] = gz
        hash_map[rel_path] = h
        by_hash[h] = gz

    base_api = f"https://firebasehosting.googleapis.com/v1beta1/sites/{site_id}"
    ver = _curl_json(
        "POST",
        f"{base_api}/versions",
        tok,
        project,
        body={
            "config": {
                "headers": [
                    {
                        "glob": "/**",
                        "headers": {"Cache-Control": "public, max-age=30"},
                    },
                    {
                        "glob": "/live_status.json",
                        "headers": {
                            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                            "Access-Control-Allow-Origin": "*",
                        },
                    },
                ]
            }
        },
    )
    ver_name = ver["name"]  # sites/{site}/versions/{id}

    pop = _curl_json("POST", f"https://firebasehosting.googleapis.com/v1beta1/{ver_name}:populateFiles", tok, project, body={"files": hash_map})
    upload_url = pop.get("uploadUrl")
    required = pop.get("uploadRequiredHashes") or []

    for h in required:
        tmp_gz = DASH_DIR / f".tmp_{h[:12]}.gz"
        tmp_gz.write_bytes(by_hash[h])
        try:
            cmd = [
                "curl", "-4", "--http1.1", "-sS", "--fail",
                "-X", "POST",
                "-H", f"Authorization: Bearer {tok}",
                "-H", f"x-goog-user-project: {project}",
                "-H", "Content-Type: application/octet-stream",
                "--data-binary", f"@{tmp_gz}",
                f"{upload_url}/{h}",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if res.returncode != 0:
                raise RuntimeError(f"Upload failed for hash {h}: {res.stderr}")
        finally:
            tmp_gz.unlink(missing_ok=True)

    _curl_json(
        "PATCH",
        f"https://firebasehosting.googleapis.com/v1beta1/{ver_name}?update_mask=status",
        tok,
        project,
        body={"status": "FINALIZED"},
    )
    _curl_json(
        "POST",
        f"{base_api}/releases?versionName={urllib.parse.quote(ver_name, safe='/')}",
        tok,
        project,
        body={"message": "Auto tactical telemetry sync"},
    )
    return f"https://{site_id}.web.app"


def sync_once(project: str, bucket: str, site: str) -> str:
    tok = _tok()
    payload = build_live_payload(project, bucket, tok)
    status_bytes = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    (DASH_DIR / "live_status.json").write_bytes(status_bytes)
    html_bytes = (DASH_DIR / "index.html").read_bytes()
    url = deploy_to_firebase_hosting(site, project, {"/index.html": html_bytes, "/live_status.json": status_bytes}, tok)
    print(json.dumps({
        "url": url,
        "updated_ist": payload["updated_ist"],
        "alpha": f"{payload['pod_alpha']['state']} ({payload['pod_alpha']['step']}/{payload['pod_alpha']['total_steps']})",
        "bravo": f"{payload['pod_bravo']['state']} ({payload['pod_bravo']['step']}/{payload['pod_bravo']['total_steps']})",
        "active_spend_usd": payload["active_spend_usd"],
    }), flush=True)
    return url


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", default=DEFAULT_PROJECT)
    ap.add_argument("--bucket", default=DEFAULT_BUCKET)
    ap.add_argument("--site", default=DEFAULT_SITE)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--interval", type=int, default=45)
    args = ap.parse_args()

    if args.daemon:
        while True:
            try:
                sync_once(args.project, args.bucket, args.site)
            except Exception as exc:
                print(json.dumps({"dashboard_sync_error": str(exc)[-300:]}), flush=True)
            # Auto-stop daemon cleanly once both ledgers exist and both have completed
            l1 = ROOT / "runs/tpu_stem_497m_v3_ledger.json"
            l2 = ROOT / "runs/tpu_fleet_360m_v4_ledger.json"
            if l1.is_file() and l2.is_file():
                try:
                    if json.loads(l1.read_text()).get("completed") and json.loads(l2.read_text()).get("completed"):
                        sync_once(args.project, args.bucket, args.site)
                        print("Both TPU campaigns completed; final tactical HUD state published.", flush=True)
                        return 0
                except Exception:
                    pass
            time.sleep(max(20, args.interval))
    else:
        sync_once(args.project, args.bucket, args.site)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
