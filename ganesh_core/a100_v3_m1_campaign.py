"""Milestone-1 (`+2.04B` Zero-Replay 4-Stream Base + Packed SFT + 4-GPU On-Policy RSO-DPO)
4x NVIDIA A100-40GB Spot (`a2-highgpu-4g`, `$5.60/hr`, `$33.25` buffered hard cap) campaign controller.

Exports strictly internal checkpoints (zero external HF publishing):
  - `ganesh-base-360m-pretrained-v3-2b`
  - `ganesh-base-360m-sft-v3-2b`
  - `ganesh-base-360m-instruct-v3-2b`

Commands:
  - `--self-test`
  - `launch --dry-run`
  - `stage-inputs --approve-paid-gcp`
  - `launch --approve-paid-gcp`
  - `watchdog [--once] --approve-paid-gcp`
  - `vm-worker ...` (invoked automatically inside GCE Spot VM)
"""
from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

GPU_COUNT = 4
MACHINE_TYPE = "a2-highgpu-4g"
BOOT_DISK_GB = 250
HOURLY_RATE_USD = 5.60
ESTIMATED_USD = 26.60
HARD_CAP_USD = 33.25  # Explicit user-approved +25% buffered cap ($26.60 * 1.25)
HARD_CAP_HOURS = round(HARD_CAP_USD / HOURLY_RATE_USD, 4)  # 5.9375 hours hard ceiling
WINDOW_SECONDS = 21600
GLOBAL_PRETRAIN_BATCH_TOKENS = GPU_COUNT * 4 * 4 * 4096  # 262,144 tokens/step
TARGET_PRETRAIN_STEPS = 7800  # 2,044,723,200 unique zero-replay 4-stream tokens
TARGET_PRETRAIN_TOKENS = TARGET_PRETRAIN_STEPS * GLOBAL_PRETRAIN_BATCH_TOKENS

PREV_BASE_INPUTS_GCS = "gs://forge-ownbase-a100-20261110/ganesh-base-l4-v2.3/inputs"
SERVICE_ACCOUNT = "forge-ownbase-bench@executespecv1.iam.gserviceaccount.com"
ALL_A100_ZONES = [
    "us-west4-b",
    "us-west3-b",
    "us-central1-f",
    "us-central1-a",
    "us-central1-b",
    "us-central1-c",
    "us-east1-b",
    "us-west1-b",
    "europe-west4-a",
    "europe-west4-b",
]
FINAL_MODELS = (
    "ganesh-base-360m-pretrained-v3-2b",
    "ganesh-base-360m-sft-v3-2b",
    "ganesh-base-360m-instruct-v3-2b",
)
ROOT = Path(__file__).resolve().parents[1]


def midtrain_spec() -> dict:
    return dict(
        name="midtrain",
        max_steps=TARGET_PRETRAIN_STEPS,
        target_tokens=TARGET_PRETRAIN_TOKENS,
        learning_rate=1.2e-4,
        min_lr_ratio=0.1,
        warmup_steps=200,
        schedule="wsd",
        decay_steps=1560,  # 20% WSD cooldown (steps 6,240 -> 7,800)
        milestone_steps="3900",  # +1.02B mid-run validation checkpoint
        save_every=100,  # ~3.8 min per checkpoint -> locks forward progress even on short Spot windows
        eval_every=300,
        eval_batches=16,
        rolling_keep=2,
    )


def stage_specs(work: Path) -> list[dict]:
    from ganesh_core.tokenizer import GaneshTokenizer
    from ganesh_core.trainer import PackedSFTDataset, SFTConversationDataset

    tok = GaneshTokenizer()
    raw_sft = SFTConversationDataset(work / "data/sft_v3/train.jsonl", tok, 4096)
    packed_sft = PackedSFTDataset(raw_sft, 4096, seed=42)
    # 4 GPUs * batch_size=2 * grad_accum_steps=4 = 32 packed 4096-token windows/step (~1.15 epochs)
    sft_steps = min(1600, max(400, math.ceil((1.15 * len(packed_sft)) / 32)))
    return [
        dict(name="probe", max_steps=16, save_every=16, eval_every=16, warmup_steps=4, rolling_keep=1),
        midtrain_spec(),
        dict(
            name="sft",
            max_steps=sft_steps,
            learning_rate=2.5e-5,
            schedule="cosine",
            min_lr_ratio=0.1,
            warmup_steps=60,
            eval_every=200,
            save_every=150,
            rolling_keep=2,
        ),
        dict(name="onpolicy", max_steps=1),
        dict(
            name="dpo",
            max_steps=240,
            seq_len=2048,
            batch_size=4,
            grad_accum_steps=4,
            learning_rate=1.8e-6,
            min_lr_ratio=0.1,
            warmup_steps=25,
            beta=0.1,
            anchor_weight=0.40,
            eval_every=80,
            save_every=80,
            rolling_keep=2,
        ),
    ]


def trainer_argv(spec: dict, work: Path, *, seconds: float, resume=None) -> list[str]:
    cfg = dict(spec)
    name = cfg.pop("name")
    wall_mins = max(1.0, (seconds - 20.0) / 60.0)

    if name in ("probe", "midtrain"):
        opts = dict(
            mode="pretrain",
            isolate_pretrain_docs=True,
            device="cuda",
            dtype="bf16",
            seq_len=4096,
            batch_size=4,
            grad_accum_steps=4,
            compile_model=False,
            gradient_checkpointing=False,
            data_dir=str(work / "data/base_v3_2b"),
            output_dir=str(work / "artifacts/checkpoints" / name),
            stage_name=name,
            telemetry_file=str(work / "artifacts/telemetry" / f"{name}.json"),
            max_wall_minutes=wall_mins,
        )
        opts.update(cfg)
        opts["resume_from" if resume else "init_from"] = str(resume or work / "data/base_model")
        prefix = [
            sys.executable,
            "-m",
            "torch.distributed.run",
            "--standalone",
            f"--nproc_per_node={GPU_COUNT}",
            "-m",
            "ganesh_core.trainer",
        ]
    elif name == "sft":
        opts = dict(
            mode="sft",
            pack_sft=True,
            compile_model=False,
            gradient_checkpointing=True,
            device="cuda",
            dtype="bf16",
            seq_len=4096,
            batch_size=2,
            grad_accum_steps=4,
            data_dir=str(work / "data/sft_v3"),
            output_dir=str(work / "artifacts/checkpoints/sft"),
            stage_name="sft",
            telemetry_file=str(work / "artifacts/telemetry/sft.json"),
            max_wall_minutes=wall_mins,
        )
        opts.update(cfg)
        opts["resume_from" if resume else "init_from"] = str(
            resume or (work / "artifacts/checkpoints" / FINAL_MODELS[0])
        )
        prefix = [
            sys.executable,
            "-m",
            "torch.distributed.run",
            "--standalone",
            f"--nproc_per_node={GPU_COUNT}",
            "-m",
            "ganesh_core.trainer",
        ]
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
            resume or (work / "artifacts/checkpoints" / FINAL_MODELS[1])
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


def cost_report() -> None:
    print(
        f"Milestone-1 (+2.04B 4-Stream Zero-Replay Base + Packed SFT + 4-GPU On-Policy RSO-DPO): "
        f"{TARGET_PRETRAIN_STEPS:,} steps x {GLOBAL_PRETRAIN_BATCH_TOKENS:,} tok/step; WSD 20% cooldown"
    )
    print("Device                        tok/s          hours        days      Est USD    +25% Cap")
    rows = (
        ("Local M4 Mac ($0.00)", 776.0, 0.00, 32.5),
        ("1x NVIDIA T4 Spot", 2_100.0, 0.14, 18.0),
        ("1x NVIDIA L4 Spot (g2-4)", 8_804.0, 0.28, 4.2),
        ("1x NVIDIA A100-40GB Spot", 33_000.0, 1.40, 1.6),
        ("2x NVIDIA A100-40GB Spot", 65_000.0, 2.80, 0.9),
        ("4x NVIDIA A100-40GB Spot", 135_000.0, HOURLY_RATE_USD, 0.55),
    )
    for label, tps, rate, post_h in rows:
        hrs = TARGET_PRETRAIN_TOKENS / tps / 3600.0 + post_h
        usd = hrs * rate
        print(f"{label:<28}{tps:>9,.0f}{hrs:>14.2f}{hrs/24:>12.2f}{usd:>13.2f}{usd*1.25:>12.2f}")
    print(
        f"Approved 4x A100-40GB Spot budget: ~${ESTIMATED_USD:.2f} estimated, "
        f"${HARD_CAP_USD:.2f} (+25% buffered hard ceiling = {HARD_CAP_HOURS:.2f}h max)."
    )
    print("Zone failover: un-preempted zones sorted first across " + ", ".join(ALL_A100_ZONES))
    print("Rollback: alternating slot-a/slot-b SHA-256 verified GCS snapshots; pretrained-v2 untouched.")


def validate_u16_dataset(e, directory: Path) -> dict:
    directory = Path(directory)
    manifest = e.read_json(directory / "manifest.json")
    listed = set()
    totals = {"train": 0, "val": 0}
    for item in manifest["files"]:
        rel = Path(item["path"])
        if rel.is_absolute() or ".." in rel.parts or len(rel.parts) != 2 or rel.parts[0] not in totals or rel.suffix != ".u16":
            raise e.SafetyError(f"Invalid dataset manifest path: {rel}")
        path = directory / rel
        if (
            path.is_symlink()
            or rel.as_posix() in listed
            or not path.is_file()
            or path.stat().st_size != item["tokens"] * 2
            or e.sha256(path) != item["sha256"]
        ):
            raise e.SafetyError(f"Shard size/SHA-256 mismatch: {rel}")
        listed.add(rel.as_posix())
        totals[rel.parts[0]] += item["tokens"]
    if listed != {p.relative_to(directory).as_posix() for p in directory.rglob("*.u16")}:
        raise e.SafetyError("Unlisted .u16 shards present in directory")
    if any(totals[s] < 8192 or totals[s] != manifest["splits"][s]["tokens"] for s in totals):
        raise e.SafetyError("Split token totals mismatch manifest")
    return manifest


def runtime():
    spec = importlib.util.spec_from_file_location("_ganesh_a100_v3_2b_engine", ROOT / "ganesh_core/l4_campaign.py")
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)
    e = engine

    e.MACHINE_TYPE = MACHINE_TYPE
    e.CAMPAIGN_GCS = e.BUCKET + "/ganesh-base-a100-v3-2b"
    e.HOURLY_RATE_USD = HOURLY_RATE_USD
    e.HARD_CAP_USD = HARD_CAP_USD
    e.HARD_CAP_HOURS = HARD_CAP_HOURS
    e.BUDGET_BUFFER = 1.0  # HARD_CAP_USD ($33.25) ALREADY includes the +25% buffer over $26.60!
    e.PREFERRED_ZONES = list(ALL_A100_ZONES[:4])
    e.FALLBACK_ZONES = list(ALL_A100_ZONES[4:])
    e.WORK_DIR = Path("/var/tmp/ganesh_a100_v3_2b")
    e.LEDGER = ROOT / "runs/a100_v3_2b_ledger.json"
    e.FINAL_MODELS = FINAL_MODELS
    e.MAX_PREEMPTIONS = 20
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
        script = script.replace('"gpu_count": 1', f'"gpu_count": {GPU_COUNT}')
        return script.replace(
            "ganesh_core.l4_campaign vm-worker",
            "ganesh_core.a100_v3_m1_campaign vm-worker --approve-paid-gcp",
        )

    e.startup_script = startup

    def blockers(root=ROOT):
        required = {
            "trainer": {
                "mode",
                "isolate_pretrain_docs",
                "init_from",
                "resume_from",
                "seq_len",
                "schedule",
                "decay_steps",
                "milestone_steps",
                "target_tokens",
                "max_wall_minutes",
                "gradient_checkpointing",
                "pack_sft",
                "compile_model",
                "batch_size",
                "grad_accum_steps",
                "learning_rate",
                "min_lr_ratio",
            },
            "dpo": {
                "device",
                "dtype",
                "seq_len",
                "batch_size",
                "grad_accum_steps",
                "learning_rate",
                "min_lr_ratio",
                "warmup_steps",
                "beta",
                "anchor_weight",
                "gradient_checkpointing",
                "eval_every",
                "save_every",
                "rolling_keep",
                "init_from",
                "resume_from",
                "data_dir",
                "output_dir",
                "max_steps",
                "stage_name",
                "telemetry_file",
                "max_wall_minutes",
            },
        }
        issues = []
        for mod_name, req_fields in required.items():
            p = Path(root) / "ganesh_core" / f"{mod_name}.py"
            if not p.is_file():
                issues.append(f"Missing ganesh_core.{mod_name}")
                continue
            tree = ast.parse(p.read_text())
            fields = {
                n.target.id
                for n in ast.walk(tree)
                if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
            }
            if req_fields - fields:
                issues.append(f"{mod_name} missing: " + ", ".join(sorted(req_fields - fields)))
        return issues

    e.trainer_blockers = blockers
    e.trainer_argv = lambda sp, wk, *, seconds, resume=None: trainer_argv(sp, wk, seconds=seconds, resume=resume)
    e.stage_specs = stage_specs

    # Fix zone ordering so ALL un-preempted zones across ALL_A100_ZONES are tried ahead of any preempted zone!
    def launch_a100(args, *, locked=False):
        if args.dry_run:
            cost_report()
            ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
            secs = e.budget_seconds(ledger)
            print(
                json.dumps(
                    dict(
                        dry_run=True,
                        campaign=e.CAMPAIGN_GCS,
                        machine_type=MACHINE_TYPE,
                        gpu_count=GPU_COUNT,
                        max_run_seconds=secs,
                        hard_cap_usd=HARD_CAP_USD,
                        trainer_blockers=e.trainer_blockers(),
                        zones=ALL_A100_ZONES,
                        sample_create_argv=e.create_argv("ganesh-l4-dryrun", ALL_A100_ZONES[0], secs, "/tmp/startup.sh"),
                    ),
                    indent=2,
                )
            )
            return None

        ctx = contextlib.nullcontext() if locked else e.ledger_lock(args.ledger)
        with ctx:
            if not args.approve_paid_gcp:
                raise e.SafetyError("Real launch requires explicit --approve-paid-gcp")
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
            if manifest.get("trainer_sha256") != e.sha256(ROOT / "ganesh_core/trainer.py"):
                raise e.SafetyError("trainer.py modified since stage-inputs; pass --refresh-code")
            if manifest.get("dpo_sha256") != e.sha256(ROOT / "ganesh_core/dpo.py"):
                raise e.SafetyError("dpo.py modified since stage-inputs; pass --refresh-code")
            code_hash = manifest["files"]["code.tar.gz"]["sha256"]
            if not re.fullmatch("[0-9a-f]{64}", code_hash):
                raise e.SafetyError("Invalid code.tar.gz SHA-256")

            preempted = {r.get("zone") for r in ledger["runs"] if r.get("state") == "disappeared"}
            ordered_zones = [z for z in ALL_A100_ZONES if z not in preempted] + [
                z for z in ALL_A100_ZONES if z in preempted
            ]
            for zone in ordered_zones:
                e.require_no_instances()
                # Keep `ganesh-l4-` prefix for full regex compatibility with sync_full_dump_to_gcs & reconcile
                run_id = "ganesh-l4-a100-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
                with tempfile.TemporaryDirectory(prefix="ganesh-a100-launch-") as tmp:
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
                    raise e.SafetyError("Create failed ambiguously: " + result.stderr)
            raise e.SafetyError("No 4x A100-40GB Spot capacity across all configured zones")

    e.launch = launch_a100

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
                if (
                    not re.fullmatch("[0-9a-f]{64}", item.get("sha256", ""))
                    or e.sha256(work / "artifacts" / item["path"]) != item["sha256"]
                ):
                    raise e.SafetyError("Restored snapshot SHA-256 mismatch: " + item["path"])

    e.restore_state = restore
    e.download_inputs = lambda work: download_inputs(e, work)

    class V3A100Worker(e.Worker):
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
            for sname in ("probe", "midtrain", "sft", "onpolicy", "dpo"):
                payload[sname + "_complete"] = (artifacts / f"{sname}_complete.json").exists()
            for extra in ("probe", "onpolicy"):
                rec = artifacts / f"{extra}_complete.json"
                if rec.is_file():
                    payload[extra] = e.read_json(rec)
            telemetry = artifacts / "telemetry" / f"{self.stage}.json"
            if telemetry.is_file():
                payload["trainer"] = e.read_json(telemetry)
            with self.status_lock:
                e.write_json(artifacts / "telemetry/status.json", payload)
                e.upload_json(e.CAMPAIGN_GCS + "/telemetry/status.json", payload)

        def run_onpolicy_stage(self) -> Path:
            if self.stop.is_set():
                raise e.SafetyError("Worker stopping")
            artifacts = self.work / "artifacts"
            sft_ckpt = artifacts / "checkpoints" / FINAL_MODELS[1]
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
                str(GPU_COUNT),
                "--num-rollouts",
                "6",
                "--max-prompts",
                "1600",
            ]
            logs = artifacts / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            child_env = {
                k: v
                for k, v in {**os.environ, "PYTHONUNBUFFERED": "1"}.items()
                if k not in ("RANK", "LOCAL_RANK", "WORLD_SIZE", "MASTER_ADDR", "MASTER_PORT")
            }
            with (logs / "onpolicy.log").open("a") as log:
                self.process = e.subprocess.Popen(
                    argv, stdout=log, stderr=e.subprocess.STDOUT, start_new_session=True, env=child_env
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
            if not (active_dir / "train.jsonl").is_file() or not summary_out.is_file():
                raise e.SafetyError("onpolicy_worker did not produce active DPO dataset")
            return summary_out

        def train(self, spec, resume=None):
            if self.stop.is_set():
                raise e.SafetyError("Worker stopping")
            remaining = self.max_seconds - (time.monotonic() - self.started) - e.DUMP_RESERVE_SECONDS
            if remaining <= 0:
                raise e.SafetyError("Insufficient budget time for training and final dump")
            argv = e.trainer_argv(spec, self.work, seconds=remaining, resume=resume)
            logs = self.work / "artifacts/logs"
            logs.mkdir(parents=True, exist_ok=True)
            e.write_json(self.work / f'artifacts/manifests/{spec["name"]}-command.json', {"argv": argv})
            child_env = {
                k: v
                for k, v in {
                    **os.environ,
                    "PYTHONUNBUFFERED": "1",
                    "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
                    "NCCL_ASYNC_ERROR_HANDLING": "1",
                    "OMP_NUM_THREADS": "8",
                }.items()
                if k not in ("RANK", "LOCAL_RANK", "WORLD_SIZE", "MASTER_ADDR", "MASTER_PORT")
            }
            if spec["name"] == "dpo":
                child_env["CUDA_VISIBLE_DEVICES"] = "0"
            with (logs / f'{spec["name"]}.log').open("a") as log:
                self.process = e.subprocess.Popen(
                    argv, stdout=log, stderr=e.subprocess.STDOUT, start_new_session=True, env=child_env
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
                raise e.SafetyError("Trainer did not reach requested step; no completion receipt written")
            return p

        def run_stages(self):
            artifacts = self.work / "artifacts"
            export_map = {
                "midtrain": FINAL_MODELS[0],
                "sft": FINAL_MODELS[1],
                "dpo": FINAL_MODELS[2],
            }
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
                        raise e.SafetyError("On-policy completion dump not verified")
                    continue

                output = artifacts / "checkpoints" / name
                if receipt.exists():
                    recorded = e.read_json(receipt)
                    rel = Path(recorded["checkpoint"])
                    if rel.is_absolute() or ".." in rel.parts or recorded.get("step") != spec["max_steps"]:
                        raise e.SafetyError("Invalid stage completion receipt")
                    if not all((artifacts / rel / f).is_file() for f in e.BASE_FILES):
                        raise e.SafetyError("Completion receipt points to missing checkpoint")
                    continue

                self.status()
                cp = e.latest_checkpoint(output, spec["max_steps"])
                if cp is None or e.read_json(cp / "metadata.json")["step"] != spec["max_steps"]:
                    cp = self.train(spec, cp)
                record = dict(stage=name, step=spec["max_steps"], timestamp=e.utc())
                if name == "probe":
                    telemetry = e.read_json(artifacts / "telemetry/probe.json")
                    tps = telemetry.get("tokens_per_sec", 0)
                    if not isinstance(tps, (int, float)) or not math.isfinite(tps) or tps <= 0:
                        raise e.SafetyError("Probe has no valid measured throughput")
                    record.update(
                        tokens_per_sec=tps,
                        usd_per_1b_tokens=round(1e9 / tps / 3600.0 * HOURLY_RATE_USD, 3),
                        estimated_2b_midtrain_hours=round(TARGET_PRETRAIN_TOKENS / tps / 3600.0, 3),
                        estimated_2b_midtrain_usd=round(TARGET_PRETRAIN_TOKENS / tps / 3600.0 * HOURLY_RATE_USD, 2),
                    )
                    state_pt = cp / "trainer_state.pt"
                    if state_pt.is_file():
                        state_pt.unlink()
                else:
                    alias = artifacts / "checkpoints" / export_map[name]
                    with e.DUMP_LOCK:
                        if alias.exists():
                            if any(
                                not (alias / f).is_file() or e.sha256(alias / f) != e.sha256(cp / f)
                                for f in e.BASE_FILES
                            ):
                                raise e.SafetyError("Immutable final checkpoint conflict")
                        else:
                            e.disk_guard(alias, sum((cp / f).stat().st_size for f in e.BASE_FILES))
                            tmp = alias.with_name("." + alias.name + "-" + e.uuid.uuid4().hex)
                            tmp.mkdir()
                            for f in e.BASE_FILES:
                                e.shutil.copy2(cp / f, tmp / f)
                            tmp.rename(alias)
                    with e.DUMP_LOCK:
                        for step_dir in output.glob("step-*"):
                            for st_name in ("trainer_state.pt", "dpo_state.pt"):
                                st = step_dir / st_name
                                if st.is_file():
                                    st.unlink()
                    cp = alias
                record["checkpoint"] = cp.relative_to(artifacts).as_posix()
                e.write_json(receipt, record)
                if not e.sync_full_dump_to_gcs(self.work, self.run_id, f"{name}-complete"):
                    raise e.SafetyError("Stage completion dump not verified")

        def run(self):
            e.COMMAND_STOP = self.cancel_commands
            self.work.mkdir(parents=True, exist_ok=True)
            handlers = {s: signal.signal(s, self.request_stop) for s in (signal.SIGTERM, signal.SIGINT)}
            threads, error, restored = [], None, False
            try:
                wheel_dir = self.work / "code/vendor_wheels"
                if not wheel_dir.is_dir():
                    raise e.SafetyError("Offline vendor_wheels directory required")
                e.require_trainer()
                missing = [p for p in ("tiktoken", "safetensors", "numpy") if importlib.util.find_spec(p) is None]
                if missing:
                    offline_flags = ["--no-index", f"--find-links={wheel_dir}"]
                    pip_res = e.command(
                        [sys.executable, "-m", "pip", "install", "--quiet", *offline_flags, *missing],
                        timeout=600,
                        check=False,
                    )
                    if pip_res.returncode != 0:
                        e.command(
                            [sys.executable, "-m", "pip", "install", "--quiet", "--break-system-packages", *offline_flags, *missing],
                            timeout=600,
                        )
                gpus = e.command(
                    ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"]
                ).stdout.strip().splitlines()
                if len(gpus) != GPU_COUNT or any(
                    not re.search(r"\bA100\b", g) or float(g.rsplit(",", 1)[1]) < 38000 for g in gpus
                ):
                    raise e.SafetyError(f"Worker requires exactly {GPU_COUNT} NVIDIA A100-40GB GPUs; found {gpus}")
                self.stage = "staging"
                e.restore_state(self.work)
                restored = True
                e.write_json(
                    self.work / "artifacts/telemetry/worker.json",
                    {"run_id": self.run_id, "gpu_count": GPU_COUNT, "machine_type": MACHINE_TYPE, "started": e.utc()},
                )
                for target in (self.monitor, self.periodic_dump):
                    thread = threading.Thread(target=target, daemon=True)
                    thread.start()
                    threads.append(thread)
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
                for thread in threads:
                    thread.join()
                e.COMMAND_STOP = None
                if (self.work / "artifacts/logs").is_dir():
                    e.gc(
                        "storage",
                        "cp",
                        "-r",
                        str(self.work / "artifacts/logs"),
                        f"{e.CAMPAIGN_GCS}/vm-dumps/{self.run_id}/",
                        timeout=120,
                        check=False,
                    )
                if restored:
                    self.dump_verified = e.sync_full_dump_to_gcs(
                        self.work, self.run_id, self.reason, final=(error is None)
                    )
                self.complete = error is None and self.dump_verified
                try:
                    self.status()
                except Exception as exc:
                    print(f"Final telemetry failed: {exc}", file=sys.stderr)
                for signum, handler in handlers.items():
                    signal.signal(signum, handler)
                if self.complete:
                    e.command(["sudo", "poweroff"], timeout=30)
            if error is not None:
                raise error
            if not self.dump_verified:
                raise e.SafetyError("Final dump unverified: refusing guest poweroff")

    e.Worker = V3A100Worker

    def download_models_ipv4(status, ledger):
        import urllib.parse

        run_id = status["run_id"]
        uri = f"{e.CAMPAIGN_GCS}/vm-dumps/{run_id}"
        receipt = e.remote_json(uri + "/DUMP_VERIFIED.json")
        e.validate_receipt(receipt)
        if not receipt.get("final") or receipt.get("run_id") != run_id:
            raise e.SafetyError("No final verified dump for completed campaign")
        snapshot = receipt.get("snapshot_uri", "")
        if not re.fullmatch(re.escape(uri) + r"/snapshots/(?:slot-[ab]|[a-f0-9]{32})", snapshot):
            raise e.SafetyError("Invalid final snapshot location")
        if e.remote_json(snapshot + "/DUMP_VERIFIED.json") != receipt:
            raise e.SafetyError("Final snapshot receipt mismatch")
        e.verify_sizes(snapshot, receipt["files"])

        access_tok = e.command(["gcloud", "auth", "print-access-token"], timeout=60).stdout.strip()
        bucket_name = e.BUCKET.replace("gs://", "").strip("/")
        snap_prefix = snapshot.replace(e.BUCKET + "/", "").strip("/")

        for name in e.FINAL_MODELS:
            prefix = "checkpoints/" + name + "/"
            files = [f for f in receipt["files"] if f["path"].startswith(prefix)]
            if not {"model.safetensors", "config.json"} <= {f["path"][len(prefix) :] for f in files}:
                raise e.SafetyError("Final dump missing model/config for " + name)
            target = ROOT / "checkpoints" / name
            if target.exists():
                if (
                    (target / "GCS_DOWNLOAD.json").exists()
                    and e.read_json(target / "GCS_DOWNLOAD.json") == receipt
                    and all(
                        (target / f["path"][len(prefix) :]).is_file()
                        and (target / f["path"][len(prefix) :]).stat().st_size == f["bytes"]
                        for f in files
                    )
                ):
                    continue
                raise e.SafetyError("Refusing to overwrite local checkpoint: " + str(target))
            e.disk_guard(target, sum(f["bytes"] for f in files))
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".download-", dir=target.parent) as tmp_d:
                tmp = Path(tmp_d)
                for f in files:
                    rel_sub = f["path"][len(prefix) :]
                    dest_p = tmp / rel_sub
                    dest_p.parent.mkdir(parents=True, exist_ok=True)
                    obj_name = urllib.parse.quote(f"{snap_prefix}/{f['path']}", safe="")
                    url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}/o/{obj_name}?alt=media"
                    e.command(
                        [
                            "curl",
                            "-4",
                            "-sS",
                            "--fail",
                            "-H",
                            f"Authorization: Bearer {access_tok}",
                            "-o",
                            str(dest_p),
                            url,
                        ],
                        timeout=1800,
                    )
                    if not dest_p.is_file() or dest_p.stat().st_size != f["bytes"]:
                        raise e.SafetyError("Downloaded model file size mismatch: " + f["path"])
                    if "sha256" in f and e.sha256(dest_p) != f["sha256"]:
                        raise e.SafetyError("Downloaded model SHA-256 mismatch: " + f["path"])
                e.write_json(tmp / "GCS_DOWNLOAD.json", receipt)
                tmp.rename(target)
        print(
            json.dumps(
                dict(
                    campaign_complete=True,
                    gcs_dump_verified=True,
                    checkpoints=[str(ROOT / "checkpoints" / n) for n in e.FINAL_MODELS],
                    retained_dump=snapshot,
                    accrued_usd=ledger["accrued_usd"],
                ),
                indent=2,
            )
        )

    e.download_models = download_models_ipv4
    return e


def stage_inputs(e, args) -> None:
    u16_manifest = validate_u16_dataset(e, args.data_dir)
    if not (ROOT / "vendor_wheels").is_dir():
        raise e.SafetyError("vendor_wheels required for offline --no-address VM bootstrap")
    for ds_dir in (args.sft_dir, args.dpo_dir):
        if not all((Path(ds_dir) / f).is_file() for f in ("train.jsonl", "val.jsonl")):
            raise e.SafetyError(f"Missing train.jsonl/val.jsonl in {ds_dir}")
    if not Path(args.specs_path).is_file():
        raise e.SafetyError(f"Missing on-policy specs file: {args.specs_path}")
    for name in e.BASE_FILES:
        if not (Path(args.base_checkpoint) / name).is_file():
            raise e.SafetyError("Missing base checkpoint file: " + name)

    with e.ledger_lock(args.ledger):
        ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
        e.require_no_instances()
        e.claim_controller(ledger)
        e.write_json(args.ledger, ledger)

        existing_manifest = e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json", optional=True)
        refresh = getattr(args, "refresh_code", False)
        if existing_manifest and not refresh:
            raise e.SafetyError("Inputs already staged; pass --refresh-code or use a clean ledger")
        if refresh and existing_manifest is None:
            raise e.SafetyError("Cannot --refresh-code before initial stage-inputs")

        access_tok = e.command(["gcloud", "auth", "print-access-token"], timeout=60).stdout.strip()
        bucket_name = e.BUCKET.replace("gs://", "").strip("/")
        campaign_prefix = e.CAMPAIGN_GCS.replace(e.BUCKET + "/", "").strip("/")

        def upload_ipv4(local_path: Path, gcs_rel_object: str) -> None:
            import urllib.parse

            obj_name = f"{campaign_prefix}/inputs/{gcs_rel_object}"
            enc_name = urllib.parse.quote(obj_name, safe="")
            url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket_name}/o?uploadType=media&name={enc_name}"
            for attempt in range(3):
                res = e.command(
                    [
                        "curl",
                        "-4",
                        "-sS",
                        "--fail",
                        "-X",
                        "POST",
                        "-H",
                        f"Authorization: Bearer {access_tok}",
                        "-H",
                        "Content-Type: application/octet-stream",
                        "--data-binary",
                        f"@{local_path}",
                        url,
                    ],
                    timeout=900,
                    check=False,
                )
                if res.returncode == 0:
                    meta = json.loads(res.stdout)
                    if int(meta.get("size", -1)) == local_path.stat().st_size:
                        return
                time.sleep(2 * (attempt + 1))
            raise e.SafetyError(f"IPv4 upload failed for {gcs_rel_object}: {res.stderr}")

        if refresh:
            manifest = dict(existing_manifest)
            manifest["files"] = dict(manifest["files"])
            with tempfile.TemporaryDirectory(prefix="v3-code-") as tmp:
                code = Path(tmp) / "code.tar.gz"
                e.make_tar(
                    code,
                    [
                        (ROOT / "ganesh_core", "ganesh_core"),
                        (ROOT / "tests", "tests"),
                        (ROOT / "vendor_wheels", "vendor_wheels"),
                    ],
                )
                manifest["files"]["code.tar.gz"] = dict(bytes=code.stat().st_size, sha256=e.sha256(code))
                upload_ipv4(code, "code.tar.gz")
            manifest["trainer_sha256"] = e.sha256(ROOT / "ganesh_core/trainer.py")
            manifest["dpo_sha256"] = e.sha256(ROOT / "ganesh_core/dpo.py")
            e.upload_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json", manifest)
            if e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json") != manifest:
                raise e.SafetyError("Input manifest readback mismatch")
            ledger["inputs_manifest"] = manifest
            e.write_json(args.ledger, ledger)
            return

        prev_manifest = e.remote_json(PREV_BASE_INPUTS_GCS + "/inputs_manifest.json", optional=True) or {}
        prev_files = prev_manifest.get("files", {}) if isinstance(prev_manifest, dict) else {}

        upload_ipv4(Path(args.data_dir) / "manifest.json", "base_v3_2b/manifest.json")
        u16_items = list(u16_manifest["files"])
        done_u16 = 0

        def push_one_u16(item: dict) -> None:
            nonlocal done_u16
            rel_p = item["path"]
            upload_ipv4(Path(args.data_dir) / rel_p, f"base_v3_2b/{rel_p}")
            done_u16 += 1
            if done_u16 % 8 == 0 or done_u16 == len(u16_items):
                print(f"[stage-inputs] Uploaded {done_u16}/{len(u16_items)} .u16 shards via IPv4...", flush=True)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(push_one_u16, u16_items))

        manifest = dict(
            project=e.PROJECT,
            campaign=e.CAMPAIGN_GCS,
            milestone="v3_2b",
            files={},
            u16_manifest=u16_manifest,
            trainer_sha256=e.sha256(ROOT / "ganesh_core/trainer.py"),
            dpo_sha256=e.sha256(ROOT / "ganesh_core/dpo.py"),
        )

        with tempfile.TemporaryDirectory(prefix="v3-stage-upload-") as tmp_s:
            tmp = Path(tmp_s)
            code = tmp / "code.tar.gz"
            sft_tar = tmp / "sft_v3.tar.gz"
            dpo_tar = tmp / "dpo_v3_seed.tar.gz"
            e.make_tar(
                code,
                [
                    (ROOT / "ganesh_core", "ganesh_core"),
                    (ROOT / "tests", "tests"),
                    (ROOT / "vendor_wheels", "vendor_wheels"),
                ],
            )
            e.make_tar(sft_tar, [(args.sft_dir, "sft_v3")])
            e.make_tar(dpo_tar, [(args.dpo_dir, "dpo_v3_seed")])
            inputs = [
                ("code.tar.gz", code),
                ("sft_v3.tar.gz", sft_tar),
                ("dpo_v3_seed.tar.gz", dpo_tar),
                ("onpolicy_v3_specs.jsonl", Path(args.specs_path)),
            ]
            inputs.extend(("base_model/" + name, Path(args.base_checkpoint) / name) for name in e.BASE_FILES)
            for name, path in inputs:
                spec = dict(bytes=path.stat().st_size, sha256=e.sha256(path))
                manifest["files"][name] = spec
                if prev_files.get(name) == spec:
                    # Instant 0.5s server-side GCS copy of 1.35 GB pretrained-v2 safetensors!
                    e.gc(
                        "storage",
                        "cp",
                        f"{PREV_BASE_INPUTS_GCS}/{name}",
                        f"{e.CAMPAIGN_GCS}/inputs/{name}",
                        timeout=600,
                    )
                else:
                    print(f"[stage-inputs] Uploading {name} ({spec['bytes']/1e6:.1f} MB) via IPv4...", flush=True)
                    upload_ipv4(path, name)

        e.upload_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json", manifest)
        if e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json") != manifest:
            raise e.SafetyError("Input manifest readback mismatch")
        ledger["inputs_manifest"] = manifest
        e.write_json(args.ledger, ledger)
        e.upload_json(
            e.CAMPAIGN_GCS + "/telemetry/status.json",
            {
                "stage": "staged",
                "milestone": "v3_2b",
                "gpu_count": GPU_COUNT,
                "campaign_complete": False,
                "gcs_dump_verified": False,
            },
        )
        print(
            json.dumps(
                {
                    "staged": True,
                    "campaign": e.CAMPAIGN_GCS,
                    "train_tokens": u16_manifest["splits"]["train"]["tokens"],
                    "val_tokens": u16_manifest["splits"]["val"]["tokens"],
                    "u16_files": len(u16_manifest["files"]),
                    "trainer_blockers": e.trainer_blockers(),
                },
                indent=2,
            )
        )


def download_inputs(e, work: Path) -> None:
    manifest = e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json")
    e.write_json(work / "artifacts/manifests/inputs_manifest.json", manifest)
    data = work / "data"
    data.mkdir(parents=True, exist_ok=True)

    allowed = {
        "sft_v3.tar.gz",
        "dpo_v3_seed.tar.gz",
        "onpolicy_v3_specs.jsonl",
        *("base_model/" + n for n in e.BASE_FILES),
    }
    for name, spec in manifest["files"].items():
        if name == "code.tar.gz":
            continue
        if name not in allowed:
            raise e.SafetyError("Unexpected input file: " + name)
        if name.endswith(".tar.gz"):
            stem = name[:-7]
            marker = data / stem / ".staged.json"
            if marker.is_file() and e.read_json(marker) == spec:
                continue
            target = data / name
            e.disk_guard(data, spec["bytes"] * 2)
            e.gc("storage", "cp", f"{e.CAMPAIGN_GCS}/inputs/{name}", str(target), timeout=3600)
            if target.stat().st_size != spec["bytes"] or e.sha256(target) != spec["sha256"]:
                raise e.SafetyError("Input checksum mismatch: " + name)
            if (data / stem).exists():
                e.shutil.rmtree(data / stem)
            e.safe_extract(target, data)
            target.unlink()
            if not all((data / stem / f).is_file() for f in ("train.jsonl", "val.jsonl")):
                raise e.SafetyError("Missing train.jsonl/val.jsonl in " + stem)
            e.write_json(marker, spec)
        else:
            target = data / name
            if target.is_file() and target.stat().st_size == spec["bytes"] and e.sha256(target) == spec["sha256"]:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            e.disk_guard(data, spec["bytes"])
            e.gc("storage", "cp", f"{e.CAMPAIGN_GCS}/inputs/{name}", str(target), timeout=3600)
            if target.stat().st_size != spec["bytes"] or e.sha256(target) != spec["sha256"]:
                raise e.SafetyError("Checksum mismatch: " + name)

    # Pull all .u16 shards in parallel (8 threads) and verify every file's SHA-256 against u16_manifest
    u16_dir = data / "base_v3_2b"
    u16_manifest = manifest["u16_manifest"]
    ready_marker = u16_dir / ".u16_verified.json"
    if ready_marker.is_file() and e.read_json(ready_marker).get("files_count") == len(u16_manifest["files"]):
        return

    e.disk_guard(data, sum(item["bytes"] for item in u16_manifest["files"]) + 512 * (1024**2))
    for split in ("train", "val"):
        (u16_dir / split).mkdir(parents=True, exist_ok=True)
    e.write_json(u16_dir / "manifest.json", u16_manifest)

    def pull_u16(item: dict) -> None:
        rel_p = item["path"]
        dest = u16_dir / rel_p
        if dest.is_file() and dest.stat().st_size == item["bytes"] and e.sha256(dest) == item["sha256"]:
            return
        e.gc("storage", "cp", f"{e.CAMPAIGN_GCS}/inputs/base_v3_2b/{rel_p}", str(dest), timeout=1800)
        if dest.stat().st_size != item["bytes"] or e.sha256(dest) != item["sha256"]:
            raise e.SafetyError(f"Downloaded .u16 shard SHA-256 mismatch: {rel_p}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(pull_u16, u16_manifest["files"]))

    validate_u16_dataset(e, u16_dir)
    e.write_json(ready_marker, {"files_count": len(u16_manifest["files"])})


def self_test() -> int:
    import unittest
    from unittest.mock import patch

    class A100V3M1CampaignTests(unittest.TestCase):
        def test_dry_run_flags_isolation_and_zone_ordering(self) -> None:
            from ganesh_core import l4_campaign

            orig_gcs = l4_campaign.CAMPAIGN_GCS
            e = runtime()
            self.assertEqual(e.CAMPAIGN_GCS, "gs://forge-ownbase-a100-20261110/ganesh-base-a100-v3-2b")
            self.assertEqual(e.FINAL_MODELS, FINAL_MODELS)
            self.assertEqual(e.trainer_blockers(), [])
            # Verify full $33.25 buffered budget ceiling is available (~5.93h at $5.60/hr)
            fresh = e.new_ledger()
            self.assertGreaterEqual(e.budget_seconds(fresh), 21000)
            fresh["accrued_usd"] = HARD_CAP_USD - 0.10
            with self.assertRaises(e.SafetyError):
                e.budget_seconds(fresh)

            # Verify Worker(args) instantiates cleanly with vm-worker Namespace
            wk_inst = e.Worker(
                argparse.Namespace(run_id="ganesh-l4-a100-test", zone="us-central1-f", max_seconds=3600)
            )
            self.assertEqual(wk_inst.run_id, "ganesh-l4-a100-test")
            self.assertEqual(wk_inst.max_seconds, 3600)

            script = e.startup_script("ganesh-l4-a100-test", "us-central1-a", WINDOW_SECONDS, "a" * 64)
            proc = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("ganesh_core.a100_v3_m1_campaign vm-worker", script)
            self.assertIn('"gpu_count": 4', script)

            c_argv = e.create_argv("ganesh-l4-a100-test", "us-central1-a", WINDOW_SECONDS, "/tmp/startup.sh")
            for req in ("--machine-type=a2-highgpu-4g", "--provisioning-model=SPOT", "--no-address", "--boot-disk-size=250GB"):
                self.assertIn(req, c_argv)

            # Verify pretrain DDP argv passes isolate_pretrain_docs and milestone_steps=3900
            m_argv = trainer_argv(midtrain_spec(), Path("/tmp/wk"), seconds=20000)
            self.assertIn("--nproc_per_node=4", m_argv)
            self.assertIn("--isolate-pretrain-docs", m_argv)
            self.assertEqual(m_argv[m_argv.index("--milestone-steps") + 1], "3900")
            s_argv = trainer_argv(dict(name="sft", max_steps=600), Path("/tmp/wk"), seconds=20000)
            self.assertIn("--pack-sft", s_argv)

            with tempfile.TemporaryDirectory() as tmp:
                tmp_ledger = str(Path(tmp) / "ledger.json")
                with patch("subprocess.Popen", side_effect=AssertionError("No subprocess in dry-run")), contextlib.redirect_stdout(
                    io.StringIO()
                ) as out:
                    self.assertEqual(main(["launch", "--dry-run", "--ledger", tmp_ledger]), 0)
                self.assertIn("a2-highgpu-4g", out.getvalue())
                self.assertIn("Local M4 Mac", out.getvalue())

            with patch("subprocess.Popen", side_effect=AssertionError("No subprocess without approval")), contextlib.redirect_stderr(
                io.StringIO()
            ):
                self.assertEqual(main(["launch"]), 1)
                self.assertEqual(main(["stage-inputs"]), 1)

            self.assertEqual(l4_campaign.CAMPAIGN_GCS, orig_gcs)

    res = unittest.TextTestRunner(verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(A100V3M1CampaignTests)
    )
    if not res.wasSuccessful():
        return 1
    print("A100_V3_M1_CAMPAIGN_SELFTEST_OK")
    return 0


def main(argv=None) -> int:
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if raw_argv == ["--self-test"]:
        return self_test()

    e = runtime()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("stage-inputs")
    st.add_argument("--data-dir", type=Path, default=ROOT / "datasets/base_v3_2b")
    st.add_argument("--sft-dir", type=Path, default=ROOT / "datasets/sft_v3")
    st.add_argument("--dpo-dir", type=Path, default=ROOT / "datasets/dpo_v3_seed")
    st.add_argument("--specs-path", type=Path, default=ROOT / "datasets/onpolicy_v3_specs.jsonl")
    st.add_argument("--base-checkpoint", type=Path, default=ROOT / "checkpoints/ganesh-base-360m-pretrained-v2")
    st.add_argument("--ledger", type=Path, default=e.LEDGER)
    st.add_argument("--refresh-code", action="store_true")
    st.add_argument("--approve-paid-gcp", action="store_true")

    lp = sub.add_parser("launch")
    lp.add_argument("--dry-run", action="store_true")
    lp.add_argument("--ledger", type=Path, default=e.LEDGER)
    lp.add_argument("--approve-paid-gcp", action="store_true")

    wp = sub.add_parser("watchdog")
    wp.add_argument("--once", action="store_true")
    wp.add_argument("--interval", type=int, default=60)
    wp.add_argument("--output-dir", type=Path, default=ROOT / "checkpoints")
    wp.add_argument("--ledger", type=Path, default=e.LEDGER)
    wp.add_argument("--approve-paid-gcp", action="store_true")
    wp.set_defaults(dry_run=False)

    vp = sub.add_parser("vm-worker")
    vp.add_argument("--run-id", required=True)
    vp.add_argument("--zone", required=True)
    vp.add_argument("--max-seconds", type=int, required=True)
    vp.add_argument("--work-dir", type=Path, default=e.WORK_DIR)
    vp.add_argument("--approve-paid-gcp", action="store_true")

    for name in ("pause", "resume", "reconcile"):
        cp = sub.add_parser(name)
        cp.add_argument("--ledger", type=Path, default=e.LEDGER)
        cp.add_argument("--approve-paid-gcp", action="store_true")

    args = parser.parse_args(raw_argv)
    try:
        if args.cmd != "launch" or not args.dry_run:
            if not getattr(args, "approve_paid_gcp", False):
                raise e.SafetyError(f"{args.cmd} requires explicit --approve-paid-gcp")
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
                    if "No 4x A100-40GB Spot capacity" in str(exc) and not args.once:
                        print(f"[watchdog] All zones busy; sleeping 300s at $0.00 before retry...", flush=True)
                        time.sleep(300)
                        continue
                    raise
                if args.once:
                    break
                time.sleep(max(15, args.interval))
        elif args.cmd == "vm-worker":
            e.WORK_DIR = args.work_dir
            e.Worker(args).run()
        elif args.cmd == "pause":
            e.set_paused(args.ledger, True)
        elif args.cmd == "resume":
            e.set_paused(args.ledger, False)
        elif args.cmd == "reconcile":
            with e.ledger_lock(args.ledger):
                ledger = e.validate_ledger(e.read_json(args.ledger))
                e.claim_controller(ledger)
                e.reconcile(ledger, e.live_instances())
                e.write_json(args.ledger, ledger)
                print(json.dumps(ledger, indent=2))
        return 0
    except e.SafetyError as exc:
        print(f"SAFETY STOP: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
