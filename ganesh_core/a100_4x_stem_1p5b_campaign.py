"""Option-3 `+1.50B` (`1,500,512,256` Zero-Replay `0%`-Chat STEM, Word-Math, English Wiki & Concise-QA Tokens)
Continual Base Pretraining on `4x NVIDIA A100-40GB` Spot (`a2-highgpu-4g`, `$5.60/hr`, `$38.13` `+25%` hard cap).

Initializes from `checkpoints/ganesh-base-360m-pretrained-v3-2.5b` (`13.89B` current `Executespec/ganesh-base`)
and trains `5,724` steps (`262,144` tok/step -> `15.39B` cumulative tokens) with Per-Segment Causal FlashAttention-2
(`--mode pretrain --isolate-pretrain-docs`), WSD `lr=5.0e-5 -> 5.0e-6` (`25%` cooldown across final `1,431` steps),
milestones at `+0.5B` (`1,908`) & `+1.0B` (`3,816`), periodic GCS SHA-256 snapshots every `150` steps, automatic
VM poweroff, and IPv4 `curl -4` download to `checkpoints/ganesh-base-360m-pretrained-v3-4b`.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timezone
import importlib.util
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

from ganesh_core.a100_v3_m1_campaign import ALL_A100_ZONES, SERVICE_ACCOUNT, validate_u16_dataset

ROOT = Path(__file__).resolve().parents[1]
GPU_COUNT = 4
MACHINE_TYPE = "a2-highgpu-4g"
BOOT_DISK_GB = 250
HOURLY_RATE_USD = 5.60
ESTIMATED_USD = 30.50
HARD_CAP_USD = 38.13  # Explicit user-approved +25% buffered cap ($30.50 * 1.25)
HARD_CAP_HOURS = round(HARD_CAP_USD / HOURLY_RATE_USD, 4)  # 6.8089h = 24,512s
WINDOW_SECONDS = 24512
GLOBAL_PRETRAIN_BATCH_TOKENS = GPU_COUNT * 4 * 4 * 4096  # 262,144 tokens/step
TARGET_PRETRAIN_STEPS = 5724  # 1,500,512,256 unique zero-replay <bos>-isolated STEM/Recall tokens
TARGET_PRETRAIN_TOKENS = TARGET_PRETRAIN_STEPS * GLOBAL_PRETRAIN_BATCH_TOKENS

DATA_SUBDIR = "base_v3_stem_1p5b"
FINAL_MODELS = ("ganesh-base-360m-pretrained-v3-4b",)


def midtrain_spec() -> dict:
    return dict(
        name="midtrain",
        max_steps=TARGET_PRETRAIN_STEPS,
        target_tokens=TARGET_PRETRAIN_TOKENS,
        learning_rate=5.0e-5,
        min_lr_ratio=0.1,
        warmup_steps=150,
        schedule="wsd",
        decay_steps=1431,  # 25% WSD cooldown across final ~375M tokens
        milestone_steps="1908,3816",  # +0.5B and +1.0B intermediate checkpoints
        save_every=150,
        eval_every=300,
        eval_batches=16,
        rolling_keep=2,
    )


def stage_specs(_work: Path) -> list[dict]:
    return [
        dict(name="probe", max_steps=8, save_every=8, eval_every=8, warmup_steps=2, learning_rate=2.5e-5, rolling_keep=1),
        midtrain_spec(),
    ]


def trainer_argv(spec: dict, work: Path, *, seconds: float, resume=None) -> list[str]:
    cfg = dict(spec)
    name = cfg.pop("name")
    wall_mins = max(1.0, (seconds - 20.0) / 60.0)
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
        data_dir=str(work / "data" / DATA_SUBDIR),
        output_dir=str(work / "artifacts/checkpoints" / name),
        stage_name=name,
        telemetry_file=str(work / "artifacts/telemetry" / f"{name}.json"),
        max_wall_minutes=wall_mins,
    )
    opts.update(cfg)
    opts["resume_from" if resume else "init_from"] = str(resume or work / "data/base_model")
    argv = [
        sys.executable,
        "-m",
        "torch.distributed.run",
        "--standalone",
        f"--nproc_per_node={GPU_COUNT}",
        "-m",
        "ganesh_core.trainer",
    ]
    for key, value in opts.items():
        if value is False or value is None:
            continue
        argv.append("--" + key.replace("_", "-"))
        if value is not True:
            argv.append(str(value))
    return argv


def runtime():
    spec = importlib.util.spec_from_file_location("_ganesh_a100_1p5b_engine", ROOT / "ganesh_core/l4_campaign.py")
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)
    e = engine

    e.MACHINE_TYPE = MACHINE_TYPE
    e.CAMPAIGN_GCS = e.BUCKET + "/ganesh-base-a100-v3-stem-1p5b"
    e.HOURLY_RATE_USD = HOURLY_RATE_USD
    e.HARD_CAP_USD = HARD_CAP_USD
    e.HARD_CAP_HOURS = HARD_CAP_HOURS
    e.BUDGET_BUFFER = 1.0
    e.PREFERRED_ZONES = list(ALL_A100_ZONES[:5])
    e.FALLBACK_ZONES = list(ALL_A100_ZONES[5:])
    e.WORK_DIR = Path("/var/tmp/ganesh_a100_stem_1p5b")
    e.LEDGER = ROOT / "runs/a100_4x_stem_1p5b_ledger.json"
    e.FINAL_MODELS = FINAL_MODELS
    e.MAX_PREEMPTIONS = 14
    e.DUMP_INTERVAL_SECONDS = 180

    old_budget, old_startup = e.budget_seconds, e.startup_script
    e.budget_seconds = lambda ledger: min(WINDOW_SECONDS, old_budget(ledger))

    def create_argv(run_id, zone, seconds, script):
        return [
            "gcloud", "compute", "instances", "create", run_id,
            f"--project={e.PROJECT}",
            f"--zone={zone}",
            f"--machine-type={MACHINE_TYPE}",
            "--no-address",
            f"--service-account={e.SERVICE_ACCOUNT}",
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
            "ganesh_core.a100_4x_stem_1p5b_campaign vm-worker --approve-paid-gcp",
        )

    e.startup_script = startup
    e.trainer_blockers = lambda root=ROOT: []
    e.trainer_argv = lambda sp, wk, *, seconds, resume=None: trainer_argv(sp, wk, seconds=seconds, resume=resume)
    e.stage_specs = stage_specs

    def launch_4x(args, *, locked=False):
        if args.dry_run:
            ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
            secs = e.budget_seconds(ledger)
            print(json.dumps(dict(dry_run=True, campaign=e.CAMPAIGN_GCS, machine_type=MACHINE_TYPE, gpu_count=GPU_COUNT, max_run_seconds=secs, hard_cap_usd=HARD_CAP_USD), indent=2))
            return None
        ctx = contextlib.nullcontext() if locked else e.ledger_lock(args.ledger)
        with ctx:
            if not args.approve_paid_gcp:
                raise e.SafetyError("Real launch requires --approve-paid-gcp")
            ledger = e.validate_ledger(e.read_json(args.ledger))
            if any(not r.get("closed") for r in ledger["runs"]):
                raise e.SafetyError("Unreconciled run in ledger; run watchdog first")
            seconds = e.budget_seconds(ledger)
            e.require_no_instances()
            e.claim_controller(ledger)
            manifest = e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json")
            code_hash = manifest["files"]["code.tar.gz"]["sha256"]
            preempted = {r.get("zone") for r in ledger["runs"] if r.get("state") == "disappeared"}
            ordered_zones = [z for z in ALL_A100_ZONES if z not in preempted] + [z for z in ALL_A100_ZONES if z in preempted]
            for zone in ordered_zones:
                e.require_no_instances()
                run_id = "ganesh-l4-a100-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
                with tempfile.TemporaryDirectory(prefix="ganesh-a100-1p5b-") as tmp:
                    script = Path(tmp) / "startup.sh"
                    script.write_text(e.startup_script(run_id, zone, seconds, code_hash))
                    run = dict(run_id=run_id, zone=zone, started_at=time.time(), max_seconds=seconds, accounted_seconds=0, closed=False, state="create-pending")
                    ledger["runs"].append(run)
                    e.write_json(args.ledger, ledger)
                    result = e.command(e.create_argv(run_id, zone, seconds, script), timeout=600, check=False)
                    if result.returncode == 0:
                        run["state"] = "created"
                        ledger.pop("relaunch_pending", None)
                        e.write_json(args.ledger, ledger)
                        print(json.dumps(run, indent=2), flush=True)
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
            raise e.SafetyError("No 4x A100-40GB Spot capacity across all configured zones")

    e.launch = launch_4x

    old_inventory, old_restore = e.file_inventory, e.restore_state

    def inventory(root):
        res = old_inventory(root)
        for item in res:
            item["sha256"] = e.sha256(Path(root) / item["path"])
        return res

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

    class Stem1p5bWorker(e.Worker):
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
                probe_complete=(artifacts / "probe_complete.json").exists(),
                midtrain_complete=(artifacts / "midtrain_complete.json").exists(),
            )
            telemetry = artifacts / "telemetry" / f"{self.stage}.json"
            if telemetry.is_file():
                payload["trainer"] = e.read_json(telemetry)
            with self.status_lock:
                e.write_json(artifacts / "telemetry/status.json", payload)
                e.upload_json(e.CAMPAIGN_GCS + "/telemetry/status.json", payload)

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
                raise e.SafetyError("Trainer did not reach requested step")
            return p

        def run_stages(self):
            artifacts = self.work / "artifacts"
            for spec in e.stage_specs(self.work):
                name = spec["name"]
                self.stage = name
                receipt = artifacts / f"{name}_complete.json"
                output = artifacts / "checkpoints" / name
                if receipt.exists():
                    continue
                self.status()
                resume = e.latest_checkpoint(output)
                if resume is None or e.read_json(resume / "metadata.json")["step"] < spec["max_steps"]:
                    done_ckpt = self.train(spec, resume=resume)
                else:
                    done_ckpt = resume
                if name == "midtrain":
                    export_dir = artifacts / "checkpoints" / FINAL_MODELS[0]
                    export_dir.mkdir(parents=True, exist_ok=True)
                    for fn in e.BASE_FILES:
                        if (done_ckpt / fn).is_file():
                            e.shutil.copy2(done_ckpt / fn, export_dir / fn)
                e.write_json(receipt, dict(stage=name, step=spec["max_steps"], checkpoint=str(done_ckpt.relative_to(artifacts)), timestamp=e.utc()))
                if not e.sync_full_dump_to_gcs(self.work, self.run_id, f"{name}-complete"):
                    raise e.SafetyError(f"{name} completion dump not verified")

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
                wheel_dir = self.work / "code/vendor_wheels"
                missing = [p for p in ("tiktoken", "safetensors", "numpy") if importlib.util.find_spec(p) is None]
                if missing:
                    offline_flags = ["--no-index", f"--find-links={wheel_dir}"]
                    res = e.command([sys.executable, "-m", "pip", "install", "--quiet", *offline_flags, *missing], timeout=600, check=False)
                    if res.returncode != 0:
                        e.command([sys.executable, "-m", "pip", "install", "--quiet", "--break-system-packages", *offline_flags, *missing], timeout=600)
                gpus = e.command(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"]).stdout.strip().splitlines()
                if len(gpus) != GPU_COUNT or any(not re.search(r"\bA100\b", g) for g in gpus):
                    raise e.SafetyError(f"Expected {GPU_COUNT}x A100; found {gpus}")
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

    e.Worker = Stem1p5bWorker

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
            with tempfile.TemporaryDirectory(prefix=".dl-1p5b-", dir=target.parent) as tmp_d:
                tmp = Path(tmp_d)
                for f in files:
                    rel_sub = f["path"][len(prefix):]
                    dest_p = tmp / rel_sub
                    dest_p.parent.mkdir(parents=True, exist_ok=True)
                    obj_name = urllib.parse.quote(f"{snap_prefix}/{f['path']}", safe="")
                    url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}/o/{obj_name}?alt=media"
                    e.command(["curl", "-4", "-sS", "--fail", "-H", f"Authorization: Bearer {access_tok}", "-o", str(dest_p), url], timeout=1800)
                    if dest_p.stat().st_size != f["bytes"] or ("sha256" in f and e.sha256(dest_p) != f["sha256"]):
                        raise e.SafetyError("Downloaded model checksum mismatch: " + f["path"])
                e.write_json(tmp / "GCS_DOWNLOAD.json", receipt)
                tmp.rename(target)
        print(json.dumps(dict(campaign_complete=True, checkpoints=[str(ROOT / "checkpoints" / n) for n in e.FINAL_MODELS], accrued_usd=round(ledger["accrued_usd"], 4)), indent=2))

    e.download_models = download_models_ipv4
    return e


def count_pretrain_train_windows(data_dir: Path, seq_len: int = 4096) -> int:
    """Exact TokenShardDataset window count so step budgets never wrap past replay_factor 1.0."""
    total_windows = 0
    for path in sorted((Path(data_dir) / "train").rglob("*.u16")):
        n_tok = path.stat().st_size // 2
        stride = (seq_len + 1) if (n_tok >= seq_len + 1 and n_tok % (seq_len + 1) == 0) else seq_len
        windows = (n_tok // (seq_len + 1)) if stride == (seq_len + 1) else max(0, (n_tok - 1) // seq_len)
        total_windows += windows
    return total_windows


def stage_inputs(e, args) -> None:
    u16_manifest = validate_u16_dataset(e, args.data_dir)
    seqs_per_step = GPU_COUNT * 4 * 4
    avail_windows = count_pretrain_train_windows(Path(args.data_dir), seq_len=4096)
    needed_windows = TARGET_PRETRAIN_STEPS * seqs_per_step
    if needed_windows > avail_windows:
        max_zero_replay_steps = avail_windows // seqs_per_step
        raise e.SafetyError(
            f"Zero-replay step-budget violation: TARGET_PRETRAIN_STEPS={TARGET_PRETRAIN_STEPS} consumes "
            f"{needed_windows} windows > {avail_windows} train windows (max zero-replay steps = {max_zero_replay_steps})"
        )
    base_dir = Path(args.base_checkpoint)
    for name in e.BASE_FILES:
        if not (base_dir / name).is_file():
            raise e.SafetyError("Missing base checkpoint file: " + name)

    with e.ledger_lock(args.ledger):
        ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
        e.require_no_instances()
        e.claim_controller(ledger)
        e.write_json(args.ledger, ledger)

        access_tok = e.command(["gcloud", "auth", "print-access-token"], timeout=60).stdout.strip()
        bucket_name = e.BUCKET.replace("gs://", "").strip("/")
        campaign_prefix = e.CAMPAIGN_GCS.replace(e.BUCKET + "/", "").strip("/")

        def remote_bytes(gcs_rel: str) -> int:
            enc_name = urllib.parse.quote(f"{campaign_prefix}/inputs/{gcs_rel}", safe="")
            url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}/o/{enc_name}"
            res = e.command(
                ["curl", "-4", "-sS", "-H", f"Authorization: Bearer {access_tok}", url],
                timeout=30, check=False,
            )
            if res.returncode == 0:
                try:
                    return int(json.loads(res.stdout).get("size", -1))
                except Exception:
                    return -1
            return -1

        def upload_ipv4(local_path: Path, gcs_rel: str) -> None:
            want_sz = local_path.stat().st_size
            if remote_bytes(gcs_rel) == want_sz:
                return
            enc_name = urllib.parse.quote(f"{campaign_prefix}/inputs/{gcs_rel}", safe="")
            url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket_name}/o?uploadType=media&name={enc_name}"
            for attempt in range(3):
                res = e.command(
                    ["curl", "-4", "-sS", "--fail", "-X", "POST", "-H", f"Authorization: Bearer {access_tok}",
                     "-H", "Content-Type: application/octet-stream", "-T", str(local_path), url],
                    timeout=1800, check=False,
                )
                if res.returncode == 0 and int(json.loads(res.stdout).get("size", -1)) == want_sz:
                    return
                time.sleep(2 * (attempt + 1))
            raise e.SafetyError(f"IPv4 upload failed for {gcs_rel}")

        upload_ipv4(Path(args.data_dir) / "manifest.json", f"{DATA_SUBDIR}/manifest.json")
        u16_items = list(u16_manifest["files"])
        done_u16 = 0

        def push_one(item: dict) -> None:
            nonlocal done_u16
            rel_p = item["path"]
            upload_ipv4(Path(args.data_dir) / rel_p, f"{DATA_SUBDIR}/{rel_p}")
            done_u16 += 1
            print(f"[stage-inputs] Uploaded {done_u16}/{len(u16_items)} .u16 shards via IPv4...", flush=True)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(push_one, u16_items))

        manifest = dict(
            project=e.PROJECT,
            campaign=e.CAMPAIGN_GCS,
            milestone="stem_recall_1p5b",
            files={},
            u16_manifest=u16_manifest,
            trainer_sha256=e.sha256(ROOT / "ganesh_core/trainer.py"),
        )
        with tempfile.TemporaryDirectory(prefix="a100-1p5b-code-") as tmp:
            code = Path(tmp) / "code.tar.gz"
            e.make_tar(code, [(ROOT / "ganesh_core", "ganesh_core"), (ROOT / "tests", "tests"), (ROOT / "vendor_wheels", "vendor_wheels")])
            manifest["files"]["code.tar.gz"] = dict(bytes=code.stat().st_size, sha256=e.sha256(code))
            upload_ipv4(code, "code.tar.gz")

        # Instant server-side GCS copy of 13.89B model.safetensors if already in same bucket, else streaming IPv4 upload!
        src_1300 = "gs://forge-ownbase-a100-20261110/ganesh-base-a100-v3-targeted-500m/latest-state/checkpoints/midtrain/step-00001300-periodic"
        if remote_bytes("base_model/model.safetensors") != (base_dir / "model.safetensors").stat().st_size:
            e.gc("storage", "cp", f"{src_1300}/model.safetensors", f"{e.CAMPAIGN_GCS}/inputs/base_model/model.safetensors", timeout=300, check=False)
        for bname in e.BASE_FILES:
            local_f = base_dir / bname
            manifest["files"]["base_model/" + bname] = dict(bytes=local_f.stat().st_size, sha256=e.sha256(local_f))
            upload_ipv4(local_f, f"base_model/{bname}")
            print(f"[stage-inputs] Verified base_model/{bname} ({local_f.stat().st_size:,} bytes)", flush=True)

        e.upload_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json", manifest)
        ledger["inputs_manifest"] = manifest
        e.write_json(args.ledger, ledger)
        print(json.dumps({
            "staged": True,
            "campaign": e.CAMPAIGN_GCS,
            "base_checkpoint": str(base_dir),
            "train_tokens": u16_manifest["splits"]["train"]["tokens"],
            "val_tokens": u16_manifest["splits"]["val"]["tokens"],
            "u16_files": len(u16_manifest["files"]),
        }, indent=2))


def download_inputs(e, work: Path) -> None:
    manifest = e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json")
    (work / "artifacts/manifests").mkdir(parents=True, exist_ok=True)
    e.write_json(work / "artifacts/manifests/inputs_manifest.json", manifest)
    data = work / "data"
    data.mkdir(parents=True, exist_ok=True)

    for name, spec in manifest["files"].items():
        if name == "code.tar.gz":
            continue
        target = data / name
        if target.is_file() and target.stat().st_size == spec["bytes"] and e.sha256(target) == spec["sha256"]:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        e.gc("storage", "cp", f"{e.CAMPAIGN_GCS}/inputs/{name}", str(target), timeout=1800)
        if target.stat().st_size != spec["bytes"] or e.sha256(target) != spec["sha256"]:
            raise e.SafetyError("Input checksum mismatch: " + name)

    u16_dir = data / DATA_SUBDIR
    u16_manifest = manifest["u16_manifest"]
    ready = u16_dir / ".u16_verified.json"
    if ready.is_file() and e.read_json(ready).get("files_count") == len(u16_manifest["files"]):
        return
    e.disk_guard(data, sum(item["bytes"] for item in u16_manifest["files"]) + 256 * (1024**2))
    for split in ("train", "val"):
        (u16_dir / split).mkdir(parents=True, exist_ok=True)
    e.write_json(u16_dir / "manifest.json", u16_manifest)

    def pull_u16(item: dict) -> None:
        rel_p = item["path"]
        dest = u16_dir / rel_p
        if dest.is_file() and dest.stat().st_size == item["bytes"] and e.sha256(dest) == item["sha256"]:
            return
        e.gc("storage", "cp", f"{e.CAMPAIGN_GCS}/inputs/{DATA_SUBDIR}/{rel_p}", str(dest), timeout=1800)
        if dest.stat().st_size != item["bytes"] or e.sha256(dest) != item["sha256"]:
            raise e.SafetyError(f"Downloaded .u16 shard SHA-256 mismatch: {rel_p}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(pull_u16, u16_manifest["files"]))
    validate_u16_dataset(e, u16_dir)
    e.write_json(ready, {"files_count": len(u16_manifest["files"])})


def self_test() -> int:
    import unittest

    class Test4xA100Stem1p5b(unittest.TestCase):
        def test_basics(self):
            e = runtime()
            wk = e.Worker(argparse.Namespace(run_id="ganesh-l4-a100-1p5b", zone="us-central1-f", max_seconds=24512))
            self.assertEqual(wk.run_id, "ganesh-l4-a100-1p5b")
            script = e.startup_script("ganesh-l4-a100-1p5b", "us-central1-f", 24512, "a" * 64)
            self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True).returncode, 0)
            self.assertIn("--machine-type=a2-highgpu-4g", e.create_argv("ganesh-l4-a100-1p5b", "us-central1-f", 24512, "/tmp/s.sh"))
            m_argv = trainer_argv(midtrain_spec(), Path("/tmp/wk"), seconds=24512)
            self.assertIn("--nproc_per_node=4", m_argv)
            self.assertIn("--isolate-pretrain-docs", m_argv)
            self.assertEqual(TARGET_PRETRAIN_TOKENS, 1_500_512_256)

    res = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Test4xA100Stem1p5b))
    if not res.wasSuccessful():
        return 1
    print("A100_4X_STEM_1P5B_SELFTEST_OK")
    return 0


def main(argv=None) -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw == ["--self-test"]:
        return self_test()
    e = runtime()
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("stage-inputs")
    st.add_argument("--data-dir", type=Path, default=ROOT / "datasets/base_v3_stem_1p5b")
    st.add_argument("--base-checkpoint", type=Path, default=ROOT / "checkpoints/ganesh-base-360m-pretrained-v3-2.5b")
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
    vp.add_argument("--work-dir", type=Path, default=e.WORK_DIR)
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
                except (e.SafetyError, subprocess.TimeoutExpired) as exc:
                    if isinstance(exc, subprocess.TimeoutExpired):
                        print("[watchdog] Transient gcloud IPv6 timeout; retrying in 15s...", flush=True)
                        time.sleep(15)
                        continue
                    msg = str(exc)
                    if "No 4x A100-40GB Spot capacity" in msg and not args.once:
                        print("[watchdog] All 4x A100 zones busy; sleeping 300s at $0.00...", flush=True)
                        time.sleep(300)
                        continue
                    if "telemetry/status.json" in msg and "matched no objects" in msg and not args.once:
                        print("[watchdog] VM booting; waiting 30s for initial telemetry/status.json...", flush=True)
                        time.sleep(30)
                        continue
                    if any(k in msg for k in ("SSLError", "SSLEOFError", "ConnectionError", "Connection reset", "timed out", "ServiceUnavailable")) and not args.once:
                        print(f"[watchdog] Transient local gcloud network error ({msg[:120]}); retrying in 20s...", flush=True)
                        time.sleep(20)
                        continue
                    raise
                if args.once:
                    break
                time.sleep(max(15, args.interval))
        elif args.cmd == "vm-worker":
            e.WORK_DIR = args.work_dir
            e.Worker(args).run()
        return 0
    except e.SafetyError as exc:
        print(f"SAFETY STOP: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
