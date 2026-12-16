"""Two-Stage `4x NVIDIA A100-40GB` Spot Campaign for `ganesh-stem-360m-comp-v2-sft` (`$10.15` `+25%` hard cap).

Forked directly from intact `15.39B` `ganesh-base` (`checkpoints/ganesh-base-360m-pretrained-v3-4b`):
  - Stage 1 (`comp_v2_pretrain`): `~300.4M` tokens (`40.0%` `15.39B` OpenStax/Wiki anchor replay +
    `60.0%` disjoint STEM textbook & exam derivations), `lr=2.0e-5`, `weight_decay=0.01`, `0%` replay.
  - Stage 2 (`comp_v2_sft`): `~150.0M` tokens (`100.0%` contract-compiled `2x3` balanced `50% CoT / 50% TIR`,
    `0.0%` unboxed MCQs/numericals), `lr=2.0e-5`, `weight_decay=0.01`, cosine schedule, `<= 1.0` epoch.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse

from ganesh_core import a100_4x_stem_1p5b_campaign as base_4x

ROOT = Path(__file__).resolve().parents[1]
GPU_COUNT = 4
HOURLY_RATE_USD = 5.60
HARD_CAP_USD = 10.15  # Approved +25% buffered cap (~$8.12 * 1.25)
HARD_CAP_HOURS = round(HARD_CAP_USD / HOURLY_RATE_USD, 4)  # 1.8125h = 6,525s
WINDOW_SECONDS = 6525

GLOBAL_BATCH_WINDOWS = GPU_COUNT * 4 * 4  # 64 windows/step = 262,144 tokens/step
GLOBAL_BATCH_TOKENS = GLOBAL_BATCH_WINDOWS * 4096
FINAL_MODELS = ("ganesh-stem-360m-comp-v2-sft",)

LOCAL_PRETRAIN_DIR = ROOT / "datasets/comp_stem_v2_pretrain"
LOCAL_SFT_DIR = ROOT / "datasets/comp_stem_v2_sft"
LOCAL_M4_MILESTONE_DIR = ROOT / "runs/comp_stem_v2_local_m4_milestones"
LOCAL_HANDOFF_PRETRAIN_DIR = ROOT / "runs/comp_stem_v2_handoff_pretrain"
EXISTING_BASE_GCS = "gs://forge-ownbase-a100-20261110/ganesh-stem-tpu-comp-v1/inputs/base_model"


def _bijective_row_index(position: int, n_train: int, seed: int) -> int:
    import math as _math
    import random as _random
    epoch, offset = divmod(position, n_train)
    rng = _random.Random(seed + epoch)
    stride = rng.randrange(1, n_train + 1)
    while _math.gcd(stride, n_train) != 1:
        stride = stride % n_train + 1
    return (offset * stride + rng.randrange(n_train)) % n_train


def build_remaining_pretrain_from_local_milestone(milestone_ckpt: Path, out_dir: Path) -> dict:
    """Slice out exact windows already consumed by local M4 milestone training (`0%` window replay on GCP resume)."""
    import hashlib as _hashlib
    import numpy as _np
    import torch as _torch
    from ganesh_core.trainer import PretrainShardDataset

    st = _torch.load(milestone_ckpt / "trainer_state.pt", map_location="cpu", weights_only=False)
    cursor = int(st["cursor"])
    seed = int(st.get("config", {}).get("seed", 42))
    ds = PretrainShardDataset(LOCAL_PRETRAIN_DIR / "train", 4096, isolate_docs=False)
    n_total = len(ds)
    consumed = {_bijective_row_index(pos, n_total, seed) for pos in range(min(cursor, n_total))}
    remaining_idxs = [i for i in range(n_total) if i not in consumed]
    if len(remaining_idxs) < 128:
        raise ValueError(f"Local M4 already finished almost all pretrain windows ({len(remaining_idxs)} left)")

    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / "train").mkdir(parents=True, exist_ok=True)
    (out_dir / "val").mkdir(parents=True, exist_ok=True)

    stride = 4097
    shard_windows = 16384
    manifest_files = []
    for s_idx, start in enumerate(range(0, len(remaining_idxs), shard_windows)):
        batch_idxs = remaining_idxs[start : start + shard_windows]
        arr = _np.empty((len(batch_idxs), stride), dtype="<u2")
        for j, w_i in enumerate(batch_idxs):
            item = ds[w_i]
            arr[j, :-1] = item["input_ids"].numpy().astype("<u2")
            arr[j, -1] = int(item["labels"][-1].item())
        sp_path = out_dir / "train" / f"shard-{s_idx:05d}.u16"
        arr.reshape(-1).tofile(sp_path)
        with sp_path.open("rb") as fh:
            sha = _hashlib.file_digest(fh, "sha256").hexdigest()
        manifest_files.append({"path": f"train/{sp_path.name}", "bytes": sp_path.stat().st_size, "sha256": sha})

    val_src = LOCAL_PRETRAIN_DIR / "val/shard-00000.u16"
    val_dst = out_dir / "val/shard-00000.u16"
    shutil.copy2(val_src, val_dst)
    with val_dst.open("rb") as fh:
        val_sha = _hashlib.file_digest(fh, "sha256").hexdigest()
    manifest_files.append({"path": "val/shard-00000.u16", "bytes": val_dst.stat().st_size, "sha256": val_sha})

    man = {
        "mode": "pretrain",
        "seq_len": 4096,
        "train_windows": len(remaining_idxs),
        "val_windows": 1024,
        "train_tokens": len(remaining_idxs) * 4096,
        "val_tokens": 1024 * 4096,
        "handoff_from_local_milestone": str(milestone_ckpt),
        "local_consumed_windows": len(consumed),
        "files": manifest_files,
    }
    (out_dir / "manifest.json").write_text(json.dumps(man, indent=2) + "\n", encoding="utf-8")
    return man


def resolve_step_budgets(work: Path | None = None, *, pretrain_dir: Path | None = None) -> tuple[int, int]:
    """Compute exact zero-replay step counts from packed dataset manifests."""
    active_pt = pretrain_dir or (LOCAL_HANDOFF_PRETRAIN_DIR if (LOCAL_HANDOFF_PRETRAIN_DIR / "manifest.json").is_file() else LOCAL_PRETRAIN_DIR)
    pt_man_p = (work / "data/pretrain/manifest.json") if (work and (work / "data/pretrain/manifest.json").is_file()) else (active_pt / "manifest.json")
    sft_man_p = (work / "data/sft/manifest.json") if (work and (work / "data/sft/manifest.json").is_file()) else (LOCAL_SFT_DIR / "manifest.json")
    pt_steps = 1140
    sft_steps = 580
    if pt_man_p.is_file():
        pt_m = json.loads(pt_man_p.read_text(encoding="utf-8"))
        # Subtract 6 probe steps so probe + comp_v2_pretrain <= train_windows // 64
        pt_steps = max(64, (int(pt_m["train_windows"]) // GLOBAL_BATCH_WINDOWS) - 6)
    if sft_man_p.is_file():
        sft_m = json.loads(sft_man_p.read_text(encoding="utf-8"))
        sft_steps = max(32, int(sft_m["splits"]["train"]["windows"]) // GLOBAL_BATCH_WINDOWS)
    return pt_steps, sft_steps


def stage_specs(work: Path) -> list[dict]:
    pt_steps, sft_steps = resolve_step_budgets(work)
    return [
        dict(
            name="probe",
            mode="pretrain",
            isolate_pretrain_docs=True,
            data_subdir="pretrain",
            max_steps=6,
            save_every=6,
            eval_every=6,
            warmup_steps=2,
            learning_rate=1.5e-5,
            weight_decay=0.01,
            rolling_keep=1,
        ),
        dict(
            name="comp_v2_pretrain",
            mode="pretrain",
            isolate_pretrain_docs=True,
            data_subdir="pretrain",
            max_steps=pt_steps,
            target_tokens=pt_steps * GLOBAL_BATCH_TOKENS,
            learning_rate=2.0e-5,
            weight_decay=0.01,
            min_lr_ratio=0.1,
            warmup_steps=60,
            schedule="wsd",
            decay_steps=max(180, pt_steps // 4),
            save_every=200,
            eval_every=200,
            eval_batches=16,
            rolling_keep=2,
        ),
        dict(
            name="comp_v2_sft",
            mode="sft",
            data_subdir="sft",
            init_stage="comp_v2_pretrain",
            max_steps=sft_steps,
            target_tokens=sft_steps * GLOBAL_BATCH_TOKENS,
            learning_rate=2.0e-5,
            weight_decay=0.01,
            min_lr_ratio=0.1,
            warmup_steps=45,
            schedule="cosine",
            save_every=150,
            eval_every=150,
            eval_batches=16,
            rolling_keep=2,
        ),
    ]


def trainer_argv(spec: dict, work: Path, *, seconds: float, resume=None) -> list[str]:
    cfg = dict(spec)
    name = cfg.pop("name")
    data_subdir = cfg.pop("data_subdir")
    init_stage = cfg.pop("init_stage", None)
    init_override = cfg.pop("init_override", None)
    wall_mins = max(1.0, (seconds - 20.0) / 60.0)
    opts = dict(
        device="cuda",
        dtype="bf16",
        seq_len=4096,
        batch_size=4,
        grad_accum_steps=4,
        compile_model=False,
        gradient_checkpointing=False,
        data_dir=str(work / "data" / data_subdir),
        output_dir=str(work / "artifacts/checkpoints" / name),
        stage_name=name,
        telemetry_file=str(work / "artifacts/telemetry" / f"{name}.json"),
        max_wall_minutes=wall_mins,
    )
    opts.update(cfg)
    if resume:
        opts["resume_from"] = str(resume)
    elif init_override:
        opts["init_from"] = str(init_override)
    elif init_stage:
        opts["init_from"] = str(work / "artifacts/checkpoints" / init_stage)
    else:
        opts["init_from"] = str(work / "data/base_model")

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
    e = base_4x.runtime()
    e.CAMPAIGN_GCS = e.BUCKET + "/ganesh-stem-a100-comp-v2"
    e.HARD_CAP_USD = HARD_CAP_USD
    e.HARD_CAP_HOURS = HARD_CAP_HOURS
    e.WORK_DIR = Path("/var/tmp/ganesh_a100_comp_stem_v2")
    e.LEDGER = ROOT / "runs/a100_4x_comp_stem_v2_ledger.json"
    e.FINAL_MODELS = FINAL_MODELS

    raw_budget = lambda ledger: max(0.0, (HARD_CAP_USD - float(ledger.get("accrued_usd", 0.0))) / HOURLY_RATE_USD * 3600.0)
    e.budget_seconds = lambda ledger: min(WINDOW_SECONDS, int(raw_budget(ledger)))

    parent_startup = e.startup_script

    def startup(run_id, zone, seconds, code_hash):
        s = parent_startup(run_id, zone, seconds, code_hash)
        return s.replace(
            "ganesh_core.a100_4x_stem_1p5b_campaign vm-worker",
            "ganesh_core.a100_4x_comp_stem_v2_campaign vm-worker",
        )

    e.startup_script = startup
    e.stage_specs = stage_specs
    e.trainer_argv = lambda sp, wk, *, seconds, resume=None: trainer_argv(sp, wk, seconds=seconds, resume=resume)

    def download_inputs_v2(work: Path) -> None:
        manifest = e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json")
        (work / "artifacts/manifests").mkdir(parents=True, exist_ok=True)
        e.write_json(work / "artifacts/manifests/inputs_manifest.json", manifest)
        data = work / "data"
        ready = data / ".v2_inputs_ready.json"
        if ready.is_file():
            return
        base_gcs = manifest.get("base_model_gcs") or EXISTING_BASE_GCS
        (data / "base_model").mkdir(parents=True, exist_ok=True)
        e.gc("storage", "cp", "-r", f"{base_gcs}/*", str(data / "base_model/"), timeout=1200)
        for sub in ("pretrain", "sft"):
            (data / sub).mkdir(parents=True, exist_ok=True)
            e.gc("storage", "cp", "-r", f"{e.CAMPAIGN_GCS}/inputs/{sub}/*", str(data / f"{sub}/"), timeout=1200)
        e.write_json(ready, {"ok": True})

    e.download_inputs = download_inputs_v2

    BaseWorker = e.Worker

    class CompStemV2Worker(BaseWorker):
        def status(self):
            elapsed = time.monotonic() - self.started
            artifacts = self.work / "artifacts"
            payload = dict(
                run_id=self.run_id,
                vm_name=self.run_id,
                zone=self.zone,
                timestamp=e.utc(),
                stage=self.stage,
                machine_type=base_4x.MACHINE_TYPE,
                gpu_count=GPU_COUNT,
                elapsed_seconds=elapsed,
                elapsed_hours=elapsed / 3600.0,
                campaign_complete=self.complete,
                gcs_dump_verified=self.dump_verified,
                reason=self.reason,
                vm_status="COMPLETED" if self.complete else ("STOPPING" if self.stop.is_set() else "RUNNING"),
                probe_complete=(artifacts / "probe_complete.json").exists(),
                comp_v2_pretrain_complete=(artifacts / "comp_v2_pretrain_complete.json").exists(),
                comp_v2_sft_complete=(artifacts / "comp_v2_sft_complete.json").exists(),
            )
            telemetry = artifacts / "telemetry" / f"{self.stage}.json"
            if telemetry.is_file():
                payload["trainer"] = e.read_json(telemetry)
            with self.status_lock:
                e.write_json(artifacts / "telemetry/status.json", payload)
                e.upload_json(e.CAMPAIGN_GCS + "/telemetry/status.json", payload)

        def run_stages(self):
            artifacts = self.work / "artifacts"
            specs = e.stage_specs(self.work)
            for spec in specs:
                name = spec["name"]
                self.stage = name
                receipt = artifacts / f"{name}_complete.json"
                output = artifacts / "checkpoints" / name
                if receipt.exists():
                    continue
                run_spec = dict(spec)
                if run_spec.get("init_stage"):
                    prev_stage = run_spec["init_stage"]
                    prev_spec = next(s for s in specs if s["name"] == prev_stage)
                    prev_ckpt = e.latest_checkpoint(artifacts / "checkpoints" / prev_stage, prev_spec["max_steps"])
                    if prev_ckpt is None:
                        raise e.SafetyError(f"Missing completed checkpoint for prerequisite stage {prev_stage}")
                    run_spec["init_override"] = str(prev_ckpt)
                self.status()
                resume = e.latest_checkpoint(output)
                if resume is None or e.read_json(resume / "metadata.json")["step"] < run_spec["max_steps"]:
                    done_ckpt = self.train(run_spec, resume=resume)
                else:
                    done_ckpt = resume
                if name == "comp_v2_sft":
                    export_dir = artifacts / "checkpoints" / FINAL_MODELS[0]
                    export_dir.mkdir(parents=True, exist_ok=True)
                    for fn in e.BASE_FILES:
                        if (done_ckpt / fn).is_file():
                            shutil.copy2(done_ckpt / fn, export_dir / fn)
                e.write_json(receipt, dict(stage=name, step=run_spec["max_steps"], checkpoint=str(done_ckpt.relative_to(artifacts)), timestamp=e.utc()))
                if not e.sync_full_dump_to_gcs(self.work, self.run_id, f"{name}-complete"):
                    raise e.SafetyError(f"{name} completion dump not verified")

    e.Worker = CompStemV2Worker
    return e


def _curl_upload_file(e, local_path: Path, gcs_object_name: str, access_tok: str, bucket_name: str) -> None:
    enc_name = urllib.parse.quote(gcs_object_name, safe="")
    url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket_name}/o?uploadType=media&name={enc_name}"
    e.command(
        [
            "curl", "-4", "--http1.1", "-sS", "--fail", "--retry", "3",
            "-X", "POST",
            "-H", f"Authorization: Bearer {access_tok}",
            "-H", "Content-Type: application/octet-stream",
            "-T", str(local_path),
            url,
        ],
        timeout=1800,
    )


def stage_inputs(e, args) -> None:
    if not (LOCAL_PRETRAIN_DIR / "manifest.json").is_file() or not (LOCAL_SFT_DIR / "manifest.json").is_file():
        raise e.SafetyError("Missing local comp_stem_v2_pretrain or comp_stem_v2_sft manifests")

    with e.ledger_lock(args.ledger):
        ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
        e.require_no_instances()
        e.claim_controller(ledger)
        e.write_json(args.ledger, ledger)

        access_tok = e.command(["gcloud", "auth", "print-access-token"], timeout=60).stdout.strip()
        bucket_name = e.BUCKET.replace("gs://", "").strip("/")
        campaign_prefix = e.CAMPAIGN_GCS.replace(e.BUCKET + "/", "").strip("/")

        staged_files: dict[str, dict] = {}
        active_pretrain_dir = LOCAL_PRETRAIN_DIR
        active_base_gcs = EXISTING_BASE_GCS

        # Automatically detect & hand off from latest local M4 milestone checkpoint if present,
        # OR stage local 15.39B base_model whenever running on a non-executespecv1 project!
        latest_m4 = e.latest_checkpoint(LOCAL_M4_MILESTONE_DIR) if LOCAL_M4_MILESTONE_DIR.is_dir() else None
        base_upload_src = None
        if latest_m4 is not None and (latest_m4 / "trainer_state.pt").is_file():
            m_meta = e.read_json(latest_m4 / "metadata.json")
            if int(m_meta.get("step", 0)) > 0:
                print(f"[stage-inputs] Handing off from local M4 milestone {latest_m4.name} (step={m_meta.get('step')}, tokens={m_meta.get('tokens_seen')})...", flush=True)
                build_remaining_pretrain_from_local_milestone(latest_m4, LOCAL_HANDOFF_PRETRAIN_DIR)
                active_pretrain_dir = LOCAL_HANDOFF_PRETRAIN_DIR
                base_upload_src = latest_m4
        if base_upload_src is None and e.PROJECT != "executespecv1":
            base_upload_src = ROOT / "checkpoints/ganesh-base-360m-pretrained-v3-4b"
        if base_upload_src is not None:
            active_base_gcs = f"{e.CAMPAIGN_GCS}/inputs/base_model"
            for fn in e.BASE_FILES:
                p_b = base_upload_src / fn
                if p_b.is_file():
                    obj_key = f"{campaign_prefix}/inputs/base_model/{fn}"
                    print(f"[stage-inputs] Uploading base_model/{fn} ({p_b.stat().st_size / 1e6:.2f} MB)...", flush=True)
                    _curl_upload_file(e, p_b, obj_key, access_tok, bucket_name)
                    staged_files[f"base_model/{fn}"] = dict(bytes=p_b.stat().st_size, sha256=e.sha256(p_b))

        # Upload pretrain & SFT shards via IPv4-forced curl -4 REST API
        for sub_name, local_root in (("pretrain", active_pretrain_dir), ("sft", LOCAL_SFT_DIR)):
            for p in sorted(local_root.rglob("*")):
                if not p.is_file():
                    continue
                rel = str(p.relative_to(local_root))
                obj_key = f"{campaign_prefix}/inputs/{sub_name}/{rel}"
                print(f"[stage-inputs] Uploading {sub_name}/{rel} ({p.stat().st_size / 1e6:.2f} MB)...", flush=True)
                _curl_upload_file(e, p, obj_key, access_tok, bucket_name)
                staged_files[f"{sub_name}/{rel}"] = dict(bytes=p.stat().st_size, sha256=e.sha256(p))

        with tempfile.TemporaryDirectory(prefix="a100-comp-v2-code-") as tmp:
            code = Path(tmp) / "code.tar.gz"
            e.make_tar(
                code,
                [
                    (ROOT / "ganesh_core", "ganesh_core"),
                    (ROOT / "tpus", "tpus"),
                    (ROOT / "tests", "tests"),
                    (ROOT / "vendor_wheels", "vendor_wheels"),
                ],
            )
            print(f"[stage-inputs] Uploading code.tar.gz ({code.stat().st_size / 1e6:.2f} MB)...", flush=True)
            _curl_upload_file(e, code, f"{campaign_prefix}/inputs/code.tar.gz", access_tok, bucket_name)
            staged_files["code.tar.gz"] = dict(bytes=code.stat().st_size, sha256=e.sha256(code))

        pt_steps, sft_steps = resolve_step_budgets(pretrain_dir=active_pretrain_dir)
        manifest = dict(
            project=e.PROJECT,
            campaign=e.CAMPAIGN_GCS,
            milestone="comp_stem_v2_40pct_replay_300m_contract_sft_150m",
            base_model_gcs=active_base_gcs,
            local_m4_handoff=str(latest_m4) if latest_m4 else None,
            pretrain_steps=pt_steps,
            sft_steps=sft_steps,
            files=staged_files,
            trainer_sha256=e.sha256(ROOT / "ganesh_core/trainer.py"),
        )
        e.upload_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json", manifest)
        ledger["inputs_manifest"] = manifest
        e.write_json(args.ledger, ledger)
        print(e.json.dumps({"staged": True, "campaign": e.CAMPAIGN_GCS, "pretrain_steps": pt_steps, "sft_steps": sft_steps, "num_files": len(staged_files)}, indent=2), flush=True)


def self_test() -> int:
    import unittest

    class Test4xA100CompStemV2(unittest.TestCase):
        def test_contracts(self):
            e = runtime()
            wk = e.Worker(argparse.Namespace(run_id="ganesh-l4-a100-v2", zone="us-west4-b", max_seconds=WINDOW_SECONDS))
            self.assertEqual(wk.run_id, "ganesh-l4-a100-v2")
            script = e.startup_script("ganesh-l4-a100-v2", "us-west4-b", WINDOW_SECONDS, "a" * 64)
            self.assertIn("ganesh_core.a100_4x_comp_stem_v2_campaign vm-worker --approve-paid-gcp", script)
            self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True).returncode, 0)
            specs = e.stage_specs(Path("/tmp/wk_nonexistent"))
            self.assertEqual([s["name"] for s in specs], ["probe", "comp_v2_pretrain", "comp_v2_sft"])
            self.assertEqual(specs[1]["weight_decay"], 0.01)
            self.assertEqual(specs[2]["weight_decay"], 0.01)
            self.assertEqual(specs[1]["learning_rate"], 2.0e-5)
            self.assertEqual(specs[2]["learning_rate"], 2.0e-5)
            sft_argv = trainer_argv(dict(specs[2], init_override="/tmp/wk/ckpt_pt"), Path("/tmp/wk"), seconds=WINDOW_SECONDS)
            self.assertIn("--weight-decay", sft_argv)
            self.assertIn("0.01", sft_argv)

    res = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Test4xA100CompStemV2))
    if not res.wasSuccessful():
        return 1
    print("A100_4X_COMP_STEM_V2_SELFTEST_OK")
    return 0


def main(argv=None) -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw == ["--self-test"]:
        return self_test()
    e = runtime()
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("stage-inputs")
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
                        time.sleep(15)
                        continue
                    msg = str(exc)
                    if "No 4x A100-40GB Spot capacity" in msg and not args.once:
                        print("[watchdog] All 4x A100 zones busy; sleeping 300s at $0.00...", flush=True)
                        time.sleep(300)
                        continue
                    if "telemetry/status.json" in msg and "matched no objects" in msg and not args.once:
                        time.sleep(30)
                        continue
                    if any(k in msg for k in ("SSLError", "SSLEOFError", "ConnectionError", "Connection reset", "timed out", "ServiceUnavailable")) and not args.once:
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
