"""Two-Stage `4x NVIDIA A100-40GB` Spot Campaign (`a2-highgpu-4g`, `$5.60/hr`, `$16.10` `+25%` hard cap)
built directly on the proven `ganesh_core.a100_4x_stem_1p5b_campaign` engine and consuming the shared
GPU/TPU `.u16` Pretrain (`+696.0M` tokens, `2,655` steps) + `.sft.u16` Dual-Mode SFT (`156.0M` tokens,
`647` steps) shards staged at `gs://forge-ownbase-a100-20261110/ganesh-stem-tpu-comp-v1/inputs/`.
"""
from __future__ import annotations

import argparse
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
HARD_CAP_USD = 16.10  # +25% buffered cap ($12.88 * 1.25)
HARD_CAP_HOURS = round(HARD_CAP_USD / HOURLY_RATE_USD, 4)  # 2.875h = 10,350s
WINDOW_SECONDS = 10350

GLOBAL_BATCH_TOKENS = GPU_COUNT * 4 * 4 * 4096  # 262,144 tokens/step
PRETRAIN_STEPS = 2655
SFT_STEPS = 647
FINAL_MODELS = ("ganesh-stem-360m-comp-v1",)
SHARED_TPU_GCS = "gs://forge-ownbase-a100-20261110/ganesh-stem-tpu-comp-v1/inputs"


def stage_specs(_work: Path) -> list[dict]:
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
            learning_rate=2.5e-5,
            rolling_keep=1,
        ),
        dict(
            name="comp_pretrain",
            mode="pretrain",
            isolate_pretrain_docs=True,
            data_subdir="pretrain",
            max_steps=PRETRAIN_STEPS,
            target_tokens=PRETRAIN_STEPS * GLOBAL_BATCH_TOKENS,
            learning_rate=5.0e-5,
            min_lr_ratio=0.1,
            warmup_steps=100,
            schedule="wsd",
            decay_steps=664,
            save_every=150,
            eval_every=250,
            eval_batches=16,
            rolling_keep=2,
        ),
        dict(
            name="comp_sft",
            mode="sft",
            data_subdir="sft",
            init_stage="comp_pretrain",
            max_steps=SFT_STEPS,
            target_tokens=SFT_STEPS * GLOBAL_BATCH_TOKENS,
            learning_rate=2.5e-5,
            min_lr_ratio=0.1,
            warmup_steps=64,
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
    e.CAMPAIGN_GCS = e.BUCKET + "/ganesh-stem-a100-comp-v1"
    e.HARD_CAP_USD = HARD_CAP_USD
    e.HARD_CAP_HOURS = HARD_CAP_HOURS
    e.WORK_DIR = Path("/var/tmp/ganesh_a100_comp_stem")
    e.LEDGER = ROOT / "runs/a100_4x_comp_stem_ledger.json"
    e.FINAL_MODELS = FINAL_MODELS

    raw_budget = lambda ledger: max(0.0, (HARD_CAP_USD - float(ledger.get("accrued_usd", 0.0))) / HOURLY_RATE_USD * 3600.0)
    e.budget_seconds = lambda ledger: min(WINDOW_SECONDS, int(raw_budget(ledger)))

    parent_startup = e.startup_script

    def startup(run_id, zone, seconds, code_hash):
        s = parent_startup(run_id, zone, seconds, code_hash)
        return s.replace(
            "ganesh_core.a100_4x_stem_1p5b_campaign vm-worker",
            "ganesh_core.a100_4x_comp_stem_campaign vm-worker",
        )

    e.startup_script = startup
    e.stage_specs = stage_specs
    e.trainer_argv = lambda sp, wk, *, seconds, resume=None: trainer_argv(sp, wk, seconds=seconds, resume=resume)

    def download_inputs_shared(work: Path) -> None:
        manifest = e.remote_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json")
        (work / "artifacts/manifests").mkdir(parents=True, exist_ok=True)
        e.write_json(work / "artifacts/manifests/inputs_manifest.json", manifest)
        data = work / "data"
        ready = data / ".shared_inputs_ready.json"
        if ready.is_file():
            return
        for sub in ("base_model", "pretrain", "sft"):
            (data / sub).mkdir(parents=True, exist_ok=True)
            e.gc("storage", "cp", "-r", f"{SHARED_TPU_GCS}/{sub}/*", str(data / f"{sub}/"), timeout=1500)
        e.write_json(ready, {"ok": True})

    e.download_inputs = download_inputs_shared

    BaseWorker = e.Worker

    class CompStem4xA100Worker(BaseWorker):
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
                comp_pretrain_complete=(artifacts / "comp_pretrain_complete.json").exists(),
                comp_sft_complete=(artifacts / "comp_sft_complete.json").exists(),
            )
            telemetry = artifacts / "telemetry" / f"{self.stage}.json"
            if telemetry.is_file():
                payload["trainer"] = e.read_json(telemetry)
            with self.status_lock:
                e.write_json(artifacts / "telemetry/status.json", payload)
                e.upload_json(e.CAMPAIGN_GCS + "/telemetry/status.json", payload)

        def run_stages(self):
            artifacts = self.work / "artifacts"
            for spec in e.stage_specs(self.work):
                name = spec["name"]
                self.stage = name
                receipt = artifacts / f"{name}_complete.json"
                output = artifacts / "checkpoints" / name
                if receipt.exists():
                    continue
                run_spec = dict(spec)
                if run_spec.get("init_stage"):
                    prev_stage = run_spec["init_stage"]
                    prev_spec = next(s for s in e.stage_specs(self.work) if s["name"] == prev_stage)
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
                if name == "comp_sft":
                    export_dir = artifacts / "checkpoints" / FINAL_MODELS[0]
                    export_dir.mkdir(parents=True, exist_ok=True)
                    for fn in e.BASE_FILES:
                        if (done_ckpt / fn).is_file():
                            shutil.copy2(done_ckpt / fn, export_dir / fn)
                e.write_json(receipt, dict(stage=name, step=run_spec["max_steps"], checkpoint=str(done_ckpt.relative_to(artifacts)), timestamp=e.utc()))
                if not e.sync_full_dump_to_gcs(self.work, self.run_id, f"{name}-complete"):
                    raise e.SafetyError(f"{name} completion dump not verified")

    e.Worker = CompStem4xA100Worker
    return e


def stage_inputs(e, args) -> None:
    with e.ledger_lock(args.ledger):
        ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
        e.require_no_instances()
        e.claim_controller(ledger)
        e.write_json(args.ledger, ledger)

        access_tok = e.command(["gcloud", "auth", "print-access-token"], timeout=60).stdout.strip()
        bucket_name = e.BUCKET.replace("gs://", "").strip("/")
        campaign_prefix = e.CAMPAIGN_GCS.replace(e.BUCKET + "/", "").strip("/")

        with tempfile.TemporaryDirectory(prefix="a100-comp-code-") as tmp:
            code = Path(tmp) / "code.tar.gz"
            e.make_tar(code, [(ROOT / "ganesh_core", "ganesh_core"), (ROOT / "tests", "tests"), (ROOT / "vendor_wheels", "vendor_wheels")])
            enc_name = urllib.parse.quote(f"{campaign_prefix}/inputs/code.tar.gz", safe="")
            url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket_name}/o?uploadType=media&name={enc_name}"
            e.command(
                ["curl", "-4", "--http1.1", "-sS", "--fail", "-X", "POST", "-H", f"Authorization: Bearer {access_tok}",
                 "-H", "Content-Type: application/octet-stream", "-T", str(code), url],
                timeout=1800,
            )
            manifest = dict(
                project=e.PROJECT,
                campaign=e.CAMPAIGN_GCS,
                milestone="comp_stem_pretrain_696m_sft_156m",
                shared_tpu_inputs=SHARED_TPU_GCS,
                files={"code.tar.gz": dict(bytes=code.stat().st_size, sha256=e.sha256(code))},
                trainer_sha256=e.sha256(ROOT / "ganesh_core/trainer.py"),
            )
            e.upload_json(e.CAMPAIGN_GCS + "/inputs/inputs_manifest.json", manifest)
            ledger["inputs_manifest"] = manifest
            e.write_json(args.ledger, ledger)
            print(e.json.dumps({"staged": True, "campaign": e.CAMPAIGN_GCS, "code_bytes": code.stat().st_size}, indent=2), flush=True)


def self_test() -> int:
    import unittest

    class Test4xA100CompStem(unittest.TestCase):
        def test_contracts(self):
            e = runtime()
            wk = e.Worker(argparse.Namespace(run_id="ganesh-l4-a100-comp", zone="us-central1-f", max_seconds=WINDOW_SECONDS))
            self.assertEqual(wk.run_id, "ganesh-l4-a100-comp")
            script = e.startup_script("ganesh-l4-a100-comp", "us-central1-f", WINDOW_SECONDS, "a" * 64)
            self.assertIn("ganesh_core.a100_4x_comp_stem_campaign vm-worker --approve-paid-gcp", script)
            self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True).returncode, 0)
            specs = e.stage_specs(Path("/tmp/wk"))
            self.assertEqual([s["name"] for s in specs], ["probe", "comp_pretrain", "comp_sft"])
            sft_argv = trainer_argv(dict(specs[2], init_override="/tmp/wk/ckpt_pt"), Path("/tmp/wk"), seconds=WINDOW_SECONDS)
            self.assertIn("--mode", sft_argv)
            self.assertIn("sft", sft_argv)
            self.assertIn("/tmp/wk/ckpt_pt", sft_argv)

    res = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Test4xA100CompStem))
    if not res.wasSuccessful():
        return 1
    print("A100_4X_COMP_STEM_SELFTEST_OK")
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
