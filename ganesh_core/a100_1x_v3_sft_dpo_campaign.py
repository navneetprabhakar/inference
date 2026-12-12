"""Option-4 `1x NVIDIA A100-40GB` Spot (`a2-highgpu-1g`, `$1.40/hr`, `$2.36` buffered hard cap)
Stage-2 Packed SFT (`sft_v3`) + Stage-3 On-Policy Python-Verified RSO-DPO campaign controller.

Initializes via instant server-side GCS copy from the verified `+1.98B` continual-pretrained base
(`ganesh-base-a100-v3-2b/.../step-00007538-wall-time`) and existing staged `sft_v3` / `dpo_v3_seed` / `onpolicy_v3_specs`.
Exports strictly internal checkpoints:
  - `ganesh-base-360m-sft-v3-2b`
  - `ganesh-base-360m-instruct-v3-2b`
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import importlib.util
import io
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
import uuid

GPU_COUNT = 1
MACHINE_TYPE = "a2-highgpu-1g"
BOOT_DISK_GB = 200
HOURLY_RATE_USD = 1.40
ESTIMATED_USD = 1.89
HARD_CAP_USD = 2.36  # Explicit user-approved +25% buffered cap ($1.89 * 1.25)
HARD_CAP_HOURS = round(HARD_CAP_USD / HOURLY_RATE_USD, 4)  # 1.6857h = 6,068s
WINDOW_SECONDS = 6068

SRC_INPUTS_GCS = "gs://forge-ownbase-a100-20261110/ganesh-base-a100-v3-2b/inputs"
SRC_BASE_STEP_GCS = (
    "gs://forge-ownbase-a100-20261110/ganesh-base-a100-v3-2b/vm-dumps/"
    "ganesh-l4-a100-20261211-180901-f4bffc/snapshots/slot-b/checkpoints/midtrain/step-00007538-wall-time"
)
SERVICE_ACCOUNT = "forge-ownbase-bench@executespecv1.iam.gserviceaccount.com"
ALL_A100_ZONES = [
    "us-central1-f",
    "us-west4-b",
    "us-west3-b",
    "us-central1-a",
    "us-central1-b",
    "us-central1-c",
    "us-east1-b",
    "us-west1-b",
    "europe-west4-a",
    "europe-west4-b",
]
FINAL_MODELS = (
    "ganesh-base-360m-sft-v3-2b",
    "ganesh-base-360m-instruct-v3-2b",
)
ROOT = Path(__file__).resolve().parents[1]


def stage_specs(work: Path) -> list[dict]:
    return [
        dict(
            name="sft",
            max_steps=750,  # 750 * 4 * 8 * 4096 = 98.3M dense packed SFT tokens (~54 min on 1x A100)
            learning_rate=2.5e-5,
            schedule="cosine",
            min_lr_ratio=0.1,
            warmup_steps=45,
            eval_every=250,
            save_every=150,
            rolling_keep=2,
        ),
        dict(name="onpolicy", max_steps=1),
        dict(
            name="dpo",
            max_steps=200,
            seq_len=2048,
            batch_size=4,
            grad_accum_steps=4,
            learning_rate=1.8e-6,
            min_lr_ratio=0.1,
            warmup_steps=20,
            beta=0.1,
            anchor_weight=0.40,
            eval_every=100,
            save_every=100,
            rolling_keep=2,
        ),
    ]


def trainer_argv(spec: dict, work: Path, *, seconds: float, resume=None) -> list[str]:
    cfg = dict(spec)
    name = cfg.pop("name")
    wall_mins = max(1.0, (seconds - 20.0) / 60.0)
    if name == "sft":
        opts = dict(
            mode="sft",
            pack_sft=True,
            compile_model=False,
            gradient_checkpointing=False,
            device="cuda",
            dtype="bf16",
            seq_len=4096,
            batch_size=4,
            grad_accum_steps=8,
            data_dir=str(work / "data/sft_v3"),
            output_dir=str(work / "artifacts/checkpoints/sft"),
            stage_name="sft",
            telemetry_file=str(work / "artifacts/telemetry/sft.json"),
            max_wall_minutes=wall_mins,
        )
        opts.update(cfg)
        opts["resume_from" if resume else "init_from"] = str(resume or (work / "data/base_model"))
        prefix = [sys.executable, "-m", "ganesh_core.trainer"]
    elif name == "dpo":
        active_dpo = work / "artifacts/onpolicy_dpo"
        dpo_data = active_dpo if (active_dpo / "train.jsonl").is_file() else (work / "data/dpo_v3_seed")
        opts = dict(
            device="cuda",
            dtype="bf16",
            seq_len=2048,
            batch_size=4,
            grad_accum_steps=4,
            gradient_checkpointing=True,
            data_dir=str(dpo_data),
            output_dir=str(work / "artifacts/checkpoints/dpo"),
            stage_name="dpo",
            telemetry_file=str(work / "artifacts/telemetry/dpo.json"),
            max_wall_minutes=wall_mins,
        )
        opts.update(cfg)
        opts["resume_from" if resume else "init_from"] = str(
            resume or (work / "artifacts/checkpoints" / FINAL_MODELS[0])
        )
        prefix = [sys.executable, "-m", "ganesh_core.dpo"]
    else:
        raise ValueError(f"Unknown trainer stage: {name}")

    argv = list(prefix)
    for key, value in opts.items():
        if value is False or value is None:
            continue
        argv.append("--" + key.replace("_", "-"))
        if value is not True:
            argv.append(str(value))
    return argv


def runtime():
    spec = importlib.util.spec_from_file_location("_ganesh_a100_1x_v3_sft_engine", ROOT / "ganesh_core/l4_campaign.py")
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)
    e = engine

    e.MACHINE_TYPE = MACHINE_TYPE
    e.CAMPAIGN_GCS = e.BUCKET + "/ganesh-base-a100-1x-v3-2b-sft-dpo"
    e.HOURLY_RATE_USD = HOURLY_RATE_USD
    e.HARD_CAP_USD = HARD_CAP_USD
    e.HARD_CAP_HOURS = HARD_CAP_HOURS
    e.BUDGET_BUFFER = 1.0  # $2.36 ALREADY includes the +25% buffer over $1.89
    e.PREFERRED_ZONES = list(ALL_A100_ZONES[:5])
    e.FALLBACK_ZONES = list(ALL_A100_ZONES[5:])
    e.WORK_DIR = Path("/var/tmp/ganesh_a100_1x_v3_sft")
    e.LEDGER = ROOT / "runs/a100_1x_v3_sft_dpo_ledger.json"
    e.FINAL_MODELS = FINAL_MODELS
    e.MAX_PREEMPTIONS = 12
    e.DUMP_INTERVAL_SECONDS = 150

    old_budget, old_startup = e.budget_seconds, e.startup_script
    e.budget_seconds = lambda ledger: min(WINDOW_SECONDS, old_budget(ledger))

    def create_argv(run_id, zone, seconds, script):
        return [
            "gcloud",
            "compute",
            "instances",
            "create",
            run_id,
            f"--project={e.PROJECT}",
            f"--zone={zone}",
            f"--machine-type={MACHINE_TYPE}",
            "--no-address",
            f"--service-account={SERVICE_ACCOUNT}",
            "--provisioning-model=SPOT",
            "--maintenance-policy=TERMINATE",
            "--instance-termination-action=DELETE",
            f"--max-run-duration={seconds}s",
            "--no-restart-on-failure",
            f"--boot-disk-size={BOOT_DISK_GB}GB",
            "--boot-disk-type=pd-ssd",
            "--boot-disk-auto-delete",
            f"--image={e.IMAGE}",
            f"--image-project={e.IMAGE_PROJECT}",
            "--scopes=https://www.googleapis.com/auth/devstorage.read_write,https://www.googleapis.com/auth/compute.readonly",
            f"--metadata-from-file=startup-script={script}",
        ]

    e.create_argv = create_argv

    def startup(run_id, zone, seconds, code_hash):
        script = old_startup(run_id, zone, seconds, code_hash)
        return script.replace(
            "ganesh_core.l4_campaign vm-worker",
            "ganesh_core.a100_1x_v3_sft_dpo_campaign vm-worker --approve-paid-gcp",
        )

    e.startup_script = startup
    e.trainer_argv = lambda sp, wk, *, seconds, resume=None: trainer_argv(sp, wk, seconds=seconds, resume=resume)
    e.stage_specs = stage_specs

    def launch_1x(args, *, locked=False):
        if args.dry_run:
            ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
            secs = e.budget_seconds(ledger)
            print(
                json.dumps(
                    dict(
                        dry_run=True,
                        campaign=e.CAMPAIGN_GCS,
                        machine_type=MACHINE_TYPE,
                        max_run_seconds=secs,
                        hard_cap_usd=HARD_CAP_USD,
                        trainer_blockers=e.trainer_blockers(),
                    ),
                    indent=2,
                )
            )
            return None

        ctx = contextlib.nullcontext() if locked else e.ledger_lock(args.ledger)
        with ctx:
            if not args.approve_paid_gcp:
                raise e.SafetyError("Real launch requires --approve-paid-gcp")
            e.require_trainer()
            ledger = e.validate_ledger(e.read_json(args.ledger))
            if any(not r.get("closed") for r in ledger["runs"]):
                raise e.SafetyError("Unreconciled run in ledger; run watchdog first")
            seconds = e.budget_seconds(ledger)
            e.require_no_instances()
            e.claim_controller(ledger)
            manifest = e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json")
            if manifest != ledger.get("inputs_manifest"):
                raise e.SafetyError("Staged GCS manifest differs from local ledger")
            code_hash = manifest["files"]["code.tar.gz"]["sha256"]
            preempted = {r.get("zone") for r in ledger["runs"] if r.get("state") == "disappeared"}
            ordered_zones = [z for z in ALL_A100_ZONES if z not in preempted] + [
                z for z in ALL_A100_ZONES if z in preempted
            ]
            for zone in ordered_zones:
                e.require_no_instances()
                run_id = "ganesh-l4-a100sft-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
                with tempfile.TemporaryDirectory(prefix="ganesh-a100sft-") as tmp:
                    script = Path(tmp) / "startup.sh"
                    script.write_text(e.startup_script(run_id, zone, seconds, code_hash))
                    run = dict(
                        run_id=run_id,
                        zone=zone,
                        started_at=time.time(),
                        max_seconds=seconds,
                        accounted_seconds=0,
                        closed=False,
                        state="create-pending",
                    )
                    ledger["runs"].append(run)
                    e.write_json(args.ledger, ledger)
                    result = e.command(e.create_argv(run_id, zone, seconds, script), timeout=600, check=False)
                    if result.returncode == 0:
                        run["state"] = "created"
                        ledger.pop("relaunch_pending", None)
                        e.write_json(args.ledger, ledger)
                        print(json.dumps(run, indent=2))
                        return run
                    e.require_no_instances()
                    if re.search(r"(ZONE_RESOURCE_POOL_EXHAUSTED|RESOURCE_POOL_EXHAUSTED|QUOTA_EXCEEDED)", result.stderr):
                        run.update(closed=True, state="capacity-unavailable")
                        e.write_json(args.ledger, ledger)
                        continue
                    if "Could not fetch resource:" in result.stderr:
                        run.update(closed=True, state="create-rejected")
                        e.write_json(args.ledger, ledger)
                    raise e.SafetyError("Create failed: " + result.stderr)
            raise e.SafetyError("No 1x A100-40GB Spot capacity across all configured zones")

    e.launch = launch_1x

    old_inventory, old_restore = e.file_inventory, e.restore_state

    def inventory(root):
        result = old_inventory(root)
        for item in result:
            item["sha256"] = e.sha256(Path(root) / item["path"])
        return result

    e.file_inventory = inventory

    def restore(work):
        old_restore(work)
        marker = work / "artifacts/DUMP_VERIFIED.json"
        if marker.exists():
            for item in e.read_json(marker)["files"]:
                if item["path"].startswith("telemetry/"):
                    continue
                if e.sha256(work / "artifacts" / item["path"]) != item["sha256"]:
                    raise e.SafetyError("Restored snapshot SHA-256 mismatch: " + item["path"])

    e.restore_state = restore
    e.download_inputs = lambda work: download_inputs(e, work)

    class A100SftWorker(e.Worker):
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
            )
            for sname in ("sft", "onpolicy", "dpo"):
                payload[sname + "_complete"] = (artifacts / f"{sname}_complete.json").exists()
            telemetry = artifacts / "telemetry" / f"{self.stage}.json"
            if telemetry.is_file():
                payload["trainer"] = e.read_json(telemetry)
            with self.status_lock:
                e.write_json(artifacts / "telemetry/status.json", payload)
                e.upload_json(e.CAMPAIGN_GCS + "/telemetry/status.json", payload)

        def run_onpolicy_stage(self) -> Path:
            artifacts = self.work / "artifacts"
            sft_ckpt = artifacts / "checkpoints" / FINAL_MODELS[0]
            active_dir = artifacts / "onpolicy_dpo"
            summary_out = artifacts / "manifests/onpolicy_rollout_summary.json"
            argv = [
                sys.executable,
                "-m",
                "ganesh_core.onpolicy_worker",
                "--sft-checkpoint",
                str(sft_ckpt),
                "--specs-path",
                str(self.work / "data/onpolicy_v3_specs.jsonl"),
                "--seed-dpo-dir",
                str(self.work / "data/dpo_v3_seed"),
                "--active-dpo-dir",
                str(active_dir),
                "--summary-out",
                str(summary_out),
                "--gpu-count",
                "1",
                "--num-rollouts",
                "6",
                "--max-prompts",
                "450",
            ]
            logs = artifacts / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            with (logs / "onpolicy.log").open("a") as log:
                self.process = e.subprocess.Popen(
                    argv, stdout=log, stderr=e.subprocess.STDOUT, start_new_session=True,
                    env={**os.environ, "PYTHONUNBUFFERED": "1"},
                )
                try:
                    while self.process.poll() is None:
                        if time.monotonic() - self.started >= self.max_seconds - e.DUMP_RESERVE_SECONDS:
                            self.request_stop()
                        if self.stop.wait(1):
                            raise e.SafetyError("On-policy rollout stage interrupted")
                    if self.process.returncode:
                        raise e.SafetyError(f"onpolicy_worker exit {self.process.returncode}")
                finally:
                    self.stop_child()
            return summary_out

        def train(self, spec, resume=None):
            remaining = self.max_seconds - (time.monotonic() - self.started) - e.DUMP_RESERVE_SECONDS
            if remaining <= 0:
                raise e.SafetyError("Insufficient budget time")
            argv = e.trainer_argv(spec, self.work, seconds=remaining, resume=resume)
            logs = self.work / "artifacts/logs"
            logs.mkdir(parents=True, exist_ok=True)
            e.write_json(self.work / f'artifacts/manifests/{spec["name"]}-command.json', {"argv": argv})
            with (logs / f'{spec["name"]}.log').open("a") as log:
                self.process = e.subprocess.Popen(
                    argv, stdout=log, stderr=e.subprocess.STDOUT, start_new_session=True,
                    env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTORCH_ALLOC_CONF": "expandable_segments:True"},
                )
                try:
                    while self.process.poll() is None:
                        if time.monotonic() - self.started >= self.max_seconds - e.DUMP_RESERVE_SECONDS:
                            self.request_stop()
                        if self.stop.wait(1):
                            raise e.SafetyError("Training interrupted")
                    if self.process.returncode:
                        raise e.SafetyError(f'Trainer exit {self.process.returncode}; inspect {log.name}')
                finally:
                    self.stop_child()
            p = e.latest_checkpoint(self.work / "artifacts/checkpoints" / spec["name"], spec["max_steps"])
            if p is None or e.read_json(p / "metadata.json")["step"] != spec["max_steps"]:
                raise e.SafetyError("Trainer did not reach requested step")
            return p

        def run_stages(self):
            artifacts = self.work / "artifacts"
            export_map = {"sft": FINAL_MODELS[0], "dpo": FINAL_MODELS[1]}
            for spec in e.stage_specs(self.work):
                name = spec["name"]
                self.stage = name
                receipt = artifacts / f"{name}_complete.json"
                if name == "onpolicy":
                    if receipt.exists() and (artifacts / "onpolicy_dpo/train.jsonl").is_file():
                        continue
                    self.status()
                    sum_file = self.run_onpolicy_stage()
                    rec_data = e.read_json(sum_file)
                    rec_data.update(stage="onpolicy", step=1, timestamp=e.utc())
                    e.write_json(receipt, rec_data)
                    if not e.sync_full_dump_to_gcs(self.work, self.run_id, "onpolicy-complete"):
                        raise e.SafetyError("On-policy dump unverified")
                    continue

                output = artifacts / "checkpoints" / name
                if receipt.exists():
                    continue
                self.status()
                cp = e.latest_checkpoint(output, spec["max_steps"])
                if cp is None or e.read_json(cp / "metadata.json")["step"] != spec["max_steps"]:
                    cp = self.train(spec, cp)
                alias = artifacts / "checkpoints" / export_map[name]
                with e.DUMP_LOCK:
                    if not alias.exists():
                        tmp = alias.with_name("." + alias.name + "-" + e.uuid.uuid4().hex)
                        tmp.mkdir()
                        for f in e.BASE_FILES:
                            e.shutil.copy2(cp / f, tmp / f)
                        tmp.rename(alias)
                    for step_dir in output.glob("step-*"):
                        for st_name in ("trainer_state.pt", "dpo_state.pt"):
                            st = step_dir / st_name
                            if st.is_file():
                                st.unlink()
                record = dict(stage=name, step=spec["max_steps"], timestamp=e.utc(), checkpoint=alias.relative_to(artifacts).as_posix())
                e.write_json(receipt, record)
                if not e.sync_full_dump_to_gcs(self.work, self.run_id, f"{name}-complete"):
                    raise e.SafetyError("Stage dump unverified")

        def run(self):
            e.COMMAND_STOP = self.cancel_commands
            self.work.mkdir(parents=True, exist_ok=True)
            handlers = {s: signal.signal(s, self.request_stop) for s in (signal.SIGTERM, signal.SIGINT)}
            threads, error, restored = [], None, False
            try:
                wheel_dir = self.work / "code/vendor_wheels"
                missing = [p for p in ("tiktoken", "safetensors", "numpy") if importlib.util.find_spec(p) is None]
                if missing:
                    offline_flags = ["--no-index", f"--find-links={wheel_dir}"]
                    res = e.command([sys.executable, "-m", "pip", "install", "--quiet", *offline_flags, *missing], timeout=600, check=False)
                    if res.returncode != 0:
                        e.command([sys.executable, "-m", "pip", "install", "--quiet", "--break-system-packages", *offline_flags, *missing], timeout=600)
                gpus = e.command(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"]).stdout.strip().splitlines()
                if len(gpus) != 1 or not re.search(r"\bA100\b", gpus[0]):
                    raise e.SafetyError(f"Expected 1x A100-40GB; found {gpus}")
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
                    e.command(["sudo", "poweroff"], timeout=30)
            if error is not None:
                raise error

    e.Worker = A100SftWorker

    def download_models_ipv4(status, ledger):
        run_id = status["run_id"]
        uri = f"{e.CAMPAIGN_GCS}/vm-dumps/{run_id}"
        receipt = e.remote_json(uri + "/DUMP_VERIFIED.json")
        e.validate_receipt(receipt)
        snapshot = receipt["snapshot_uri"]
        e.verify_sizes(snapshot, receipt["files"])
        access_tok = e.command(["gcloud", "auth", "print-access-token"], timeout=60).stdout.strip()
        bucket_name = e.BUCKET.replace("gs://", "").strip("/")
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
                    rel_sub = f["path"][len(prefix) :]
                    dest_p = tmp / rel_sub
                    dest_p.parent.mkdir(parents=True, exist_ok=True)
                    obj_name = urllib.parse.quote(f"{snap_prefix}/{f['path']}", safe="")
                    url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}/o/{obj_name}?alt=media"
                    e.command(["curl", "-4", "-sS", "--fail", "-H", f"Authorization: Bearer {access_tok}", "-o", str(dest_p), url], timeout=1800)
                    if dest_p.stat().st_size != f["bytes"] or ("sha256" in f and e.sha256(dest_p) != f["sha256"]):
                        raise e.SafetyError("Download checksum mismatch: " + f["path"])
                e.write_json(tmp / "GCS_DOWNLOAD.json", receipt)
                tmp.rename(target)
        print(json.dumps(dict(campaign_complete=True, checkpoints=[str(ROOT / "checkpoints" / n) for n in e.FINAL_MODELS], accrued_usd=round(ledger["accrued_usd"], 4)), indent=2))

    e.download_models = download_models_ipv4
    return e


def stage_inputs(e, args) -> None:
    base_dir = Path(args.base_checkpoint)
    with e.ledger_lock(args.ledger):
        ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
        e.require_no_instances()
        e.claim_controller(ledger)
        e.write_json(args.ledger, ledger)

        access_tok = e.command(["gcloud", "auth", "print-access-token"], timeout=60).stdout.strip()
        bucket_name = e.BUCKET.replace("gs://", "").strip("/")
        campaign_prefix = e.CAMPAIGN_GCS.replace(e.BUCKET + "/", "").strip("/")

        def upload_ipv4(local_path: Path, gcs_rel: str) -> None:
            enc_name = urllib.parse.quote(f"{campaign_prefix}/inputs/{gcs_rel}", safe="")
            url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket_name}/o?uploadType=media&name={enc_name}"
            res = e.command(
                ["curl", "-4", "-sS", "--fail", "-X", "POST", "-H", f"Authorization: Bearer {access_tok}",
                 "-H", "Content-Type: application/octet-stream", "--data-binary", f"@{local_path}", url],
                timeout=600,
            )
            if int(json.loads(res.stdout).get("size", -1)) != local_path.stat().st_size:
                raise e.SafetyError("Upload size mismatch: " + gcs_rel)

        src_manifest = e.remote_json(SRC_INPUTS_GCS + "/inputs_manifest.json")
        manifest = dict(
            project=e.PROJECT,
            campaign=e.CAMPAIGN_GCS,
            files={},
            trainer_sha256=e.sha256(ROOT / "ganesh_core/trainer.py"),
            dpo_sha256=e.sha256(ROOT / "ganesh_core/dpo.py"),
        )
        # 1) Upload fresh code.tar.gz (~7.4 MB via IPv4 in ~4s)
        with tempfile.TemporaryDirectory(prefix="a100sft-code-") as tmp:
            code = Path(tmp) / "code.tar.gz"
            e.make_tar(code, [(ROOT / "ganesh_core", "ganesh_core"), (ROOT / "tests", "tests"), (ROOT / "vendor_wheels", "vendor_wheels")])
            manifest["files"]["code.tar.gz"] = dict(bytes=code.stat().st_size, sha256=e.sha256(code))
            upload_ipv4(code, "code.tar.gz")

        # 2) Instant server-side GCS copy of sft_v3.tar.gz, dpo_v3_seed.tar.gz, onpolicy_v3_specs.jsonl
        for reuse_name in ("sft_v3.tar.gz", "dpo_v3_seed.tar.gz", "onpolicy_v3_specs.jsonl"):
            manifest["files"][reuse_name] = src_manifest["files"][reuse_name]
            e.gc("storage", "cp", f"{SRC_INPUTS_GCS}/{reuse_name}", f"{e.CAMPAIGN_GCS}/inputs/{reuse_name}", timeout=300)

        # 3) Instant server-side GCS copy of +1.98B pretrained-v3-2b weights from slot-b!
        for bname in e.BASE_FILES:
            local_f = base_dir / bname
            manifest["files"]["base_model/" + bname] = dict(bytes=local_f.stat().st_size, sha256=e.sha256(local_f))
            e.gc("storage", "cp", f"{SRC_BASE_STEP_GCS}/{bname}", f"{e.CAMPAIGN_GCS}/inputs/base_model/{bname}", timeout=300)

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

    class Test1xA100Sft(unittest.TestCase):
        def test_basics(self):
            e = runtime()
            self.assertEqual(e.trainer_blockers(), [])
            wk = e.Worker(argparse.Namespace(run_id="ganesh-l4-a100sft-test", zone="us-central1-f", max_seconds=6000))
            self.assertEqual(wk.run_id, "ganesh-l4-a100sft-test")
            script = e.startup_script("ganesh-l4-a100sft-test", "us-central1-f", 6000, "a" * 64)
            self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True).returncode, 0)
            self.assertIn("--machine-type=a2-highgpu-1g", e.create_argv("ganesh-l4-a100sft-test", "us-central1-f", 6000, "/tmp/s.sh"))

    res = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Test1xA100Sft))
    if not res.wasSuccessful():
        return 1
    print("A100_1X_V3_SFT_DPO_SELFTEST_OK")
    return 0


def main(argv=None) -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw == ["--self-test"]:
        return self_test()
    e = runtime()
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("stage-inputs")
    st.add_argument("--base-checkpoint", type=Path, default=ROOT / "checkpoints/ganesh-base-360m-pretrained-v3-2b")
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
                    if "No 1x A100-40GB Spot capacity" in msg and not args.once:
                        print("[watchdog] All 1x A100 zones busy; sleeping 300s at $0.00...", flush=True)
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
