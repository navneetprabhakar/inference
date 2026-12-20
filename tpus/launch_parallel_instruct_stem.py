"""Parallel Cloud TPU Spot (`2x v5litepod-4`) stage & watchdog launcher for:
  - `ganesh-instruct-tpu-v2` (`datasets/reusable_instruct_v2/packed_sft`, starting from `runs/instruct_v1_base_bf16`)
  - `ganesh-stem-tpu-comp-v3` (`datasets/reusable_stem_v3/{pretrain,sft}`, starting from `checkpoints/ganesh-stem-360m-comp-v2`)

Reuses already-staged `cpython-3.12-linux.tar.gz`, `tpus_site_py312.tar.gz`, and `tpus_code.tar.gz` via
server-side GCS copy (`0 MB` re-upload of Linux runtime bundles).
"""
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

from .tpu_campaign import (
    DEFAULT_BUCKET,
    DEFAULT_PROJECT,
    TPUSafetyError,
    package_tpus_code,
    phase_spec,
    require_paid_approval,
    run_cmd,
)
from .watchdog import watch

ROOT = Path(__file__).resolve().parents[1]
BATCH_SIZE = 2
GLOBAL_ACCUM = 32
GLOBAL_WINDOWS = BATCH_SIZE * GLOBAL_ACCUM

US_V5E_ZONES_A = (
    "us-east1-c", "us-west1-c", "us-south1-a", "us-east1-b",
    "us-south1-b", "us-central1-a", "us-west4-a", "us-west4-b",
)
US_V5E_ZONES_B = (
    "us-east1-c", "us-west1-c", "us-south1-a", "us-east1-b",
    "us-south1-b", "us-central1-a", "us-west4-a", "us-west4-b",
)
US_V6E_ZONES = (
    "us-west1-c", "us-central1-a", "us-central1-c", "us-east4-a",
    "us-south1-c", "us-south1-ai1b", "us-east1-d", "us-central1-b",
    "us-east5-b", "us-south1-a",
) * 3
INSERTED_34L_INDICES = "6,9,12,15,18,21,24,27,30,32"


def _fresh_tok() -> str:
    return run_cmd(["gcloud", "auth", "print-access-token"], timeout=30).stdout.strip()


def _upload_file_ipv4(bucket: str, local_p: Path, gcs_key: str) -> None:
    tok = _fresh_tok()
    want = local_p.stat().st_size
    with local_p.open("rb") as stream:
        digest = base64.b64encode(hashlib.file_digest(stream, "md5").digest()).decode()

    def remote_md5(key: str):
        enc = urllib.parse.quote(key, safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{enc}"
        res = run_cmd(["curl", "-4", "--http1.1", "-sS", "-H", f"Authorization: Bearer {tok}", url], timeout=30, check=False)
        if res.returncode == 0:
            try:
                return json.loads(res.stdout).get("md5Hash")
            except Exception:
                return -1
        return -1

    if remote_md5(gcs_key) == digest:
        print(f"[stage] Cached gs://{bucket}/{gcs_key} ({want / (1024**2):.1f} MiB)", flush=True)
        return

    chunk_bytes = 24 * 1024 * 1024

    def _post_bytes(raw_b: bytes, key: str) -> dict:
        part_md5 = base64.b64encode(hashlib.md5(raw_b).digest()).decode()
        if remote_md5(key) == part_md5:
            return {"md5Hash": part_md5, "size": len(raw_b)}
        enc_k = urllib.parse.quote(key, safe="")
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
            raise TPUSafetyError(f"IPv4 chunk upload failed for {key}")
        finally:
            tp.unlink(missing_ok=True)

    if want <= chunk_bytes:
        meta = _post_bytes(local_p.read_bytes(), gcs_key)
        if meta.get("md5Hash") != digest:
            raise TPUSafetyError(f"MD5 mismatch for {gcs_key}")
        print(f"[stage] Uploaded {gcs_key} ({want / (1024**2):.1f} MiB)", flush=True)
        return

    n_parts = (want + chunk_bytes - 1) // chunk_bytes
    if n_parts > 32:
        chunk_bytes = (want + 31) // 32
        n_parts = (want + chunk_bytes - 1) // chunk_bytes
    raw = local_p.read_bytes()
    parent = gcs_key.rsplit("/", 1)[0]
    safe_base = gcs_key.replace("/", "_")
    part_keys = [f"{parent}/_tmp_parts/{safe_base}.p{i:02d}" for i in range(n_parts)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda i: _post_bytes(raw[i * chunk_bytes : (i + 1) * chunk_bytes], part_keys[i]), range(n_parts)))
    enc_dest = urllib.parse.quote(gcs_key, safe="")
    comp_url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{enc_dest}/compose"
    body = json.dumps({"destination": {"contentType": "application/octet-stream"}, "sourceObjects": [{"name": k} for k in part_keys]})
    rc = run_cmd(
        ["curl", "-4", "--http1.1", "-sS", "--fail", "-H", "Expect:", "-X", "POST",
         "-H", f"Authorization: Bearer {tok}", "-H", "Content-Type: application/json",
         "-d", body, comp_url],
        timeout=60,
    )
    if int(json.loads(rc.stdout).get("size", -1)) != want:
        raise TPUSafetyError(f"Composed size mismatch for {gcs_key}")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda k: run_cmd(["curl", "-4", "--http1.1", "-sS", "-X", "DELETE", "-H", f"Authorization: Bearer {tok}", f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{urllib.parse.quote(k, safe='')}"], timeout=30, check=False), part_keys))
    print(f"[stage] Composed {gcs_key} ({want / (1024**2):.1f} MiB, {n_parts} parts)", flush=True)


def _server_side_copy_archives(
    bucket: str,
    dst_campaign: str,
    src_campaign: str = "ganesh-stem-tpu-comp-v2",
    *,
    fresh_tpus_code: bool = False,
) -> None:
    tok = _fresh_tok()
    names = ("cpython-3.12-linux.tar.gz", "tpus_site_py312.tar.gz") if fresh_tpus_code else (
        "cpython-3.12-linux.tar.gz", "tpus_site_py312.tar.gz", "tpus_code.tar.gz"
    )
    for name in names:
        src_obj = urllib.parse.quote(f"{src_campaign}/inputs/{name}", safe="")
        dst_obj = urllib.parse.quote(f"{dst_campaign}/inputs/{name}", safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{src_obj}/copyTo/b/{bucket}/o/{dst_obj}"
        run_cmd(
            ["curl", "-4", "--http1.1", "-sS", "--fail", "-H", "Expect:", "-X", "POST",
             "-H", f"Authorization: Bearer {tok}", "-H", "Content-Length: 0", url],
            timeout=60,
        )
        print(f"[stage] Server-copied {name} -> {dst_campaign}/inputs/{name}", flush=True)
    if fresh_tpus_code:
        code_tar = ROOT / "vendor_tpu/tpus_code.tar.gz"
        code_tar.parent.mkdir(parents=True, exist_ok=True)
        sha = package_tpus_code(code_tar)
        _upload_file_ipv4(bucket, code_tar, f"{dst_campaign}/inputs/tpus_code.tar.gz")
        print(f"[stage] Packaged & uploaded fresh tpus_code.tar.gz (sha256={sha[:12]}...)", flush=True)


def _try_server_copy_sft_from_v5(bucket: str, dst_campaign: str, src_campaign: str = "ganesh-stem-tpu-unified-v5") -> bool:
    tok = _fresh_tok()
    for rel in ("manifest.json", "train/sft_00000.sft", "val/sft_00000.sft"):
        src_obj = urllib.parse.quote(f"{src_campaign}/inputs/sft/{rel}", safe="")
        dst_obj = urllib.parse.quote(f"{dst_campaign}/inputs/sft/{rel}", safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{src_obj}/copyTo/b/{bucket}/o/{dst_obj}"
        res = run_cmd(
            ["curl", "-4", "--http1.1", "-sS", "--fail", "-H", "Expect:", "-X", "POST",
             "-H", f"Authorization: Bearer {tok}", "-H", "Content-Length: 0", url],
            timeout=60,
            check=False,
        )
        if res.returncode != 0:
            return False
    print(f"[stage] Server-copied 6-pillar SFT shards from {src_campaign} -> {dst_campaign}", flush=True)
    return True


def _try_server_copy_base_model(bucket: str, src_campaign: str, dst_campaign: str) -> bool:
    tok = _fresh_tok()
    for fn in ("config.json", "metadata.json", "model.safetensors"):
        src_obj = urllib.parse.quote(f"{src_campaign}/inputs/base_model/{fn}", safe="")
        dst_obj = urllib.parse.quote(f"{dst_campaign}/inputs/base_model/{fn}", safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{src_obj}/copyTo/b/{bucket}/o/{dst_obj}"
        res = run_cmd(
            ["curl", "-4", "--http1.1", "-sS", "--fail", "-H", "Expect:", "-X", "POST",
             "-H", f"Authorization: Bearer {tok}", "-H", "Content-Length: 0", url],
            timeout=60,
            check=False,
        )
        if res.returncode != 0:
            return False
    print(f"[stage] Server-copied clean 15.39B base_model from {src_campaign} -> {dst_campaign}", flush=True)
    return True


def instruct_phases() -> list[dict]:
    m = json.loads((ROOT / "datasets/reusable_instruct_v2/packed_sft/manifest.json").read_text(encoding="utf-8"))
    # 2 full cosine epochs over the reusable 24.6k-dialogue instruct pack
    steps = max(24, (int(m["splits"]["train"]["windows"]) * 2) // GLOBAL_WINDOWS)
    return [
        phase_spec(
            "sft", "cosine", steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            1.5e-5, save_every=steps, eval_every=max(12, steps // 2),
            allow_sft_epochs=True, data="sft", weight_decay=0.01,
        )
    ]


def stem_v3_phases() -> list[dict]:
    pt_m = json.loads((ROOT / "datasets/reusable_stem_v3/pretrain/manifest.json").read_text(encoding="utf-8"))
    sft_m = json.loads((ROOT / "datasets/reusable_stem_v3/sft/manifest.json").read_text(encoding="utf-8"))
    pt_steps = max(16, int(pt_m["train_windows"]) // GLOBAL_WINDOWS)
    sft_steps = max(16, int(sft_m["splits"]["train"]["windows"]) // GLOBAL_WINDOWS)
    return [
        phase_spec(
            "pretrain", "wsd", pt_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            1.5e-5, save_every=pt_steps, eval_every=max(20, pt_steps // 2),
            data="pretrain", weight_decay=0.01,
        ),
        phase_spec(
            "sft", "cosine", sft_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            1.5e-5, save_every=sft_steps, eval_every=max(20, sft_steps // 2),
            data="sft", weight_decay=0.01,
        ),
    ]


def unified_instruct_v3_phases() -> list[dict]:
    m = json.loads((ROOT / "datasets/unified_instruct_v3/packed_sft/manifest.json").read_text(encoding="utf-8"))
    # 3 cosine epochs from clean 0%-SFT 15.39B trunk (`lr=2.5e-5`, `weight_decay=0.01`)
    steps = max(32, (int(m["splits"]["train"]["windows"]) * 3) // GLOBAL_WINDOWS)
    return [
        phase_spec(
            "sft", "cosine", steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.5e-5, save_every=steps, eval_every=max(16, steps // 2),
            allow_sft_epochs=True, data="sft", weight_decay=0.01,
        )
    ]


def unified_stem_v4_phases() -> list[dict]:
    pt_m = json.loads((ROOT / "datasets/unified_stem_v4/pretrain/manifest.json").read_text(encoding="utf-8"))
    sft_m = json.loads((ROOT / "datasets/unified_stem_v4/sft/manifest.json").read_text(encoding="utf-8"))
    pt_steps = max(32, int(pt_m["train_windows"]) // GLOBAL_WINDOWS)
    # 1 clean zero-replay cosine pass over 125,714 quota-locked & length-gated STEM SFT rows (13,929 windows = 217 steps)
    sft_steps = max(32, int(sft_m["splits"]["train"]["windows"]) // GLOBAL_WINDOWS)
    return [
        phase_spec(
            "pretrain", "wsd", pt_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.0e-5, save_every=pt_steps, eval_every=max(32, pt_steps // 2),
            data="pretrain", weight_decay=0.01,
        ),
        phase_spec(
            "sft", "cosine", sft_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.0e-5, save_every=sft_steps, eval_every=max(32, sft_steps // 2),
            allow_sft_epochs=False, data="sft", weight_decay=0.01,
        ),
    ]


def stem_497m_v3_v6e_phases() -> list[dict]:
    """`497.1M` (`34L`) Stage-1C `2.00B` Zero-FineWeb Pure-Domain Cooldown (`6e-5 -> 6e-6`) + `1.5`-Epoch Bug-C1-Fixed SFT."""
    pt_m = json.loads((ROOT / "datasets/shared_v3_360m_497m/stage1c_pure_cooldown/manifest.json").read_text(encoding="utf-8"))
    sft_m = json.loads((ROOT / "datasets/shared_v3_360m_497m/stem_sft_v3/manifest.json").read_text(encoding="utf-8"))
    pt_steps = min(7630, int(pt_m["train_windows"]) // GLOBAL_WINDOWS)
    decay_steps = int(round(pt_steps * 0.70))
    sft_1ep = max(64, int(sft_m["splits"]["train"]["windows"]) // GLOBAL_WINDOWS)
    sft_steps = int(round(sft_1ep * 1.5))
    return [
        phase_spec(
            "pretrain", "wsd", pt_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            6.0e-5, save_every=500, eval_every=500,
            data="stage1c_pure_cooldown", weight_decay=0.01,
            phase_name="pretrain", warmup=200, decay=decay_steps, export_bf16=True,
        ),
        phase_spec(
            "sft", "cosine", sft_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.2e-5, save_every=max(100, sft_steps // 4), eval_every=max(100, sft_steps // 4),
            allow_sft_epochs=True, data="stem_sft_v3", weight_decay=0.01,
            phase_name="sft", init_from_phase="pretrain", export_bf16=True,
        ),
    ]


def fleet_360m_v4_v6e_phases() -> list[dict]:
    """`360.8M` (`24L`) Unified Fleet Upgrade: Stage-1C `2.00B` (`15.39B -> 17.39B` base) -> branches `stem_sft` AND `instruct_sft` cleanly from `pretrain`."""
    pt_m = json.loads((ROOT / "datasets/shared_v3_360m_497m/stage1c_pure_cooldown/manifest.json").read_text(encoding="utf-8"))
    stem_m = json.loads((ROOT / "datasets/shared_v3_360m_497m/stem_sft_v3/manifest.json").read_text(encoding="utf-8"))
    inst_m = json.loads((ROOT / "datasets/shared_v3_360m_497m/instruct_sft_v4/manifest.json").read_text(encoding="utf-8"))
    pt_steps = min(7630, int(pt_m["train_windows"]) // GLOBAL_WINDOWS)
    decay_steps = int(round(pt_steps * 0.70))
    stem_1ep = max(64, int(stem_m["splits"]["train"]["windows"]) // GLOBAL_WINDOWS)
    stem_steps = int(round(stem_1ep * 1.5))
    inst_steps = max(64, int(inst_m["splits"]["train"]["windows"]) // GLOBAL_WINDOWS)
    return [
        phase_spec(
            "pretrain", "wsd", pt_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            6.0e-5, save_every=500, eval_every=500,
            data="stage1c_pure_cooldown", weight_decay=0.01,
            phase_name="pretrain", warmup=200, decay=decay_steps, export_bf16=True,
        ),
        phase_spec(
            "sft", "cosine", stem_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.2e-5, save_every=max(100, stem_steps // 4), eval_every=max(100, stem_steps // 4),
            allow_sft_epochs=True, data="stem_sft_v3", weight_decay=0.01,
            phase_name="stem_sft", init_from_phase="pretrain", export_bf16=True,
        ),
        phase_spec(
            "sft", "cosine", inst_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.0e-5, save_every=max(64, inst_steps // 2), eval_every=max(64, inst_steps // 2),
            allow_sft_epochs=False, data="instruct_sft_v4", weight_decay=0.01,
            phase_name="instruct_sft", init_from_phase="pretrain", export_bf16=True,
        ),
    ]


def stem_497m_10b_v2_lr8e5_phases() -> list[dict]:
    """Choice-A hot-pivot from `step-00011000`: exact zero-replay continuation (`window_offset=704000`) at `lr=8.0e-5 -> 8.0e-6`."""
    j_m = json.loads((ROOT / "datasets/stem_497m_dense_10b_v1/joint_pretrain/manifest.json").read_text(encoding="utf-8"))
    sft_m = json.loads((ROOT / "datasets/stem_497m_dense_10b_v1/sft/manifest.json").read_text(encoding="utf-8"))
    consumed_steps = 11_000
    win_offset = consumed_steps * GLOBAL_WINDOWS  # 704,000 windows already consumed in v1
    rem_steps = min(33_569 - consumed_steps, (int(j_m["train_windows"]) - win_offset) // GLOBAL_WINDOWS)  # 22,569 steps = 5.916B unseen tok
    decay_steps = int(round(rem_steps * 0.35))  # 7,899 steps (35% WSD cooldown 8.0e-5 -> 8.0e-6)
    sft_steps = max(64, int(sft_m["splits"]["train"]["windows"]) // GLOBAL_WINDOWS)  # 731 steps
    return [
        phase_spec(
            "pretrain", "wsd", rem_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            8.0e-5, save_every=500, eval_every=500,
            data="joint_pretrain", weight_decay=0.01,
            phase_name="pretrain", warmup=300, decay=decay_steps, window_offset=win_offset,
        ),
        phase_spec(
            "sft", "cosine", sft_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.0e-5, save_every=max(100, sft_steps // 4), eval_every=max(100, sft_steps // 4),
            allow_sft_epochs=False, data="sft", weight_decay=0.01,
            phase_name="sft",
        ),
    ]


def stem_497m_10b_v6e8_phases() -> list[dict]:
    w_m = json.loads((ROOT / "datasets/stem_497m_dense_10b_v1/warmup_pretrain/manifest.json").read_text(encoding="utf-8"))
    j_m = json.loads((ROOT / "datasets/stem_497m_dense_10b_v1/joint_pretrain/manifest.json").read_text(encoding="utf-8"))
    sft_m = json.loads((ROOT / "datasets/stem_497m_dense_10b_v1/sft/manifest.json").read_text(encoding="utf-8"))
    w_steps = min(2288, int(w_m["train_windows"]) // GLOBAL_WINDOWS)
    j_steps = min(33569, int(j_m["train_windows"]) // GLOBAL_WINDOWS)
    sft_steps = max(64, int(sft_m["splits"]["train"]["windows"]) // GLOBAL_WINDOWS)
    return [
        phase_spec(
            "pretrain", "wsd", w_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            1.0e-4, save_every=500, eval_every=500,
            data="warmup_pretrain", weight_decay=0.01,
            phase_name="warmup", train_only_layers=INSERTED_34L_INDICES,
        ),
        phase_spec(
            "pretrain", "wsd", j_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.0e-5, save_every=500, eval_every=500,
            data="joint_pretrain", weight_decay=0.01,
            phase_name="pretrain",
        ),
        phase_spec(
            "sft", "cosine", sft_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.0e-5, save_every=max(100, sft_steps // 4), eval_every=max(100, sft_steps // 4),
            allow_sft_epochs=False, data="sft", weight_decay=0.01,
            phase_name="sft",
        ),
    ]


def stem_497m_v6e_phases() -> list[dict]:
    w_m = json.loads((ROOT / "datasets/stem_497m_v6e_v1/warmup_pretrain/manifest.json").read_text(encoding="utf-8"))
    j_m = json.loads((ROOT / "datasets/stem_497m_v6e_v1/joint_pretrain/manifest.json").read_text(encoding="utf-8"))
    sft_m = json.loads((ROOT / "datasets/unified_stem_v5/sft/manifest.json").read_text(encoding="utf-8"))
    w_steps = min(762, int(w_m["train_windows"]) // GLOBAL_WINDOWS)
    j_steps = min(2288, int(j_m["train_windows"]) // GLOBAL_WINDOWS)
    sft_steps = max(32, int(sft_m["splits"]["train"]["windows"]) // GLOBAL_WINDOWS)
    return [
        phase_spec(
            "pretrain", "wsd", w_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            1.0e-4, save_every=250, eval_every=250,
            data="warmup_pretrain", weight_decay=0.01,
            phase_name="warmup", train_only_layers=INSERTED_34L_INDICES,
        ),
        phase_spec(
            "pretrain", "wsd", j_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.0e-5, save_every=250, eval_every=250,
            data="joint_pretrain", weight_decay=0.01,
            phase_name="pretrain",
        ),
        phase_spec(
            "sft", "cosine", sft_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.0e-5, save_every=max(32, sft_steps // 2), eval_every=max(32, sft_steps // 2),
            allow_sft_epochs=False, data="sft", weight_decay=0.01,
            phase_name="sft",
        ),
    ]
def unified_stem_v5_phases() -> list[dict]:
    pt_m = json.loads((ROOT / "datasets/unified_stem_v5/pretrain/manifest.json").read_text(encoding="utf-8"))
    sft_m = json.loads((ROOT / "datasets/unified_stem_v5/sft/manifest.json").read_text(encoding="utf-8"))
    pt_steps = max(32, int(pt_m["train_windows"]) // GLOBAL_WINDOWS)
    sft_steps = max(32, int(sft_m["splits"]["train"]["windows"]) // GLOBAL_WINDOWS)
    return [
        phase_spec(
            "pretrain", "wsd", pt_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.0e-5, save_every=min(250, pt_steps), eval_every=min(250, max(32, pt_steps // 2)),
            data="pretrain", weight_decay=0.01,
        ),
        phase_spec(
            "sft", "cosine", sft_steps, 4096, BATCH_SIZE, GLOBAL_ACCUM,
            2.0e-5, save_every=min(125, sft_steps), eval_every=max(32, sft_steps // 2),
            allow_sft_epochs=False, data="sft", weight_decay=0.01,
        ),
    ]


def stage_target(args) -> None:
    bucket = args.bucket.replace("gs://", "").strip("/")
    clean_bf16 = ROOT / "runs/clean_base_15b_bf16"
    clean_base = clean_bf16 if (clean_bf16 / "model.safetensors").is_file() else (ROOT / "checkpoints/ganesh-base-360m-pretrained-v3-4b")
    if args.target == "stem_497m_v3_v6e":
        camp = "ganesh-stem-497m-v3"
        src_camp = "ganesh-stem-497m-10b-v2"
        snap_src = (
            f"gs://{bucket}/{src_camp}/runs/9398520b60bf425dbeb8920d000329bf/"
            "finished/pretrain/ganesh-tpu-5b72f67d641e49c6991c1ecf4db1ab4c/"
            "step-00022569-11d574a85dec46889d0a931883f7334a"
        )
        _server_side_copy_archives(bucket, camp, src_campaign=src_camp, fresh_tpus_code=True)
        for fn in ("config.json", "metadata.json", "model.safetensors"):
            run_cmd(["gcloud", "storage", "cp", f"{snap_src}/{fn}", f"gs://{bucket}/{camp}/inputs/base_model/{fn}"], timeout=600)
            print(f"[stage] Server-copied 497M pretrain step-00022569/{fn} -> {camp}/inputs/base_model/{fn} (0 MB local upload)", flush=True)
        for sub_local, sub_gcs in (
            (ROOT / "datasets/shared_v3_360m_497m/stage1c_pure_cooldown", "stage1c_pure_cooldown"),
            (ROOT / "datasets/shared_v3_360m_497m/stem_sft_v3", "stem_sft_v3"),
        ):
            for p in sorted(sub_local.rglob("*")):
                if p.is_file():
                    _upload_file_ipv4(bucket, p, f"{camp}/inputs/{sub_gcs}/{p.relative_to(sub_local).as_posix()}")
    elif args.target == "fleet_360m_v4_v6e":
        camp = "ganesh-fleet-360m-v4"
        _server_side_copy_archives(bucket, camp, src_campaign="ganesh-stem-497m-v3", fresh_tpus_code=True)
        if not _try_server_copy_base_model(bucket, "ganesh-stem-tpu-unified-v5", camp):
            for fn in ("config.json", "metadata.json", "model.safetensors"):
                _upload_file_ipv4(bucket, clean_base / fn, f"{camp}/inputs/base_model/{fn}")
        # Server-side GCS copy of the shared 2.00B Stage-1C and STEM SFT v3 shards (`0 MB` duplicate local upload!)
        for sub_gcs in ("stage1c_pure_cooldown", "stem_sft_v3"):
            run_cmd(
                ["gcloud", "storage", "cp", "-r", f"gs://{bucket}/ganesh-stem-497m-v3/inputs/{sub_gcs}", f"gs://{bucket}/{camp}/inputs/"],
                timeout=1800,
            )
            print(f"[stage] Server-copied ganesh-stem-497m-v3/inputs/{sub_gcs} -> {camp}/inputs/{sub_gcs} (0 MB local upload)", flush=True)
        inst_local = ROOT / "datasets/shared_v3_360m_497m/instruct_sft_v4"
        for p in sorted(inst_local.rglob("*")):
            if p.is_file():
                _upload_file_ipv4(bucket, p, f"{camp}/inputs/instruct_sft_v4/{p.relative_to(inst_local).as_posix()}")
    elif args.target == "stem_497m_10b_v2_lr8e5":
        camp = "ganesh-stem-497m-10b-v2"
        src_camp = "ganesh-stem-497m-10b-v1"
        snap_src = (
            f"gs://{bucket}/{src_camp}/runs/65e469cb46b3403992762abea2dd5e69/"
            "snapshots/pretrain/ganesh-tpu-39f29bbc8edb4551965f77f6a505687e/"
            "step-00011000-1db17b13fbcc44de852c43b3b0ac6c6f"
        )
        _server_side_copy_archives(bucket, camp, src_campaign=src_camp, fresh_tpus_code=True)
        for fn in ("config.json", "metadata.json", "model.safetensors"):
            run_cmd(["gcloud", "storage", "cp", f"{snap_src}/{fn}", f"gs://{bucket}/{camp}/inputs/base_model/{fn}"], timeout=600)
            print(f"[stage] Server-copied step-00011000/{fn} -> {camp}/inputs/base_model/{fn}", flush=True)
        for sub_gcs in ("joint_pretrain", "sft"):
            run_cmd(
                ["gcloud", "storage", "cp", "-r", f"gs://{bucket}/{src_camp}/inputs/{sub_gcs}", f"gs://{bucket}/{camp}/inputs/"],
                timeout=1800,
            )
            print(f"[stage] Server-copied {src_camp}/inputs/{sub_gcs} -> {camp}/inputs/{sub_gcs} (0 MB local upload)", flush=True)
    elif args.target == "stem_497m_10b_v6e8":
        camp = "ganesh-stem-497m-10b-v1"
        _server_side_copy_archives(bucket, camp, src_campaign="ganesh-stem-tpu-unified-v5", fresh_tpus_code=True)
        if not _try_server_copy_base_model(bucket, "ganesh-stem-497m-v6e-v1", camp):
            up_base = ROOT / "runs/upcycled_base_34l_497m_bf16"
            for fn in ("config.json", "metadata.json", "model.safetensors"):
                _upload_file_ipv4(bucket, up_base / fn, f"{camp}/inputs/base_model/{fn}")
        for sub_local, sub_gcs in (
            (ROOT / "datasets/stem_497m_dense_10b_v1/warmup_pretrain", "warmup_pretrain"),
            (ROOT / "datasets/stem_497m_dense_10b_v1/joint_pretrain", "joint_pretrain"),
            (ROOT / "datasets/stem_497m_dense_10b_v1/sft", "sft"),
        ):
            for p in sorted(sub_local.rglob("*")):
                if p.is_file():
                    _upload_file_ipv4(bucket, p, f"{camp}/inputs/{sub_gcs}/{p.relative_to(sub_local).as_posix()}")
    elif args.target == "stem_497m_v6e":
        camp = "ganesh-stem-497m-v6e-v1"
        _server_side_copy_archives(bucket, camp, src_campaign="ganesh-stem-tpu-unified-v5", fresh_tpus_code=True)
        up_base = ROOT / "runs/upcycled_base_34l_497m_bf16"
        for fn in ("config.json", "metadata.json", "model.safetensors"):
            _upload_file_ipv4(bucket, up_base / fn, f"{camp}/inputs/base_model/{fn}")
        for sub_local, sub_gcs in (
            (ROOT / "datasets/stem_497m_v6e_v1/warmup_pretrain", "warmup_pretrain"),
            (ROOT / "datasets/stem_497m_v6e_v1/joint_pretrain", "joint_pretrain"),
        ):
            for p in sorted(sub_local.rglob("*")):
                if p.is_file():
                    _upload_file_ipv4(bucket, p, f"{camp}/inputs/{sub_gcs}/{p.relative_to(sub_local).as_posix()}")
        if not _try_server_copy_sft_from_v5(bucket, camp):
            sft_dir = ROOT / "datasets/unified_stem_v5/sft"
            for p in sorted(sft_dir.rglob("*")):
                if p.is_file():
                    _upload_file_ipv4(bucket, p, f"{camp}/inputs/sft/{p.relative_to(sft_dir).as_posix()}")
    elif args.target == "unified_instruct_v3":
        camp = "ganesh-instruct-tpu-unified-v3"
        _server_side_copy_archives(bucket, camp)
        if not _try_server_copy_base_model(bucket, "ganesh-stem-tpu-unified-v4", camp):
            for fn in ("config.json", "metadata.json", "model.safetensors"):
                _upload_file_ipv4(bucket, clean_base / fn, f"{camp}/inputs/base_model/{fn}")
        sft_dir = ROOT / "datasets/unified_instruct_v3/packed_sft"
        for p in sorted(sft_dir.rglob("*")):
            if p.is_file():
                _upload_file_ipv4(bucket, p, f"{camp}/inputs/sft/{p.relative_to(sft_dir).as_posix()}")
    elif args.target == "unified_stem_v5":
        camp = "ganesh-stem-tpu-unified-v5"
        _server_side_copy_archives(bucket, camp)
        if not _try_server_copy_base_model(bucket, "ganesh-instruct-tpu-unified-v3", camp):
            for fn in ("config.json", "metadata.json", "model.safetensors"):
                _upload_file_ipv4(bucket, clean_base / fn, f"{camp}/inputs/base_model/{fn}")
        for sub_local, sub_gcs in ((ROOT / "datasets/unified_stem_v5/pretrain", "pretrain"),
                                   (ROOT / "datasets/unified_stem_v5/sft", "sft")):
            for p in sorted(sub_local.rglob("*")):
                if p.is_file():
                    _upload_file_ipv4(bucket, p, f"{camp}/inputs/{sub_gcs}/{p.relative_to(sub_local).as_posix()}")
    elif args.target == "unified_stem_v4":
        camp = "ganesh-stem-tpu-unified-v4"
        _server_side_copy_archives(bucket, camp)
        if not _try_server_copy_base_model(bucket, "ganesh-instruct-tpu-unified-v3", camp):
            for fn in ("config.json", "metadata.json", "model.safetensors"):
                _upload_file_ipv4(bucket, clean_base / fn, f"{camp}/inputs/base_model/{fn}")
        for sub_local, sub_gcs in ((ROOT / "datasets/unified_stem_v4/pretrain", "pretrain"),
                                   (ROOT / "datasets/unified_stem_v4/sft", "sft")):
            for p in sorted(sub_local.rglob("*")):
                if p.is_file():
                    _upload_file_ipv4(bucket, p, f"{camp}/inputs/{sub_gcs}/{p.relative_to(sub_local).as_posix()}")
    elif args.target == "instruct":
        camp = "ganesh-instruct-tpu-v2"
        _server_side_copy_archives(bucket, camp)
        base_dir = ROOT / "runs/instruct_v1_base_bf16"
        for fn in ("config.json", "metadata.json", "model.safetensors"):
            _upload_file_ipv4(bucket, base_dir / fn, f"{camp}/inputs/base_model/{fn}")
        sft_dir = ROOT / "datasets/reusable_instruct_v2/packed_sft"
        for p in sorted(sft_dir.rglob("*")):
            if p.is_file():
                _upload_file_ipv4(bucket, p, f"{camp}/inputs/sft/{p.relative_to(sft_dir).as_posix()}")
    else:
        camp = "ganesh-stem-tpu-comp-v3"
        _server_side_copy_archives(bucket, camp)
        base_dir = ROOT / "checkpoints/ganesh-stem-360m-comp-v2"
        for fn in ("config.json", "metadata.json", "model.safetensors"):
            _upload_file_ipv4(bucket, base_dir / fn, f"{camp}/inputs/base_model/{fn}")
        for sub_local, sub_gcs in ((ROOT / "datasets/reusable_stem_v3/pretrain", "pretrain"),
                                   (ROOT / "datasets/reusable_stem_v3/sft", "sft")):
            for p in sorted(sub_local.rglob("*")):
                if p.is_file():
                    _upload_file_ipv4(bucket, p, f"{camp}/inputs/{sub_gcs}/{p.relative_to(sub_local).as_posix()}")
    print(json.dumps({"staged_target": args.target, "campaign": f"gs://{bucket}/{camp}"}), flush=True)


def _target_spec(target: str):
    if target == "stem_497m_v3_v6e":
        v6e_4_zones_a = ["us-east1-d", "us-east5-b", "us-central1-a", "us-central1-b", "us-south1-c", "us-west1-c", "us-south1-a"]
        v5e_4_zones = list(dict.fromkeys(["us-east1-c", *US_V5E_ZONES_B, *US_V5E_ZONES_A]))
        return (
            "ganesh-stem-497m-v3",
            ROOT / "runs/tpu_stem_497m_v3_ledger.json",
            ROOT / "checkpoints/ganesh-stem-497m-v3-sft",
            [
                ("v6e-4", v6e_4_zones_a * 2),
                ("v5litepod-4", v5e_4_zones),
                ("v6e-4", v6e_4_zones_a * 2),
            ],
            stem_497m_v3_v6e_phases(),
        )
    if target == "fleet_360m_v4_v6e":
        # Offset starting zone (`us-east5-b` / `us-central1-a` first) so 497.1M and 360.8M allocate 2 parallel v6e-4 nodes simultaneously!
        v6e_4_zones_b = ["us-east5-b", "us-central1-a", "us-central1-b", "us-south1-c", "us-west1-c", "us-east1-d", "us-south1-a"]
        v5e_4_zones = list(dict.fromkeys(["us-east1-c", *US_V5E_ZONES_A, *US_V5E_ZONES_B]))
        return (
            "ganesh-fleet-360m-v4",
            ROOT / "runs/tpu_fleet_360m_v4_ledger.json",
            ROOT / "checkpoints/ganesh-instruct-360m-v4-sft",
            [
                ("v6e-4", v6e_4_zones_b * 2),
                ("v5litepod-4", v5e_4_zones),
                ("v6e-4", v6e_4_zones_b * 2),
            ],
            fleet_360m_v4_v6e_phases(),
        )
    if target == "stem_497m_10b_v2_lr8e5":
        v6e_8_zones = ["us-central1-a", "us-east1-d", "us-central1-b", "us-east5-b", "us-south1-c"]
        v6e_4_zones = [z for z in US_V6E_ZONES[:10] if z != "us-east4-a"]
        # Prioritize us-east1-c first on v5litepod-4 where our 4-chip slice just freed!
        v5e_4_zones = list(dict.fromkeys(["us-east1-c", *US_V5E_ZONES_B, *US_V5E_ZONES_A]))
        return (
            "ganesh-stem-497m-10b-v2",
            ROOT / "runs/tpu_stem_497m_10b_v2_ledger.json",
            ROOT / "checkpoints/ganesh-stem-497m-10b-sft",
            [
                ("v5litepod-4", ["us-east1-c"]),
                ("v6e-4", v6e_4_zones),
                ("v5litepod-4", v5e_4_zones),
                ("v6e-8", v6e_8_zones),
                ("v6e-4", v6e_4_zones),
                ("v5litepod-4", v5e_4_zones),
                ("v6e-4", v6e_4_zones),
                ("v5litepod-4", v5e_4_zones),
            ],
            stem_497m_10b_v2_lr8e5_phases(),
        )
    if target == "stem_497m_10b_v6e8":
        v6e_8_zones = ["us-central1-a", "us-east1-d", "us-central1-b", "us-east5-b", "us-south1-c"]
        v6e_4_zones = [z for z in US_V6E_ZONES[:10] if z != "us-east4-a"]
        v5e_4_zones = list(dict.fromkeys([*US_V5E_ZONES_B, *US_V5E_ZONES_A]))
        return (
            "ganesh-stem-497m-10b-v1",
            ROOT / "runs/tpu_stem_497m_10b_v1_ledger.json",
            ROOT / "checkpoints/ganesh-stem-497m-10b-sft",
            [
                ("v6e-8", v6e_8_zones),
                ("v6e-4", v6e_4_zones),
                ("v5litepod-4", v5e_4_zones),
                ("v6e-4", v6e_4_zones),
                ("v5litepod-4", v5e_4_zones),
                ("v6e-4", v6e_4_zones),
                ("v5litepod-4", v5e_4_zones),
            ],
            stem_497m_10b_v6e8_phases(),
        )
    if target == "stem_497m_v6e":
        return (
            "ganesh-stem-497m-v6e-v1",
            ROOT / "runs/tpu_stem_497m_v6e_v1_ledger.json",
            ROOT / "checkpoints/ganesh-stem-497m-v1",
            [("v6e-4", US_V6E_ZONES)],
            stem_497m_v6e_phases(),
        )
    if target == "unified_instruct_v3":
        return (
            "ganesh-instruct-tpu-unified-v3",
            ROOT / "runs/tpu_unified_instruct_v3_ledger.json",
            ROOT / "checkpoints/ganesh-instruct-360m-unified-v3-sft",
            [("v5litepod-4", US_V5E_ZONES_A)],
            unified_instruct_v3_phases(),
        )
    if target == "unified_stem_v5":
        return (
            "ganesh-stem-tpu-unified-v5",
            ROOT / "runs/tpu_unified_stem_v5_ledger.json",
            ROOT / "checkpoints/ganesh-stem-360m-unified-v5-sft",
            [("v5litepod-4", US_V5E_ZONES_B)],
            unified_stem_v5_phases(),
        )
    if target == "unified_stem_v4":
        return (
            "ganesh-stem-tpu-unified-v4",
            ROOT / "runs/tpu_unified_stem_v4_ledger.json",
            ROOT / "checkpoints/ganesh-stem-360m-unified-v4-sft",
            [("v5litepod-4", US_V5E_ZONES_B)],
            unified_stem_v4_phases(),
        )
    if target == "instruct":
        return (
            "ganesh-instruct-tpu-v2",
            ROOT / "runs/tpu_instruct_v2_ledger.json",
            ROOT / "checkpoints/ganesh-instruct-360m-tpu-v2",
            [("v5litepod-4", US_V5E_ZONES_A)],
            instruct_phases(),
        )
    return (
        "ganesh-stem-tpu-comp-v3",
        ROOT / "runs/tpu_comp_stem_v3_ledger.json",
        ROOT / "checkpoints/ganesh-stem-360m-tpu-comp-v3-sft",
        [("v5litepod-4", US_V5E_ZONES_B)],
        stem_v3_phases(),
    )


def run_target(args) -> int:
    camp, ledger, dl, cands, ph = _target_spec(args.target)
    if args.dry_run:
        total_steps = sum(int(p["flags"][p["flags"].index("--steps") + 1]) for p in ph)
        print(json.dumps({
            "dry_run": True,
            "target": args.target,
            "campaign": f"{args.bucket.rstrip('/')}/{camp}",
            "clean_base_trunk": "checkpoints/ganesh-base-360m-pretrained-v3-4b (BF16 handoff runs/clean_base_15b_bf16)",
            "phases": ph,
            "total_steps": total_steps,
            "total_positions": total_steps * GLOBAL_WINDOWS * 4096,
            "download_to": str(dl),
            "zones": list(cands[0][1]),
        }, indent=2), flush=True)
        return 0
    require_paid_approval(args)
    return watch(args, args.project, f"{args.bucket.rstrip('/')}/{camp}", ledger, cands, ph, dl)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    ap.add_argument("action", choices=("stage", "watchdog", "plan"))
    ap.add_argument("--target", choices=("instruct", "stem", "unified_instruct_v3", "unified_stem_v4", "unified_stem_v5", "stem_497m_v6e", "stem_497m_10b_v6e8", "stem_497m_10b_v2_lr8e5", "stem_497m_v3_v6e", "fleet_360m_v4_v6e"), required=True)
    ap.add_argument("--project", default=DEFAULT_PROJECT)
    ap.add_argument("--bucket", default=DEFAULT_BUCKET)
    ap.add_argument("--hard-cap-usd", type=float, default=1.50)
    ap.add_argument("--interval", type=int, default=45)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--approve-paid-gcp", action="store_true")
    args = ap.parse_args()
    if args.action == "plan" or args.dry_run:
        args.dry_run = True
        return run_target(args)
    require_paid_approval(args)
    if args.action == "stage":
        stage_target(args)
        return 0
    return run_target(args)


if __name__ == "__main__":
    raise SystemExit(main())
