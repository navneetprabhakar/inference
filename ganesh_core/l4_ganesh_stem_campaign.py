"""Single-GPU `1x NVIDIA L4` Spot (`g2-standard-4`, `$0.28/hr`, `$0.70` `+25%` hard cap) Tool-Integrated
Reasoning (TIR) SFT Campaign for `ganesh-stem` (`360.8M` Strict Parameter Lock).

Initializes from the locked `15.39B` `ganesh-base` checkpoint and trains exact `1.0x`-epoch packed `<|bos|>`-isolated
SFT (`--mode sft --pack-sft --seq-len 4096 --batch-size 2 --grad-accum-steps 8`, `65,536` packed tok/step, cosine
`lr=2.0e-5 -> 2.0e-6`) on `datasets/sft_ganesh_stem_v1` (`~60M` Python-verified TIR + conceptual abstention tokens).
Includes SHA-256 GCS checkpoints every `150` steps, automatic Spot preemption resume, `sudo poweroff` on completion,
and IPv4 `curl -4 --http1.1` download to `checkpoints/ganesh-stem-360m-sft-v1`.
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import importlib.util
import json
import math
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

ROOT = Path(__file__).resolve().parents[1]
GPU_COUNT = 1
MACHINE_TYPE = "g2-standard-4"
BOOT_DISK_GB = 150
HOURLY_RATE_USD = 0.28
ESTIMATED_USD = 0.56
HARD_CAP_USD = 0.70  # Explicit user-approved +25% buffered cap ($0.56 * 1.25)
HARD_CAP_HOURS = round(HARD_CAP_USD / HOURLY_RATE_USD, 4)  # 2.50h = 9,000s
WINDOW_SECONDS = 9000
BATCH_SIZE = 2
GRAD_ACCUM_STEPS = 8
SEQ_LEN = 4096
PACKS_PER_STEP = BATCH_SIZE * GRAD_ACCUM_STEPS  # 16 packed 4096-token windows = 65,536 tokens/step
DEFAULT_SFT_STEPS = 960

DATA_SUBDIR = "sft_ganesh_stem_v1"
FINAL_MODELS = ("ganesh-stem-360m-sft-v1",)


def _resolve_target_steps(work: Path) -> int:
    manifest_p = work / "artifacts/manifests/inputs_manifest.json"
    if manifest_p.is_file():
        obj = json.loads(manifest_p.read_text(encoding="utf-8"))
        steps = int(obj.get("target_sft_steps", 0))
        if steps > 0:
            return steps
    return DEFAULT_SFT_STEPS


def sft_spec(max_steps: int = DEFAULT_SFT_STEPS) -> dict:
    warmup = max(25, min(60, int(round(max_steps * 0.05))))
    return dict(
        name="stem_sft",
        max_steps=max_steps,
        learning_rate=2.0e-5,
        min_lr_ratio=0.1,
        warmup_steps=warmup,
        schedule="cosine",
        save_every=150,
        eval_every=150,
        eval_batches=16,
        rolling_keep=2,
    )


def stage_specs(work: Path) -> list[dict]:
    steps = _resolve_target_steps(work)
    return [
        dict(
            name="probe",
            max_steps=6,
            save_every=6,
            eval_every=6,
            eval_batches=4,
            warmup_steps=2,
            schedule="cosine",
            learning_rate=1.0e-5,
            rolling_keep=1,
        ),
        sft_spec(steps),
    ]


def trainer_argv(spec: dict, work: Path, *, seconds: float, resume=None) -> list[str]:
    cfg = dict(spec)
    name = cfg.pop("name")
    wall_mins = max(1.0, (seconds - 20.0) / 60.0)
    opts = dict(
        mode="sft",
        pack_sft=True,
        device="cuda",
        dtype="bf16",
        seq_len=SEQ_LEN,
        batch_size=BATCH_SIZE,
        grad_accum_steps=GRAD_ACCUM_STEPS,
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
    argv = [sys.executable, "-m", "ganesh_core.trainer"]
    for key, value in opts.items():
        if value is False or value is None:
            continue
        argv.append("--" + key.replace("_", "-"))
        if value is not True:
            argv.append(str(value))
    return argv


def runtime():
    spec = importlib.util.spec_from_file_location("_ganesh_l4_stem_engine", ROOT / "ganesh_core/l4_campaign.py")
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)
    e = engine

    e.MACHINE_TYPE = MACHINE_TYPE
    e.CAMPAIGN_GCS = e.BUCKET + "/ganesh-stem-l4-sft-v1"
    e.HOURLY_RATE_USD = HOURLY_RATE_USD
    e.HARD_CAP_USD = HARD_CAP_USD
    e.HARD_CAP_HOURS = HARD_CAP_HOURS
    e.BUDGET_BUFFER = 1.0
    e.WORK_DIR = Path("/var/tmp/ganesh_l4_stem_sft")
    e.LEDGER = ROOT / "runs/l4_ganesh_stem_sft_ledger.json"
    e.FINAL_MODELS = FINAL_MODELS
    e.MAX_PREEMPTIONS = 8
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
        return script.replace(
            "ganesh_core.l4_campaign vm-worker",
            "ganesh_core.l4_ganesh_stem_campaign vm-worker --approve-paid-gcp",
        )

    e.startup_script = startup
    e.trainer_blockers = lambda root=ROOT: []
    e.trainer_argv = lambda sp, wk, *, seconds, resume=None: trainer_argv(sp, wk, seconds=seconds, resume=resume)
    e.stage_specs = stage_specs

    all_l4_zones = list(e.PREFERRED_ZONES) + list(e.FALLBACK_ZONES)

    def launch_l4(args, *, locked=False):
        if args.dry_run:
            ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
            secs = e.budget_seconds(ledger)
            print(json.dumps(dict(
                dry_run=True,
                campaign=e.CAMPAIGN_GCS,
                machine_type=MACHINE_TYPE,
                gpu_count=GPU_COUNT,
                max_run_seconds=secs,
                hard_cap_usd=HARD_CAP_USD,
            ), indent=2))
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
            ordered_zones = [z for z in all_l4_zones if z not in preempted] + [z for z in all_l4_zones if z in preempted]
            for zone in ordered_zones:
                e.require_no_instances()
                run_id = "ganesh-l4-stem-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
                with tempfile.TemporaryDirectory(prefix="ganesh-l4-stem-") as tmp:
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
            raise e.SafetyError("No 1x NVIDIA L4 Spot capacity across all configured zones")

    e.launch = launch_l4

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

    class L4StemWorker(e.Worker):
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
                stem_sft_complete=(artifacts / "stem_sft_complete.json").exists(),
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
                **os.environ,
                "PYTHONUNBUFFERED": "1",
                "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
                "OMP_NUM_THREADS": "4",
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
                if name == "stem_sft":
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
                if len(gpus) != GPU_COUNT or any(not re.search(r"\bL4\b", g) for g in gpus):
                    raise e.SafetyError(f"Expected {GPU_COUNT}x L4; found {gpus}")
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

    e.Worker = L4StemWorker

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
            with tempfile.TemporaryDirectory(prefix=".dl-l4-stem-", dir=target.parent) as tmp_d:
                tmp = Path(tmp_d)
                for f in files:
                    rel_sub = f["path"][len(prefix):]
                    dest_p = tmp / rel_sub
                    dest_p.parent.mkdir(parents=True, exist_ok=True)
                    obj_name = urllib.parse.quote(f"{snap_prefix}/{f['path']}", safe="")
                    url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}/o/{obj_name}?alt=media"
                    e.command(
                        ["curl", "-4", "--http1.1", "-sS", "--fail", "-H", f"Authorization: Bearer {access_tok}", "-o", str(dest_p), url],
                        timeout=1800,
                    )
                    if dest_p.stat().st_size != f["bytes"] or ("sha256" in f and e.sha256(dest_p) != f["sha256"]):
                        raise e.SafetyError("Downloaded model checksum mismatch: " + f["path"])
                e.write_json(tmp / "GCS_DOWNLOAD.json", receipt)
                tmp.rename(target)
        print(json.dumps(dict(
            campaign_complete=True,
            checkpoints=[str(ROOT / "checkpoints" / n) for n in e.FINAL_MODELS],
            accrued_usd=round(ledger["accrued_usd"], 4),
        ), indent=2))

    e.download_models = download_models_ipv4
    return e


def compute_exact_packed_steps(data_dir: Path) -> tuple[int, int]:
    from ganesh_core.tokenizer import GaneshTokenizer
    from ganesh_core.trainer import PackedSFTDataset, SFTConversationDataset

    tok = GaneshTokenizer()
    ds = SFTConversationDataset(data_dir / "train.jsonl", tok, SEQ_LEN)
    packed = PackedSFTDataset(ds, seq_len=SEQ_LEN)
    n_packs = len(packed)
    steps = max(100, int(math.ceil(n_packs / PACKS_PER_STEP)))
    return n_packs, steps


def stage_inputs(e, args) -> None:
    data_dir = Path(args.data_dir)
    for fn in ("train.jsonl", "val.jsonl", "manifest.json"):
        if not (data_dir / fn).is_file():
            raise e.SafetyError(f"Missing SFT dataset file: {data_dir / fn}")
    base_dir = Path(args.base_checkpoint)
    for name in e.BASE_FILES:
        if not (base_dir / name).is_file():
            raise e.SafetyError("Missing base checkpoint file: " + name)

    n_packs, target_steps = compute_exact_packed_steps(data_dir)
    print(f"[stage-inputs] Packed train windows (seq_len={SEQ_LEN}): {n_packs:,} -> exact 1.0x epoch = {target_steps} steps", flush=True)

    with e.ledger_lock(args.ledger):
        ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
        e.require_no_instances()
        e.claim_controller(ledger)
        e.write_json(args.ledger, ledger)

        access_tok = e.command(["gcloud", "auth", "print-access-token"], timeout=60).stdout.strip()
        bucket_name = e.BUCKET.replace("gs://", "").strip("/")
        campaign_prefix = e.CAMPAIGN_GCS.replace(e.BUCKET + "/", "").strip("/")

        def remote_meta(gcs_rel: str) -> tuple[int, str]:
            enc_name = urllib.parse.quote(f"{campaign_prefix}/inputs/{gcs_rel}", safe="")
            url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}/o/{enc_name}"
            res = e.command(
                ["curl", "-4", "--http1.1", "-sS", "-H", f"Authorization: Bearer {access_tok}", url],
                timeout=30, check=False,
            )
            if res.returncode == 0:
                try:
                    obj = json.loads(res.stdout)
                    return int(obj.get("size", -1)), str(obj.get("md5Hash", ""))
                except Exception:
                    return -1, ""
            return -1, ""

        def upload_ipv4(local_path: Path, gcs_rel: str, *, force: bool = False) -> None:
            want_sz = local_path.stat().st_size
            if not force and remote_meta(gcs_rel)[0] == want_sz:
                return
            enc_name = urllib.parse.quote(f"{campaign_prefix}/inputs/{gcs_rel}", safe="")
            url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket_name}/o?uploadType=media&name={enc_name}"
            for attempt in range(3):
                res = e.command(
                    ["curl", "-4", "--http1.1", "-sS", "--fail", "-X", "POST",
                     "-H", f"Authorization: Bearer {access_tok}",
                     "-H", "Content-Type: application/octet-stream",
                     "-T", str(local_path), url],
                    timeout=1800, check=False,
                )
                if res.returncode == 0 and int(json.loads(res.stdout).get("size", -1)) == want_sz:
                    return
                time.sleep(2 * (attempt + 1))
            raise e.SafetyError(f"IPv4 upload failed for {gcs_rel}")

        manifest = dict(
            project=e.PROJECT,
            campaign=e.CAMPAIGN_GCS,
            milestone="ganesh_stem_360m_tir_sft_v1",
            packed_windows_4096=n_packs,
            target_sft_steps=target_steps,
            files={},
            trainer_sha256=e.sha256(ROOT / "ganesh_core/trainer.py"),
        )

        for fn in ("train.jsonl", "val.jsonl", "manifest.json"):
            lp = data_dir / fn
            rel = f"{DATA_SUBDIR}/{fn}"
            manifest["files"][rel] = dict(bytes=lp.stat().st_size, sha256=e.sha256(lp))
            upload_ipv4(lp, rel, force=True)
            print(f"[stage-inputs] Uploaded {rel} ({lp.stat().st_size:,} bytes)", flush=True)

        with tempfile.TemporaryDirectory(prefix="l4-stem-code-") as tmp:
            code = Path(tmp) / "code.tar.gz"
            e.make_tar(code, [(ROOT / "ganesh_core", "ganesh_core"), (ROOT / "tests", "tests"), (ROOT / "vendor_wheels", "vendor_wheels")])
            manifest["files"]["code.tar.gz"] = dict(bytes=code.stat().st_size, sha256=e.sha256(code))
            upload_ipv4(code, "code.tar.gz", force=True)

        # Fast server-side GCS copy if exact SHA-256 matches 15.39B step-00005724-complete, else IPv4 streaming upload
        base_model_sha = e.sha256(base_dir / "model.safetensors")
        gcs_15p39b = (
            "gs://forge-ownbase-a100-20261110/ganesh-base-a100-v3-stem-1p5b/vm-dumps/"
            "ganesh-l4-a100-20261215-022625-131a07/snapshots/slot-a/checkpoints/midtrain/step-00005724-complete/model.safetensors"
        )
        if base_model_sha == "382c2bd410d4a4ebb5c807c8cb1f614ff83a7e49868d4df2a26992d436b05dd5":
            e.gc("storage", "cp", gcs_15p39b, f"{e.CAMPAIGN_GCS}/inputs/base_model/model.safetensors", timeout=300, check=False)

        for bname in e.BASE_FILES:
            local_f = base_dir / bname
            manifest["files"]["base_model/" + bname] = dict(bytes=local_f.stat().st_size, sha256=e.sha256(local_f))
            force_b = (bname != "model.safetensors") or (base_model_sha != "382c2bd410d4a4ebb5c807c8cb1f614ff83a7e49868d4df2a26992d436b05dd5")
            upload_ipv4(local_f, f"base_model/{bname}", force=force_b)
            print(f"[stage-inputs] Verified base_model/{bname} ({local_f.stat().st_size:,} bytes)", flush=True)

        e.upload_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json", manifest)
        ledger["inputs_manifest"] = manifest
        e.write_json(args.ledger, ledger)
        print(json.dumps({
            "staged": True,
            "campaign": e.CAMPAIGN_GCS,
            "base_checkpoint": str(base_dir),
            "base_sha256": base_model_sha,
            "packed_windows_4096": n_packs,
            "target_sft_steps": target_steps,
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


def self_test() -> int:
    import unittest

    class TestL4GaneshStem(unittest.TestCase):
        def test_basics(self):
            e = runtime()
            wk = e.Worker(argparse.Namespace(run_id="ganesh-l4-stem-test", zone="us-central1-a", max_seconds=WINDOW_SECONDS))
            self.assertEqual(wk.run_id, "ganesh-l4-stem-test")
            script = e.startup_script("ganesh-l4-stem-test", "us-central1-a", WINDOW_SECONDS, "a" * 64)
            self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True).returncode, 0)
            self.assertIn("--machine-type=g2-standard-4", e.create_argv("ganesh-l4-stem-test", "us-central1-a", WINDOW_SECONDS, "/tmp/s.sh"))
            s_argv = trainer_argv(sft_spec(920), Path("/tmp/wk"), seconds=WINDOW_SECONDS)
            self.assertIn("--mode", s_argv)
            self.assertIn("sft", s_argv)
            self.assertIn("--pack-sft", s_argv)
            self.assertEqual(HARD_CAP_USD, 0.70)
            self.assertEqual(WINDOW_SECONDS, 9000)

    res = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(TestL4GaneshStem))
    if not res.wasSuccessful():
        return 1
    print("L4_GANESH_STEM_SELFTEST_OK")
    return 0


def main(argv=None) -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw == ["--self-test"]:
        return self_test()
    e = runtime()
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("stage-inputs")
    st.add_argument("--data-dir", type=Path, default=ROOT / "datasets/sft_ganesh_stem_v1")
    st.add_argument("--base-checkpoint", type=Path, default=ROOT / "checkpoints/ganesh-base-360m-pretrained-v3-4b")
    st.add_argument("--ledger", type=Path, default=e.LEDGER)
    st.add_argument("--approve-paid-gcp", action="store_true")

    lp = sub.add_parser("launch")
    lp.add_argument("--dry-run", action="store_true")
    lp.add_argument("--ledger", type=Path, default=e.LEDGER)
    lp.add_argument("--approve-paid-gcp", action="store_true")

    wp = sub.add_parser("watchdog")
    wp.add_argument("--once", action="store_true")
    wp.add_argument("--interval", type=int, default=45)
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
                    if "No 1x NVIDIA L4 Spot capacity" in msg and not args.once:
                        print("[watchdog] All L4 zones busy; sleeping 180s at $0.00...", flush=True)
                        time.sleep(180)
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
