"""Zero-Init Identity-Residual Depth Upcycling (`24 -> 34` layers = `497,100,032` parameters)
from clean `15.39B` `ganesh-base-360m-pretrained-v3-4b`, plus disjoint zero-replay (`replay_factor=1.0`)
Stage-1A (`200M`) and Stage-1B (`600M`) pretraining shard packer for `ganesh-stem` (`< 500M` cap).

Hard Build-Time Invariants Verified Before Any Cloud Spend:
  1. Exact parameter count == `497,100,032` (`34` layers, `d_model=1024`, `ffn_dim=3584`, `n_heads=16`, `n_kv_heads=4`).
  2. `10` inserted blocks sit at `34L` indices `(6, 9, 12, 15, 18, 21, 24, 27, 30, 32)` from donor `24L` layers `(5, 7, 9, 11, 13, 15, 17, 19, 21, 22)`.
  3. Exact Step-0 function preservation in BF16: `max_abs_diff(logits_24L_bf16, logits_34L_bf16) == 0.0`.
  4. Non-zero Step-1 backward gradients (`grad.abs().max() > 0.0`) on `attn.wo.weight` and `ffn.w_down.weight` of all `10` inserted blocks.
  5. Strictly disjoint `warmup_pretrain` (`>= 48,768` windows = `762` steps, `>= 55.0%` trunk anchor + `100%` `117`-chapter Codex textbook notes)
     and `joint_pretrain` (`>= 146,432` windows = `2,288` steps, `>= 55.0%` disjoint trunk anchor + disjoint NCERT/JEE/NEET/OpenMath).
"""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import random
import shutil
import time
from typing import Any

import numpy as np
from safetensors.torch import save_file
import torch

from ganesh_core.base_v3_packer import disk_guard
from ganesh_core.model import GaneshConfig, GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]
CLEAN_24L_TRUNK = ROOT / "checkpoints/ganesh-base-360m-pretrained-v3-4b"
UPCYCLED_34L_DIR = ROOT / "runs/upcycled_base_34l_497m_bf16"
DATA_OUT_ROOT = ROOT / "datasets/stem_497m_v6e_v1"

DONOR_INSERT_AFTER = (5, 7, 9, 11, 13, 15, 17, 19, 21, 22)
EXPECTED_INSERTED_34L = (6, 9, 12, 15, 18, 21, 24, 27, 30, 32)


def _sha256_path(p: Path) -> str:
    with p.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def upcycle_24l_to_34l(*, seed: int = 20261218) -> dict[str, Any]:
    assert (CLEAN_24L_TRUNK / "model.safetensors").is_file(), f"Missing clean 24L trunk: {CLEAN_24L_TRUNK}"
    m24_fp32 = GaneshLM.from_pretrained(CLEAN_24L_TRUNK, device="cpu", dtype=torch.float32).eval()
    assert m24_fp32.config.n_layer == 24
    assert m24_fp32.parameter_summary()["total_parameters"] == 360_763_392

    cfg34 = GaneshConfig(
        vocab_size=m24_fp32.config.vocab_size,
        d_model=m24_fp32.config.d_model,
        n_layer=34,
        n_heads=m24_fp32.config.n_heads,
        n_kv_heads=m24_fp32.config.n_kv_heads,
        ffn_dim=m24_fp32.config.ffn_dim,
        max_seq_len=m24_fp32.config.max_seq_len,
        rope_theta=m24_fp32.config.rope_theta,
        norm_eps=m24_fp32.config.norm_eps,
        tie_embeddings=True,
    )

    sd24 = m24_fp32.state_dict()
    sd34_bf16: dict[str, torch.Tensor] = {
        "tok_embeddings.weight": sd24["tok_embeddings.weight"].to(torch.bfloat16).contiguous(),
        "norm.weight": sd24["norm.weight"].to(torch.bfloat16).contiguous(),
    }

    layer_subkeys = (
        "attn_norm.weight",
        "ffn_norm.weight",
        "attn.q_norm.weight",
        "attn.k_norm.weight",
        "attn.wq.weight",
        "attn.wk.weight",
        "attn.wv.weight",
        "attn.wo.weight",
        "ffn.w_up.weight",
        "ffn.w_gate.weight",
        "ffn.w_down.weight",
    )
    noisy_subkeys = {
        "attn.wq.weight",
        "attn.wk.weight",
        "attn.wv.weight",
        "ffn.w_up.weight",
        "ffn.w_gate.weight",
    }
    zero_subkeys = {"attn.wo.weight", "ffn.w_down.weight"}

    dst_idx = 0
    inserted_indices: list[int] = []
    donor_set = set(DONOR_INSERT_AFTER)
    for src_idx in range(24):
        for sk in layer_subkeys:
            sd34_bf16[f"layers.{dst_idx}.{sk}"] = sd24[f"layers.{src_idx}.{sk}"].to(torch.bfloat16).contiguous()
        dst_idx += 1

        if src_idx in donor_set:
            inserted_indices.append(dst_idx)
            gen = torch.Generator(device="cpu").manual_seed(seed + dst_idx * 97)
            for sk in layer_subkeys:
                src_w = sd24[f"layers.{src_idx}.{sk}"]
                if sk in zero_subkeys:
                    w = torch.zeros_like(src_w, dtype=torch.bfloat16)
                elif sk in noisy_subkeys:
                    std = float(src_w.std().item())
                    noise = torch.randn(src_w.shape, generator=gen, dtype=torch.float32) * (1e-3 * std)
                    w = (src_w + noise).to(torch.bfloat16)
                else:
                    w = src_w.to(torch.bfloat16)
                sd34_bf16[f"layers.{dst_idx}.{sk}"] = w.contiguous()
            dst_idx += 1

    assert dst_idx == 34, f"Expected 34 layers, built {dst_idx}"
    assert tuple(inserted_indices) == EXPECTED_INSERTED_34L, f"Unexpected inserted indices: {inserted_indices}"

    if UPCYCLED_34L_DIR.exists():
        shutil.rmtree(UPCYCLED_34L_DIR)
    UPCYCLED_34L_DIR.mkdir(parents=True, exist_ok=True)
    save_file(sd34_bf16, str(UPCYCLED_34L_DIR / "model.safetensors"))
    (UPCYCLED_34L_DIR / "config.json").write_text(json.dumps(asdict(cfg34), indent=2) + "\n", encoding="utf-8")

    # Reload both in BF16 and verify EXACT 0.0 Step-0 logit parity + non-zero Step-1 backward gradients
    m24_bf16 = GaneshLM.from_pretrained(CLEAN_24L_TRUNK, device="cpu", dtype=torch.bfloat16).eval()
    m34_bf16 = GaneshLM.from_pretrained(UPCYCLED_34L_DIR, device="cpu", dtype=torch.bfloat16).eval()
    p_sum = m34_bf16.parameter_summary()
    assert p_sum["total_parameters"] == 497_100_032, f"Expected 497,100,032 params, got {p_sum}"

    # Multi-document <|bos|>-isolated probe sequence
    seq_len = 128
    ids = torch.arange(100, 100 + seq_len, dtype=torch.long)[None, :]
    ids[0, 0] = 32759
    ids[0, 53] = 32759
    pos_ids = torch.cat([torch.arange(53), torch.arange(seq_len - 53)], dim=0)[None, :].long()
    doc_ids = torch.cat([torch.zeros(53), torch.ones(seq_len - 53)], dim=0)[None, :].long()
    labels = torch.roll(ids, shifts=-1, dims=-1)
    labels[0, 52] = -100
    labels[0, -1] = -100

    with torch.no_grad():
        logits24 = m24_bf16(input_ids=ids, pos_ids=pos_ids, doc_ids=doc_ids)
        logits34 = m34_bf16(input_ids=ids, pos_ids=pos_ids, doc_ids=doc_ids)
        _, loss24 = m24_bf16(input_ids=ids, pos_ids=pos_ids, doc_ids=doc_ids, labels=labels)
        _, loss34 = m34_bf16(input_ids=ids, pos_ids=pos_ids, doc_ids=doc_ids, labels=labels)
    max_logit_diff = float((logits24.float() - logits34.float()).abs().max().item())
    loss_diff = abs(float(loss24.item()) - float(loss34.item()))
    assert max_logit_diff == 0.0, f"Step-0 function preservation violated: max_logit_diff={max_logit_diff}"
    assert loss_diff == 0.0, f"Step-0 loss preservation violated: loss_diff={loss_diff}"

    # Verify Step-1 gradient flow into wo and w_down of ALL 10 inserted identity-residual blocks
    m34_grad = GaneshLM.from_pretrained(UPCYCLED_34L_DIR, device="cpu", dtype=torch.float32).train()
    _, loss_step1 = m34_grad(input_ids=ids, pos_ids=pos_ids, doc_ids=doc_ids, labels=labels)
    loss_step1.backward()
    grad_report: dict[str, dict[str, float]] = {}
    for idx in EXPECTED_INSERTED_34L:
        blk = m34_grad.layers[idx]
        g_wo = float(blk.attn.wo.weight.grad.abs().max().item())
        g_wd = float(blk.ffn.w_down.weight.grad.abs().max().item())
        assert g_wo > 0.0, f"Zero Step-1 gradient on layers.{idx}.attn.wo.weight"
        assert g_wd > 0.0, f"Zero Step-1 gradient on layers.{idx}.ffn.w_down.weight"
        grad_report[str(idx)] = {"wo_max_grad": round(g_wo, 8), "w_down_max_grad": round(g_wd, 8)}

    meta = {
        "step": 0,
        "tokens_seen": 0,
        "export_dtype": "bfloat16",
        "source_trunk": str(CLEAN_24L_TRUNK),
        "source_parameters": 360_763_392,
        "upcycled_parameters": 497_100_032,
        "n_layer": 34,
        "donor_insert_after": list(DONOR_INSERT_AFTER),
        "inserted_layer_indices": list(EXPECTED_INSERTED_34L),
        "step0_max_logit_abs_diff_bf16": max_logit_diff,
        "step0_loss_abs_diff_bf16": loss_diff,
        "step1_inserted_block_grad_max": grad_report,
    }
    (UPCYCLED_34L_DIR / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta


def _collect_deduped_codex_textbook_tokens(tok: GaneshTokenizer, rng: random.Random) -> tuple[np.ndarray, int]:
    seen: set[bytes] = set()
    chunks: list[np.ndarray] = []
    bos_id, eos_id = tok.bos_id, tok.eos_id
    for dname in (
        "codex_full_syllabus_explain_v5",
        "codex_sol_stem_bulk_v3",
        "codex_sol_stem_bulk_v4",
        "codex_astra_stem_bulk_v1",
        "codex_sol_stem_bulk_v2",
    ):
        p = ROOT / "datasets" / dname / "pretrain_textbook_notes.jsonl"
        if not p.is_file():
            continue
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                txt = str(json.loads(ln).get("text") or "").strip()
                if len(txt) < 60:
                    continue
                h = hashlib.blake2b(" ".join(txt.lower().split()).encode("utf-8"), digest_size=12).digest()
                if h in seen:
                    continue
                seen.add(h)
                chunks.append(np.asarray([bos_id] + tok.encode_ordinary(txt) + [eos_id], dtype="<u2"))
    rng.shuffle(chunks)
    arr = np.concatenate(chunks) if chunks else np.zeros((0,), dtype="<u2")
    return arr, len(chunks)


def _slice_shard_pool(shards: list[Path], target_tokens: int) -> tuple[list[np.ndarray], int]:
    chunks: list[np.ndarray] = []
    got = 0
    for sh in shards:
        if got >= target_tokens:
            break
        arr = np.fromfile(sh, dtype="<u2")
        take = min(int(arr.size), target_tokens - got)
        chunks.append(arr[:take])
        got += take
    assert got == target_tokens, f"Requested {target_tokens} tokens from {[s.name for s in shards]}, only got {got}"
    return chunks, got


def _write_shuffled_pretrain_split(
    pt_dir: Path,
    chunks: list[np.ndarray],
    *,
    rng: random.Random,
    seq_len: int,
    n_val_blocks: int,
    min_train_windows: int,
    extra_meta: dict[str, Any],
) -> dict[str, Any]:
    if pt_dir.exists():
        shutil.rmtree(pt_dir)
    (pt_dir / "train").mkdir(parents=True, exist_ok=True)
    (pt_dir / "val").mkdir(parents=True, exist_ok=True)

    stride = seq_len + 1
    blocks: list[np.ndarray] = []
    for ch in chunks:
        for i in range(0, int(ch.size) - stride + 1, stride):
            blocks.append(ch[i : i + stride])
    rng.shuffle(blocks)

    assert len(blocks) >= min_train_windows + n_val_blocks, (
        f"Insufficient blocks ({len(blocks)}) for {min_train_windows} train + {n_val_blocks} val"
    )
    val_blocks = blocks[:n_val_blocks]
    train_blocks = blocks[n_val_blocks : n_val_blocks + min_train_windows]

    val_arr = np.concatenate(val_blocks)
    train_arr = np.concatenate(train_blocks)

    toks_per_shard = 64 * 1024 * 1024  # 128 MiB per u16 shard
    files_manifest: list[dict[str, Any]] = []
    n_train_shards = 0
    for idx_s, off in enumerate(range(0, int(train_arr.size), toks_per_shard)):
        sl = train_arr[off : off + toks_per_shard]
        rel = f"train/shard_{idx_s:04d}.u16"
        fp = pt_dir / rel
        fp.write_bytes(sl.tobytes())
        files_manifest.append({"path": rel, "bytes": fp.stat().st_size, "sha256": _sha256_path(fp)})
        n_train_shards += 1

    val_rel = "val/shard_0000.u16"
    vfp = pt_dir / val_rel
    vfp.write_bytes(val_arr.tobytes())
    files_manifest.append({"path": val_rel, "bytes": vfp.stat().st_size, "sha256": _sha256_path(vfp)})

    train_windows = sum((int(np.fromfile(pt_dir / f["path"], dtype="<u2").size) - 1) // seq_len
                        for f in files_manifest if f["path"].startswith("train/"))
    val_windows = (int(val_arr.size) - 1) // seq_len
    assert train_windows >= min_train_windows, f"train_windows={train_windows} < {min_train_windows}"

    manifest = {
        "mode": "pretrain",
        "seq_len": seq_len,
        "train_tokens": int(train_arr.size),
        "val_tokens": int(val_arr.size),
        "train_windows": int(train_windows),
        "val_windows": int(val_windows),
        "train_shards": n_train_shards,
        "replay_factor": 1.0,
        **extra_meta,
        "files": files_manifest,
    }
    (pt_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def pack_disjoint_497m_pretrain_stages(*, seed: int = 20261218) -> dict[str, Any]:
    tok = GaneshTokenizer()
    rng = random.Random(seed)
    seq_len = 4096

    anchor_all = sorted((ROOT / "datasets/base_v3_stem_1p5b/train").glob("*.u16"))
    comp_all = sorted((ROOT / "datasets/tpu_comp_stem_pretrain_v1/train").glob("*.u16"))
    assert len(anchor_all) >= 12 and len(comp_all) >= 6

    # Strictly disjoint shard partitions across Stage 1A and Stage 1B (0% shard or token overlap!)
    anchor_1a_shards = anchor_all[:3]    # train_00000..00002 (~157.3M available)
    anchor_1b_shards = anchor_all[3:11]  # train_00003..00010 (~419.4M available)
    comp_1a_shards = comp_all[:1]        # shard-00000 (~67.1M available)
    comp_1b_shards = comp_all[1:6]       # shard-00001..00005 (~335.5M available)
    assert set(anchor_1a_shards).isdisjoint(anchor_1b_shards)
    assert set(comp_1a_shards).isdisjoint(comp_1b_shards)

    # Stage 1A (`warmup_pretrain`): 762 steps * 64 windows = 48,768 windows -> pack 48,960 train windows + 640 val
    codex_arr, codex_docs = _collect_deduped_codex_textbook_tokens(tok, rng)
    codex_toks = int(codex_arr.size)
    comp_1a_target = max(65_000_000, 90_500_000 - codex_toks)
    comp_1a_target = min(comp_1a_target, int(np.fromfile(comp_1a_shards[0], dtype="<u2").size))
    comp_1a_chunks, comp_1a_got = _slice_shard_pool(comp_1a_shards, comp_1a_target)
    domain_1a = codex_toks + comp_1a_got
    anchor_1a_target = max(113_500_000, int(domain_1a * (0.556 / 0.444)))
    anc_1a_chunks, anc_1a_got = _slice_shard_pool(anchor_1a_shards, anchor_1a_target)
    anc_1a_pct = round(100.0 * anc_1a_got / (anc_1a_got + domain_1a), 2)
    assert anc_1a_pct >= 55.0

    m_warmup = _write_shuffled_pretrain_split(
        DATA_OUT_ROOT / "warmup_pretrain",
        [codex_arr, *comp_1a_chunks, *anc_1a_chunks],
        rng=rng,
        seq_len=seq_len,
        n_val_blocks=640,
        min_train_windows=48_960,
        extra_meta={
            "stage": "1A_frozen_trunk_block_warmup",
            "codex_deduped_textbook_docs": codex_docs,
            "codex_textbook_tokens": codex_toks,
            "ncert_jee_neet_open_tokens": comp_1a_got,
            "trunk_anchor_tokens": anc_1a_got,
            "estimated_anchor_replay_pct": anc_1a_pct,
            "source_anchor_shards": [s.name for s in anchor_1a_shards],
            "source_comp_shards": [s.name for s in comp_1a_shards],
        },
    )

    # Stage 1B (`joint_pretrain`): 2,288 steps * 64 windows = 146,432 windows -> pack 146,688 train windows + 1,024 val
    comp_1b_target = 270_000_000
    comp_1b_chunks, comp_1b_got = _slice_shard_pool(comp_1b_shards, comp_1b_target)
    anchor_1b_target = max(338_000_000, int(comp_1b_got * (0.556 / 0.444)))
    anc_1b_chunks, anc_1b_got = _slice_shard_pool(anchor_1b_shards, anchor_1b_target)
    anc_1b_pct = round(100.0 * anc_1b_got / (anc_1b_got + comp_1b_got), 2)
    assert anc_1b_pct >= 55.0

    m_joint = _write_shuffled_pretrain_split(
        DATA_OUT_ROOT / "joint_pretrain",
        [*comp_1b_chunks, *anc_1b_chunks],
        rng=rng,
        seq_len=seq_len,
        n_val_blocks=1024,
        min_train_windows=146_688,
        extra_meta={
            "stage": "1B_full_34l_joint_continual_pretrain",
            "ncert_jee_neet_open_tokens": comp_1b_got,
            "trunk_anchor_tokens": anc_1b_got,
            "estimated_anchor_replay_pct": anc_1b_pct,
            "source_anchor_shards": [s.name for s in anchor_1b_shards],
            "source_comp_shards": [s.name for s in comp_1b_shards],
        },
    )
    return {"warmup_pretrain": m_warmup, "joint_pretrain": m_joint}


def main() -> int:
    t0 = time.perf_counter()
    disk_guard(ROOT, min_free_gb=25.0)
    print("[1/2] Upcycling clean 15.39B 24L trunk -> 34L 497.1M identity-residual BF16 checkpoint...", flush=True)
    up_meta = upcycle_24l_to_34l()
    print("UPCYCLE_34L_VERIFIED:", json.dumps(up_meta, indent=2), flush=True)

    print("[2/2] Packing strictly disjoint Stage-1A (200M) & Stage-1B (600M) zero-replay pretrain shards...", flush=True)
    pt_summary = pack_disjoint_497m_pretrain_stages()
    disk_guard(ROOT, min_free_gb=20.0)
    report = {
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "upcycled_checkpoint": str(UPCYCLED_34L_DIR),
        "upcycle_verification": up_meta,
        "pretrain_stages": {
            k: {mk: mv for mk, mv in v.items() if mk != "files"}
            for k, v in pt_summary.items()
        },
    }
    (DATA_OUT_ROOT / "PREFLIGHT_497M_UPCYCLE_AUDIT.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    print("STEM_497M_PREFLIGHT_READY:", json.dumps(report, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
