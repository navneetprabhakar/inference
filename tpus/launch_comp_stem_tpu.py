"""Two-stage STEM campaign using the shared TPU worker and watchdog."""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import tempfile
import time
import urllib.parse

from . import worker
from .tpu_campaign import (
    DEFAULT_BUCKET, DEFAULT_PROJECT, TPUSafetyError, package_tpus_code,
    phase_spec, require_paid_approval, run_cmd,
)
from .watchdog import watch

ROOT = Path(__file__).resolve().parents[1]
CAMPAIGN_NAME = "ganesh-stem-tpu-comp-v2"
CAMPAIGN_GCS = f"{DEFAULT_BUCKET}/{CAMPAIGN_NAME}"
LEDGER_PATH = ROOT / "runs/tpu_comp_stem_v2_ledger.json"

LOCAL_HANDOFF_PRETRAIN = ROOT / "runs/comp_stem_v2_handoff_pretrain"
LOCAL_M4_MILESTONES = ROOT / "runs/comp_stem_v2_local_m4_milestones"
VENDOR_TPU_DIR = ROOT / "vendor_tpu"
PRETRAIN_DIR = LOCAL_HANDOFF_PRETRAIN if (LOCAL_HANDOFF_PRETRAIN / "manifest.json").is_file() else (ROOT / "datasets/comp_stem_v2_pretrain")
SFT_DIR = ROOT / "datasets/comp_stem_v2_sft"
BASE_CKPT = ROOT / "checkpoints/ganesh-base-360m-pretrained-v3-4b"
FINAL_LOCAL_DIR = ROOT / "checkpoints/ganesh-stem-360m-tpu-comp-v2-sft"


def resolve_base_ckpt() -> Path:
    bf16_handoff = ROOT / "runs/comp_stem_v2_handoff_base_bf16"
    if (bf16_handoff / "model.safetensors").is_file() and (bf16_handoff / "config.json").is_file():
        return bf16_handoff
    if LOCAL_M4_MILESTONES.is_dir():
        cands = sorted(
            [p for p in LOCAL_M4_MILESTONES.glob("step-*") if (p / "model.safetensors").is_file() and (p / "config.json").is_file()],
            key=lambda p: p.name,
        )
        if cands:
            return cands[-1]
    return BASE_CKPT

BATCH_SIZE = 2
GLOBAL_ACCUM = 32  # 2 * 32 * 4096 = 262,144 tokens/step (8 microsteps/chip on 4-chip boards)
GLOBAL_WINDOWS = BATCH_SIZE * GLOBAL_ACCUM


def resolve_tpu_steps(pretrain_dir: Path = PRETRAIN_DIR, sft_dir: Path = SFT_DIR, *, smoke_test: bool = False) -> tuple[int, int]:
    if smoke_test:
        return (10, 6)
    pt_steps, sft_steps = 704, 384
    if (pretrain_dir / "manifest.json").is_file():
        pt_m = json.loads((pretrain_dir / "manifest.json").read_text(encoding="utf-8"))
        pt_steps = max(8, int(pt_m["train_windows"]) // GLOBAL_WINDOWS)
    if (sft_dir / "manifest.json").is_file():
        sft_m = json.loads((sft_dir / "manifest.json").read_text(encoding="utf-8"))
        sft_steps = max(8, int(sft_m["splits"]["train"]["windows"]) // GLOBAL_WINDOWS)
    return (pt_steps, sft_steps)


def phases(*, smoke_test: bool = False):
    pt_steps, sft_steps = resolve_tpu_steps(smoke_test=smoke_test)
    save_pt = 5 if smoke_test else min(250, pt_steps)
    eval_pt = 5 if smoke_test else min(250, pt_steps)
    save_sft = 3 if smoke_test else min(200, sft_steps)
    eval_sft = 3 if smoke_test else min(192, sft_steps)
    return [
        phase_spec("pretrain", "wsd", pt_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
                   2e-5, save_pt, eval_pt, data="pretrain", weight_decay=0.01),
        phase_spec("sft", "cosine", sft_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
                   2e-5, save_sft, eval_sft, data="sft", weight_decay=0.01),
    ]


def render_two_stage_startup_script(campaign_gcs, chips, vm_name="preview", run_id="preview", deadline=0):
    return worker.render(campaign_gcs, vm_name, phases(), chips, run_id, deadline)


def stage_code_only_ipv4(args) -> None:
    tok = run_cmd(["gcloud", "auth", "print-access-token"], timeout=30).stdout.strip()
    bucket = args.bucket.replace("gs://", "").strip("/")
    enc = urllib.parse.quote(f"{args.campaign_name}/inputs/tpus_code.tar.gz", safe="")
    url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?uploadType=media&name={enc}"
    with tempfile.TemporaryDirectory(prefix="tpus-code-") as td:
        tar_p = Path(td) / "tpus_code.tar.gz"
        sha = package_tpus_code(tar_p)
        run_cmd(
            ["curl", "-4", "--http1.1", "-sS", "--fail", "-X", "POST",
             "-H", f"Authorization: Bearer {tok}",
             "-H", "Content-Type: application/octet-stream",
             "-T", str(tar_p), url],
            timeout=120,
        )
        print(json.dumps({"restaged_tpus_code": True, "sha256": sha, "bytes": tar_p.stat().st_size}), flush=True)


def stage_inputs_ipv4(args) -> None:
    def _fresh_tok() -> str:
        return run_cmd(["gcloud", "auth", "print-access-token"], timeout=30).stdout.strip()

    tok = _fresh_tok()
    bucket = args.bucket.replace("gs://", "").strip("/")
    prefix = args.campaign_name
    base_src = resolve_base_ckpt()
    pt_dir = LOCAL_HANDOFF_PRETRAIN if (LOCAL_HANDOFF_PRETRAIN / "manifest.json").is_file() else (ROOT / "datasets/comp_stem_v2_pretrain")

    def remote_md5(rel_gcs: str):
        enc = urllib.parse.quote(f"{prefix}/inputs/{rel_gcs}", safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{enc}"
        res = run_cmd(["curl", "-4", "--http1.1", "-sS", "-H", f"Authorization: Bearer {tok}", url], timeout=30, check=False)
        if res.returncode == 0:
            try:
                return json.loads(res.stdout).get("md5Hash")
            except Exception:
                return -1
        return -1

    def upload_ipv4(local_p: Path, rel_gcs: str) -> None:
        nonlocal tok
        tok = _fresh_tok()
        want = local_p.stat().st_size
        with local_p.open("rb") as stream:
            digest = base64.b64encode(hashlib.file_digest(stream, "md5").digest()).decode()
        if remote_md5(rel_gcs) == digest:
            print(f"[stage-tpu] Cached {rel_gcs} ({want / (1024**2):.1f} MiB)", flush=True)
            return
        chunk_bytes = 24 * 1024 * 1024

        def _post_bytes(raw_b: bytes, rel_part: str) -> dict:
            part_md5 = base64.b64encode(hashlib.md5(raw_b).digest()).decode()
            if remote_md5(rel_part) == part_md5:
                return {"md5Hash": part_md5, "size": len(raw_b)}
            obj_key = f"{prefix}/inputs/{rel_part}"
            enc_k = urllib.parse.quote(obj_key, safe="")
            u = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?uploadType=media&name={enc_k}"
            with tempfile.NamedTemporaryFile(prefix="tpu_part_", delete=False) as tf:
                tf.write(raw_b)
                tp = Path(tf.name)
            try:
                for att in range(5):
                    r = run_cmd(
                        ["curl", "-4", "--http1.1", "-sS", "--fail", "-H", "Expect:", "-X", "POST",
                         "-H", f"Authorization: Bearer {tok}",
                         "-H", "Content-Type: application/octet-stream",
                         "--data-binary", f"@{tp}", u],
                        timeout=480,
                        check=False,
                    )
                    if r.returncode == 0:
                        meta = json.loads(r.stdout)
                        if int(meta.get("size", -1)) == len(raw_b):
                            return meta
                    time.sleep(2 * (att + 1))
                raise TPUSafetyError(f"IPv4 chunk upload failed for {obj_key}")
            finally:
                tp.unlink(missing_ok=True)

        if want <= chunk_bytes:
            meta = _post_bytes(local_p.read_bytes(), rel_gcs)
            if meta.get("md5Hash") != digest:
                raise TPUSafetyError(f"MD5 mismatch for {rel_gcs}")
            print(f"[stage-tpu] Uploaded {rel_gcs} ({want / (1024**2):.1f} MiB)", flush=True)
            return

        n_parts = (want + chunk_bytes - 1) // chunk_bytes
        if n_parts > 32:
            chunk_bytes = (want + 31) // 32
            n_parts = (want + chunk_bytes - 1) // chunk_bytes
        raw = local_p.read_bytes()
        rel_parts = [f"_tmp_parts/{rel_gcs.replace('/', '_')}.p{i:02d}" for i in range(n_parts)]
        part_keys = [f"{prefix}/inputs/{rp}" for rp in rel_parts]
        # 2 concurrent streams avoid bufferbloat/timeouts on ~10 Mbps residential uplinks
        with ThreadPoolExecutor(max_workers=2) as p_pool:
            list(p_pool.map(lambda i: _post_bytes(raw[i * chunk_bytes : (i + 1) * chunk_bytes], rel_parts[i]), range(n_parts)))
        enc_dest = urllib.parse.quote(f"{prefix}/inputs/{rel_gcs}", safe="")
        comp_url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{enc_dest}/compose"
        body = json.dumps({"destination": {"contentType": "application/octet-stream"}, "sourceObjects": [{"name": k} for k in part_keys]})
        rc = run_cmd(
            ["curl", "-4", "--http1.1", "-sS", "--fail", "-H", "Expect:", "-X", "POST",
             "-H", f"Authorization: Bearer {tok}", "-H", "Content-Type: application/json",
             "-d", body, comp_url],
            timeout=60,
        )
        if int(json.loads(rc.stdout).get("size", -1)) != want:
            raise TPUSafetyError(f"Composed size mismatch for {rel_gcs}")
        with ThreadPoolExecutor(max_workers=4) as d_pool:
            list(d_pool.map(lambda k: run_cmd(["curl", "-4", "--http1.1", "-sS", "-X", "DELETE", "-H", f"Authorization: Bearer {tok}", f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{urllib.parse.quote(k, safe='')}"], timeout=30, check=False), part_keys))
        print(f"[stage-tpu] Composed {rel_gcs} ({want / (1024**2):.1f} MiB, {n_parts} parts)", flush=True)

    for fname in ("config.json", "metadata.json", "model.safetensors"):
        upload_ipv4(base_src / fname, f"base_model/{fname}")

    for arch_name in ("cpython-3.12-linux.tar.gz", "tpus_site_py312.tar.gz"):
        arch_p = VENDOR_TPU_DIR / arch_name
        if arch_p.is_file():
            upload_ipv4(arch_p, arch_name)

    with tempfile.TemporaryDirectory(prefix="tpus-code-") as td:
        tar_p = Path(td) / "tpus_code.tar.gz"
        package_tpus_code(tar_p)
        upload_ipv4(tar_p, "tpus_code.tar.gz")

    for root_d, gcs_sub in ((pt_dir, "pretrain"), (SFT_DIR, "sft")):
        for p in sorted(root_d.rglob("*")):
            if p.is_file():
                rel = p.relative_to(root_d).as_posix()
                upload_ipv4(p, f"{gcs_sub}/{rel}")

    print(json.dumps({
        "staged": True,
        "campaign_gcs": f"{args.bucket.rstrip('/')}/{args.campaign_name}",
        "base_ckpt": str(base_src),
        "pretrain_dir": str(pt_dir),
    }, indent=2), flush=True)


def run_watchdog(args) -> int:
    require_paid_approval(args)
    # Frugal 4-chip v5litepod-4 Spot ($1.92/hr ceiling, ~$1.50/hr GCP list) first;
    # 1-chip serving SKUs (32-chip serving quota) excluded by default unless --allow-single-chip.
    candidates = [
        ("v5litepod-4", ("us-east1-c", "us-west1-c", "us-south1-a", "us-east5-a", "us-east5-b", "us-east5-c", "us-east1-b", "us-east4-b", "us-south1-b", "us-central1-a", "us-west4-a", "us-west4-b")),
    ]
    if getattr(args, "allow_single_chip", False):
        candidates.extend([
            ("v5litepod-1", ("europe-west4-b", "us-east1-c", "us-west1-c", "europe-west4-a")),
            ("v6e-1", ("asia-northeast1-b", "us-south1-a", "us-east5-a", "us-central1-b", "us-east1-d")),
        ])
    campaign_gcs = f"{args.bucket.rstrip('/')}/{args.campaign_name}"
    return watch(args, args.project, campaign_gcs, args.ledger, candidates,
                 phases(smoke_test=args.smoke_test), args.download_to)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    ap.add_argument("action", choices=("stage", "stage-code", "watchdog"))
    ap.add_argument("--project", default=DEFAULT_PROJECT)
    ap.add_argument("--bucket", default=DEFAULT_BUCKET)
    ap.add_argument("--campaign-name", default=CAMPAIGN_NAME)
    ap.add_argument("--ledger", type=Path, default=LEDGER_PATH)
    ap.add_argument("--download-to", type=Path, default=FINAL_LOCAL_DIR)
    ap.add_argument("--hard-cap-usd", type=float, default=3.50)
    ap.add_argument("--interval", type=int, default=45)
    ap.add_argument("--smoke-test", action="store_true", help="Run 10-step pretrain + 6-step SFT live Cloud TPU verification (~$0.08)")
    ap.add_argument("--allow-single-chip", action="store_true", help="Allow fallback to 1-chip serving TPUs")
    ap.add_argument("--approve-paid-gcp", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.dry_run:
        print(json.dumps(dict(action=args.action, project=args.project,
                              campaign=f"{args.bucket.rstrip('/')}/{args.campaign_name}",
                              smoke_test=args.smoke_test,
                              phases=phases(smoke_test=args.smoke_test),
                              ledger=str(args.ledger), dry_run=True), indent=2))
        return 0
    require_paid_approval(args)
    if args.action == "stage":
        stage_inputs_ipv4(args)
        return 0
    if args.action == "stage-code":
        stage_code_only_ipv4(args)
        return 0
    return run_watchdog(args)


if __name__ == "__main__":
    raise SystemExit(main())
