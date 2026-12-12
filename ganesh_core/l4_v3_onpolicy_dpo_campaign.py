"""1x NVIDIA L4 Spot (`g2-standard-4`, ~$0.28/hr) Stage-3 On-Policy RSO-DPO Campaign.

Runs on top of the verified Stage-2 checkpoint `ganesh-base-360m-sft-v3-2b`:
1) Stage-3a: On-policy Python-verified rollouts (`onpolicy_worker.py`, 300 prompts x 5 rollouts)
2) Stage-3b: Calibrated Anchored DPO (`dpo.py`, 200 steps, micro_batch_size=1, grad_accum=16, L4 24GB safe)
3) Saves `ganesh-base-360m-instruct-v3-2b`, verifies GCS SHA-256 dump, powers off VM, and downloads via IPv4.

Budget cap: $0.31 USD hard cap (3,985s max at $0.28/hr). Zero-LLM-token watchdog.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

from ganesh_core import l4_v2_3_campaign as base_l4

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "gs://forge-ownbase-a100-20261110"
CAMPAIGN_NAME = "ganesh-base-l4-v3-2b-onpolicy-dpo"
CAMPAIGN_GCS = f"{BUCKET}/{CAMPAIGN_NAME}"
LEDGER_PATH = ROOT / "runs/l4_v3_onpolicy_dpo_ledger.json"

SRC_SFT_CKPT_GCS = (
    f"{BUCKET}/ganesh-base-a100-1x-v3-2b-sft-dpo/vm-dumps/"
    "ganesh-l4-a100sft-20261212-050235-36c59b/snapshots/slot-b/checkpoints/ganesh-base-360m-sft-v3-2b"
)
SRC_INPUTS_GCS = f"{BUCKET}/ganesh-base-a100-1x-v3-2b-sft-dpo/inputs"

SERVICE_ACCOUNT = "forge-ownbase-bench@executespecv1.iam.gserviceaccount.com"
MACHINE_TYPE = "g2-standard-4"
GPU_COUNT = 1
HOURLY_USD = 0.28
BUDGET_CAP_USD = 0.31
ZONES = (
    "us-central1-a",
    "us-central1-b",
    "us-central1-c",
    "us-east1-b",
    "us-east1-c",
    "us-east1-d",
    "us-west1-a",
    "us-west1-b",
    "us-west4-a",
    "europe-west4-a",
    "europe-west4-b",
    "europe-west4-c",
)
FINAL_MODELS = ("ganesh-base-360m-instruct-v3-2b",)
BASE_FILES = ("model.safetensors", "config.json", "metadata.json")
DUMP_RESERVE_SECONDS = 240
ONPOLICY_MAX_PROMPTS = 300
ONPOLICY_NUM_ROLLOUTS = 5
DPO_MAX_STEPS = 200


def runtime():
    e = base_l4.runtime()
    e.BUCKET = BUCKET
    e.CAMPAIGN = CAMPAIGN_NAME
    e.CAMPAIGN_GCS = CAMPAIGN_GCS
    e.LEDGER = LEDGER_PATH
    e.HOURLY_USD = HOURLY_USD
    e.BUDGET_CAP_USD = BUDGET_CAP_USD
    e.MACHINE_TYPE = MACHINE_TYPE
    e.BOOT_DISK_GB = 100
    e.DUMP_RESERVE_SECONDS = DUMP_RESERVE_SECONDS
    e.FINAL_MODELS = FINAL_MODELS
    e.BASE_FILES = BASE_FILES
    e.ZONES = ZONES

    def create_argv_l4(run_id: str, zone: str, max_seconds: int, startup_file: str) -> list[str]:
        return [
            "gcloud", "compute", "instances", "create", run_id,
            f"--project={e.PROJECT}",
            f"--zone={zone}",
            f"--machine-type={MACHINE_TYPE}",
            "--no-address",
            f"--service-account={SERVICE_ACCOUNT}",
            "--provisioning-model=SPOT",
            "--maintenance-policy=TERMINATE",
            "--instance-termination-action=DELETE",
            f"--max-run-duration={int(max_seconds)}s",
            "--no-restart-on-failure",
            f"--boot-disk-size={e.BOOT_DISK_GB}GB",
            "--boot-disk-type=pd-ssd",
            "--boot-disk-auto-delete",
            f"--image={e.IMAGE}",
            f"--image-project={e.IMAGE_PROJECT}",
            "--scopes=https://www.googleapis.com/auth/devstorage.read_write,https://www.googleapis.com/auth/compute.readonly",
            f"--metadata-from-file=startup-script={startup_file}",
        ]

    e.create_argv = create_argv_l4

    def startup_script_l4(run_id: str, zone: str, max_seconds: int, code_sha: str) -> str:
        return f"""#!/usr/bin/env bash
set -euo pipefail
WORK=/var/tmp/ganesh-v3-l4-dpo
mkdir -p "$WORK"
cd "$WORK"
gcloud storage cp "{e.CAMPAIGN_GCS}/inputs/code.tar.gz" "$WORK/code.tar.gz"
echo "{code_sha}  $WORK/code.tar.gz" | sha256sum -c -
rm -rf "$WORK/code" && mkdir -p "$WORK/code"
tar -xzf "$WORK/code.tar.gz" -C "$WORK/code"
export PYTHONPATH="$WORK/code"
export PYTHONUNBUFFERED=1
exec python3 -m ganesh_core.l4_v3_onpolicy_dpo_campaign vm-worker \\
  --run-id "{run_id}" --zone "{zone}" --max-seconds "{int(max_seconds)}" --approve-paid-gcp
"""

    e.startup_script = startup_script_l4

    def launch_l4(args):
        with e.ledger_lock(args.ledger):
            ledger = e.validate_ledger(e.read_json(args.ledger))
            e.claim_controller(ledger)
            e.require_no_instances()
            rem_usd = e.BUDGET_CAP_USD - ledger["accrued_usd"]
            max_sec = int(rem_usd / e.HOURLY_USD * 3600.0)
            if max_sec <= e.DUMP_RESERVE_SECONDS + 180:
                raise e.SafetyError("Insufficient campaign budget for L4 DPO and verified dump")
            manifest = e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json")
            code_sha = manifest["files"]["code.tar.gz"]["sha256"]
            for zone in e.ZONES:
                run_id = f"ganesh-l4-dpo-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{os.urandom(3).hex()}"
                run = dict(run_id=run_id, zone=zone, started_at=time.time(), max_seconds=max_sec, accounted_seconds=0, closed=False, state="creating")
                if getattr(args, "dry_run", False):
                    print(json.dumps(run, indent=2))
                    return
                ledger["runs"].append(run)
                e.write_json(args.ledger, ledger)
                with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as tf:
                    tf.write(e.startup_script(run_id, zone, max_sec, code_sha))
                    sf = tf.name
                try:
                    res = subprocess.run(e.create_argv(run_id, zone, max_sec, sf), text=True, capture_output=True, timeout=180)
                finally:
                    Path(sf).unlink(missing_ok=True)
                if res.returncode == 0:
                    run["state"] = "created"
                    e.write_json(args.ledger, ledger)
                    print(json.dumps(run, indent=2), flush=True)
                    return
                err = res.stderr or res.stdout
                if any(tok in err for tok in ("ZONE_RESOURCE_POOL_EXHAUSTED", "does not have enough resources", "stockout", "QUOTA_EXCEEDED")):
                    run.update(closed=True, state="capacity-unavailable")
                    e.write_json(args.ledger, ledger)
                    continue
                run.update(closed=True, state="create-rejected")
                e.write_json(args.ledger, ledger)
                raise e.SafetyError("Create failed: " + err)
            raise e.SafetyError("No 1x L4 Spot capacity across all configured zones")

    e.launch = launch_l4
    e.download_inputs = lambda work: download_inputs(e, work)

    class L4DpoWorker(e.Worker):
        def __init__(self, args):
            super().__init__(args)
            self.work = Path("/var/tmp/ganesh-v3-l4-dpo")

        def status(self):
            elapsed = time.monotonic() - self.started
            artifacts = self.work / "artifacts"
            payload = dict(
                run_id=self.run_id,
                vm_name=self.run_id,
                zone=self.zone,
                timestamp=e.utc(),
                stage=self.stage,
                machine_type=MACHINE_TYPE,
                gpu_count=GPU_COUNT,
                elapsed_seconds=elapsed,
                elapsed_hours=elapsed / 3600.0,
                campaign_complete=self.complete,
                gcs_dump_verified=self.dump_verified,
                reason=self.reason,
                vm_status="COMPLETED" if self.complete else ("STOPPING" if self.stop.is_set() else "RUNNING"),
                onpolicy_complete=(artifacts / "onpolicy_complete.json").exists(),
                dpo_complete=(artifacts / "dpo_complete.json").exists(),
            )
            telemetry = artifacts / "telemetry" / f"{self.stage}.json"
            if telemetry.is_file():
                payload["trainer"] = e.read_json(telemetry)
            with self.status_lock:
                e.write_json(artifacts / "telemetry/status.json", payload)
                e.upload_json(e.CAMPAIGN_GCS + "/telemetry/status.json", payload)

        def run_subproc(self, argv: list[str], log_path: Path) -> None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a") as log:
                self.process = subprocess.Popen(
                    argv, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                    env={**os.environ, "PYTHONUNBUFFERED": "1"},
                )
                try:
                    while self.process.poll() is None:
                        if time.monotonic() - self.started >= self.max_seconds - e.DUMP_RESERVE_SECONDS:
                            self.request_stop()
                        if self.stop.wait(1):
                            raise e.SafetyError(f"Stage {self.stage} interrupted")
                    if self.process.returncode:
                        raise e.SafetyError(f"Stage {self.stage} exit {self.process.returncode}")
                finally:
                    self.stop_child()

        def run_stages(self):
            artifacts = self.work / "artifacts"
            sft_ckpt = self.work / "data/sft_model"
            active_dpo = artifacts / "onpolicy_dpo"
            summary_out = artifacts / "manifests/onpolicy_rollout_summary.json"
            dpo_done = artifacts / "dpo_complete.json"
            onpol_done = artifacts / "onpolicy_complete.json"

            # Stage 3a: On-policy Python-verified rollouts
            if not onpol_done.exists():
                self.stage = "onpolicy"
                self.status()
                self.run_subproc(
                    [
                        sys.executable, "-m", "ganesh_core.onpolicy_worker",
                        "--sft-checkpoint", str(sft_ckpt),
                        "--specs-path", str(self.work / "data/onpolicy_v3_specs.jsonl"),
                        "--seed-dpo-dir", str(self.work / "data/dpo_v3_seed"),
                        "--active-dpo-dir", str(active_dpo),
                        "--summary-out", str(summary_out),
                        "--gpu-count", "1",
                        "--num-rollouts", str(ONPOLICY_NUM_ROLLOUTS),
                        "--max-new-tokens", "160",
                        "--max-prompts", str(ONPOLICY_MAX_PROMPTS),
                    ],
                    artifacts / "logs/onpolicy.log",
                )
                e.write_json(onpol_done, dict(complete=True, summary=str(summary_out), timestamp=e.utc()))
                e.sync_full_dump_to_gcs(self.work, self.run_id, "onpolicy-complete", final=False)

            # Stage 3b: Calibrated Anchored DPO (200 steps, L4 24GB safe)
            if not dpo_done.exists():
                self.stage = "dpo"
                self.status()
                dpo_out = artifacts / "checkpoints/dpo"
                final_dir = artifacts / "checkpoints" / FINAL_MODELS[0]
                dpo_out.mkdir(parents=True, exist_ok=True)
                def _pick_step_dir(root_d: Path):
                    cands = [p for p in root_d.glob("step-*") if p.is_dir() and (p / "model.safetensors").is_file()]
                    if not cands:
                        return None
                    def _key(p: Path):
                        m = re.match(r"step-(\d+)", p.name)
                        step_n = int(m.group(1)) if m else 0
                        return (step_n, 1 if p.name.endswith("-final") else 0)
                    return max(cands, key=_key)

                rem_min = max(2.0, (self.max_seconds - (time.monotonic() - self.started) - e.DUMP_RESERVE_SECONDS) / 60.0)
                resume = _pick_step_dir(dpo_out)
                dpo_argv = [
                    sys.executable, "-m", "ganesh_core.dpo",
                    "--data-dir", str(active_dpo),
                    "--output-dir", str(dpo_out),
                    "--device", "cuda",
                    "--dtype", "bf16",
                    "--max-steps", str(DPO_MAX_STEPS),
                    "--batch-size", "1",
                    "--grad-accum-steps", "16",
                    "--seq-len", "1024",
                    "--learning-rate", "8e-6",
                    "--beta", "0.10",
                    "--anchor-weight", "0.15",
                    "--eval-every", "50",
                    "--save-every", "50",
                    "--gradient-checkpointing",
                    "--max-wall-minutes", f"{rem_min:.2f}",
                    "--stage-name", "dpo",
                    "--telemetry-file", str(artifacts / "telemetry/dpo.json"),
                ]
                if resume is not None:
                    dpo_argv += ["--resume-from", str(resume)]
                else:
                    dpo_argv += ["--init-from", str(sft_ckpt)]
                self.run_subproc(dpo_argv, artifacts / "logs/dpo.log")
                best_or_last = _pick_step_dir(dpo_out)
                if best_or_last is None or not (best_or_last / "model.safetensors").is_file():
                    raise e.SafetyError("DPO did not produce a valid checkpoint")
                if final_dir.exists():
                    e.shutil.rmtree(final_dir)
                final_dir.mkdir(parents=True, exist_ok=True)
                for fn in BASE_FILES:
                    src_f = best_or_last / fn
                    if src_f.is_file():
                        e.shutil.copy2(src_f, final_dir / fn)
                if not (final_dir / "model.safetensors").is_file():
                    raise e.SafetyError("DPO did not produce final checkpoint")
                e.write_json(dpo_done, dict(complete=True, checkpoint=str(final_dir), source=str(best_or_last), timestamp=e.utc()))

        def run(self):
            error = None
            restored = False
            threads = []
            handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
            for s in handlers:
                signal.signal(s, lambda *_: self.request_stop())
            try:
                e.COMMAND_STOP = self.cancel_commands
                self.stage = "bootstrap"
                wheels = self.work / "code/vendor_wheels"
                offline_flags = ["--no-index", f"--find-links={wheels}"] if wheels.is_dir() else []
                missing = [pkg for mod, pkg in (("tiktoken", "tiktoken"), ("safetensors", "safetensors"), ("jsonschema", "jsonschema"))
                           if subprocess.run([sys.executable, "-c", f"import {mod}"], capture_output=True).returncode != 0]
                if missing:
                    res = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", *offline_flags, *missing], capture_output=True)
                    if res.returncode != 0:
                        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--break-system-packages", *offline_flags, *missing], check=True)
                gpus = subprocess.check_output(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"], text=True).strip().splitlines()
                if len(gpus) != 1 or not re.search(r"\bL4\b", gpus[0]):
                    raise e.SafetyError(f"Expected 1x L4; found {gpus}")
                self.stage = "staging"
                e.restore_state(self.work)
                restored = True
                for target in (self.monitor, self.periodic_dump):
                    t = threading.Thread(target=target, daemon=True)
                    t.start()
                    threads.append(t)
                e.download_inputs(self.work)
                self.run_stages()
                self.stage, self.reason = "dump_and_shutdown", "complete"
            except BaseException as exc:
                error = exc
                if not self.stop.is_set():
                    self.reason = "error: " + str(exc)
            finally:
                self.finalizing = True
                self.done.set()
                self.cancel_commands.set()
                self.stop_child()
                for t in threads:
                    t.join()
                e.COMMAND_STOP = None
                if (self.work / "artifacts/logs").is_dir():
                    e.gc("storage", "cp", "-r", str(self.work / "artifacts/logs"), f"{e.CAMPAIGN_GCS}/vm-dumps/{self.run_id}/", timeout=120, check=False)
                if restored:
                    self.dump_verified = e.sync_full_dump_to_gcs(self.work, self.run_id, self.reason, final=(error is None))
                self.complete = error is None and self.dump_verified
                try:
                    self.status()
                except Exception:
                    pass
                for signum, handler in handlers.items():
                    signal.signal(signum, handler)
                if self.complete:
                    subprocess.run(["sudo", "poweroff"], timeout=30, check=False)
            if error is not None:
                raise error

    e.Worker = L4DpoWorker

    def download_models_ipv4(status, ledger):
        run_id = status["run_id"]
        uri = f"{e.CAMPAIGN_GCS}/vm-dumps/{run_id}"
        receipt = e.remote_json(uri + "/DUMP_VERIFIED.json")
        e.validate_receipt(receipt)
        snapshot = receipt["snapshot_uri"]
        e.verify_sizes(snapshot, receipt["files"])
        tok = subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True, timeout=60).strip()
        bucket = e.BUCKET.replace("gs://", "").strip("/")
        snap_prefix = snapshot.replace(e.BUCKET + "/", "").strip("/")

        for name in e.FINAL_MODELS:
            prefix = "checkpoints/" + name + "/"
            files = [f for f in receipt["files"] if f["path"].startswith(prefix)]
            target = ROOT / "checkpoints" / name
            if target.exists():
                continue
            e.disk_guard(target, sum(f["bytes"] for f in files))
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".dl-", dir=target.parent) as tmp_d:
                tmp = Path(tmp_d)
                for f in files:
                    rel_sub = f["path"][len(prefix):]
                    dest_p = tmp / rel_sub
                    dest_p.parent.mkdir(parents=True, exist_ok=True)
                    obj = urllib.parse.quote(f"{snap_prefix}/{f['path']}", safe="")
                    url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{obj}?alt=media"
                    subprocess.run(["curl", "-4", "-sS", "--fail", "-H", f"Authorization: Bearer {tok}", "-o", str(dest_p), url], check=True, timeout=1800)
                    if dest_p.stat().st_size != f["bytes"] or ("sha256" in f and e.sha256(dest_p) != f["sha256"]):
                        raise e.SafetyError("Download checksum mismatch: " + f["path"])
                e.write_json(tmp / "GCS_DOWNLOAD.json", receipt)
                tmp.rename(target)
        print(json.dumps(dict(campaign_complete=True, checkpoints=[str(ROOT / "checkpoints" / n) for n in e.FINAL_MODELS], accrued_usd=round(ledger["accrued_usd"], 4)), indent=2))

    e.download_models = download_models_ipv4
    return e


def stage_inputs(e, args) -> None:
    sft_dir = Path(args.sft_checkpoint)
    with e.ledger_lock(args.ledger):
        ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
        e.require_no_instances()
        e.claim_controller(ledger)
        e.write_json(args.ledger, ledger)

        tok = subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True, timeout=60).strip()
        bucket = e.BUCKET.replace("gs://", "").strip("/")
        campaign_prefix = e.CAMPAIGN_GCS.replace(e.BUCKET + "/", "").strip("/")

        def upload_ipv4(local_path: Path, gcs_rel: str) -> None:
            enc = urllib.parse.quote(f"{campaign_prefix}/inputs/{gcs_rel}", safe="")
            url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?uploadType=media&name={enc}"
            res = subprocess.run(
                ["curl", "-4", "-sS", "--fail", "-X", "POST", "-H", f"Authorization: Bearer {tok}",
                 "-H", "Content-Type: application/octet-stream", "--data-binary", f"@{local_path}", url],
                text=True, capture_output=True, check=True, timeout=600,
            )
            if int(json.loads(res.stdout).get("size", -1)) != local_path.stat().st_size:
                raise e.SafetyError("Upload size mismatch: " + gcs_rel)

        src_manifest = e.remote_json(SRC_INPUTS_GCS + "/inputs_manifest.json")
        manifest = dict(project=e.PROJECT, campaign=e.CAMPAIGN_GCS, files={})
        with tempfile.TemporaryDirectory(prefix="l4dpo-code-") as tmp:
            code = Path(tmp) / "code.tar.gz"
            e.make_tar(code, [(ROOT / "ganesh_core", "ganesh_core"), (ROOT / "tests", "tests"), (ROOT / "vendor_wheels", "vendor_wheels")])
            manifest["files"]["code.tar.gz"] = dict(bytes=code.stat().st_size, sha256=e.sha256(code))
            upload_ipv4(code, "code.tar.gz")

        for reuse_name in ("dpo_v3_seed.tar.gz", "onpolicy_v3_specs.jsonl"):
            manifest["files"][reuse_name] = src_manifest["files"][reuse_name]
            e.gc("storage", "cp", f"{SRC_INPUTS_GCS}/{reuse_name}", f"{e.CAMPAIGN_GCS}/inputs/{reuse_name}", timeout=300)

        for bname in e.BASE_FILES:
            local_f = sft_dir / bname
            manifest["files"]["sft_model/" + bname] = dict(bytes=local_f.stat().st_size, sha256=e.sha256(local_f))
            e.gc("storage", "cp", f"{SRC_SFT_CKPT_GCS}/{bname}", f"{e.CAMPAIGN_GCS}/inputs/sft_model/{bname}", timeout=300)

        e.upload_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json", manifest)
        ledger["inputs_manifest"] = manifest
        e.write_json(args.ledger, ledger)
        print(json.dumps({"staged": True, "campaign": e.CAMPAIGN_GCS, "files": list(manifest["files"].keys())}, indent=2))


def download_inputs(e, work: Path) -> None:
    manifest = e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json")
    data = work / "data"
    data.mkdir(parents=True, exist_ok=True)
    for name, spec in manifest["files"].items():
        if name == "code.tar.gz":
            continue
        if name.endswith(".tar.gz"):
            stem = name[:-7]
            marker = data / stem / ".staged.json"
            if marker.is_file() and e.read_json(marker) == spec:
                continue
            target = data / name
            e.gc("storage", "cp", f"{e.CAMPAIGN_GCS}/inputs/{name}", str(target), timeout=1800)
            if target.stat().st_size != spec["bytes"] or e.sha256(target) != spec["sha256"]:
                raise e.SafetyError("Checksum mismatch: " + name)
            if (data / stem).exists():
                e.shutil.rmtree(data / stem)
            e.safe_extract(target, data)
            target.unlink()
            e.write_json(marker, spec)
        else:
            target = data / name
            if target.is_file() and target.stat().st_size == spec["bytes"] and e.sha256(target) == spec["sha256"]:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            e.gc("storage", "cp", f"{e.CAMPAIGN_GCS}/inputs/{name}", str(target), timeout=1800)
            if target.stat().st_size != spec["bytes"] or e.sha256(target) != spec["sha256"]:
                raise e.SafetyError("Checksum mismatch: " + name)


def self_test() -> int:
    import unittest

    class TestL4Dpo(unittest.TestCase):
        def test_basics(self):
            e = runtime()
            wk = e.Worker(argparse.Namespace(run_id="ganesh-l4-dpo-test", zone="us-central1-a", max_seconds=3600))
            self.assertEqual(wk.run_id, "ganesh-l4-dpo-test")
            script = e.startup_script("ganesh-l4-dpo-test", "us-central1-a", 3600, "a" * 64)
            self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True).returncode, 0)
            self.assertIn("--machine-type=g2-standard-4", e.create_argv("ganesh-l4-dpo-test", "us-central1-a", 3600, "/tmp/s.sh"))

    res = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(TestL4Dpo))
    if not res.wasSuccessful():
        return 1
    print("L4_V3_ONPOLICY_DPO_SELFTEST_OK")
    return 0


def main(argv=None) -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw == ["--self-test"]:
        return self_test()
    e = runtime()
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("stage-inputs")
    st.add_argument("--sft-checkpoint", type=Path, default=ROOT / "checkpoints/ganesh-base-360m-sft-v3-2b")
    st.add_argument("--ledger", type=Path, default=e.LEDGER)
    st.add_argument("--approve-paid-gcp", action="store_true")

    lp = sub.add_parser("launch")
    lp.add_argument("--dry-run", action="store_true")
    lp.add_argument("--ledger", type=Path, default=e.LEDGER)
    lp.add_argument("--approve-paid-gcp", action="store_true")

    wp = sub.add_parser("watchdog")
    wp.add_argument("--once", action="store_true")
    wp.add_argument("--interval", type=int, default=60)
    wp.add_argument("--ledger", type=Path, default=e.LEDGER)
    wp.add_argument("--approve-paid-gcp", action="store_true")
    wp.set_defaults(dry_run=False)

    vp = sub.add_parser("vm-worker")
    vp.add_argument("--run-id", required=True)
    vp.add_argument("--zone", required=True)
    vp.add_argument("--max-seconds", type=int, required=True)
    vp.add_argument("--approve-paid-gcp", action="store_true")

    args = ap.parse_args(raw)
    try:
        if args.cmd != "launch" or not args.dry_run:
            if not getattr(args, "approve_paid_gcp", False):
                raise e.SafetyError(f"{args.cmd} requires --approve-paid-gcp")
        if args.cmd == "stage-inputs":
            stage_inputs(e, args)
        elif args.cmd == "launch":
            e.launch(args)
        elif args.cmd == "watchdog":
            while True:
                try:
                    if e.watchdog_once(args):
                        break
                except e.SafetyError as exc:
                    msg = str(exc)
                    if "No 1x L4 Spot capacity" in msg and not args.once:
                        print("[watchdog] All 1x L4 zones busy; sleeping 300s at $0.00...", flush=True)
                        time.sleep(300)
                        continue
                    if "telemetry/status.json" in msg and "matched no objects" in msg and not args.once:
                        print("[watchdog] VM booting; waiting 30s for initial telemetry/status.json...", flush=True)
                        time.sleep(30)
                        continue
                    raise
                if args.once:
                    break
                time.sleep(max(15, args.interval))
        elif args.cmd == "vm-worker":
            e.Worker(args).run()
        return 0
    except e.SafetyError as exc:
        print(f"SAFETY STOP: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
