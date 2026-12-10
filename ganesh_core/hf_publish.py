"""Publish `ganesh-base` checkpoints to private Hugging Face Hub repositories.

Default safety posture:
- Repositories are ALWAYS created/verified with `private=True` unless `--allow-public` is explicitly set.
- Bundles `model.safetensors`, `config.json`, `metadata.json`, `climbmix_32k.tiktoken`,
  `tokenizer_config.json`, and an honest Hugging Face Model Card (`README.md`).

Usage after authenticating (`hf auth login` with a Write token, or `export HF_TOKEN=hf_...`):
    .venv/bin/python -m ganesh_core.hf_publish
    .venv/bin/python -m ganesh_core.hf_publish --dry-run
    .venv/bin/python -m ganesh_core.hf_publish --self-test
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile

from ganesh_core import CREATOR as MODEL_CREATOR, MODEL_NAME, SPECIAL_TOKENS, VOCAB_SIZE
from ganesh_core.tokenizer import DEFAULT_VOCAB_PATH, PAT_STR

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_CHECKPOINTS: tuple[tuple[str, str, str], ...] = (
    (
        "checkpoints/ganesh-base-360m-pretrained-v2",
        "ganesh-base-360m-pretrained-v2",
        "100% from-scratch 360.8M dense causal Transformer base checkpoint (11.57B pretrain + WSD skill mid-training tokens).",
    ),
    (
        "checkpoints/ganesh-base-360m-sft-v2.2",
        "ganesh-base-360m-sft-v2.2",
        "Supervised fine-tuned (SFT v2.2) 360.8M checkpoint trained on 129,135 multi-turn conversations including 209-category Codex dialogues, BODMAS, MCP tool calling, and multi-turn sentiment analysis.",
    ),
    (
        "checkpoints/ganesh-base-360m-instruct-v2.2",
        "ganesh-base-360m-instruct-v2.2",
        "Anchored-DPO aligned (Instruct v2.2) 360.8M foundational checkpoint supporting multi-turn English chat, native identity, BODMAS, MCP JSON-RPC 2.0 tool calling + abstention, and multi-turn sentiment analysis.",
    ),
)


def build_tokenizer_manifest() -> dict:
    return {
        "tokenizer_type": "tiktoken_bpe",
        "encoding_name": "ganesh_32k",
        "vocab_file": "climbmix_32k.tiktoken",
        "vocab_size": VOCAB_SIZE,
        "pat_str": PAT_STR,
        "special_tokens": SPECIAL_TOKENS,
    }


def build_model_card(repo_id: str, variant_summary: str, config: dict, metadata: dict) -> str:
    return f"""---
license: apache-2.0
language:
- en
library_name: safetensors
pipeline_tag: text-generation
tags:
- ganesh-base
- from-scratch
- causal-lm
- mcp
- tool-calling
- sentiment-analysis
- bodmas
---

# {repo_id}

- **Canonical Model Name:** `{MODEL_NAME}`
- **Creator:** {MODEL_CREATOR}
- **Initialization:** 100% random-init from scratch (`0` inherited open-weight parameters)
- **Variant:** {variant_summary}
- **Visibility:** Private staging repository (intended for controlled evaluation prior to public release)

## Architecture (`360,763,392` Parameters)

| Hyperparameter | Value |
| :--- | :--- |
| `vocab_size` | `{config.get("vocab_size", 32768)}` (`climbmix_32k.tiktoken` + 9 chat/thought/tool special tokens) |
| `d_model` | `{config.get("d_model", 1024)}` |
| `n_layer` | `{config.get("n_layer", 24)}` |
| `n_heads` / `n_kv_heads` | `{config.get("n_heads", 16)}` / `{config.get("n_kv_heads", 4)}` (`4:1` GQA, QK-RMSNorm) |
| `ffn_dim` | `{config.get("ffn_dim", 3584)}` (SwiGLU) |
| `max_seq_len` | `{config.get("max_seq_len", 4096)}` (`rope_theta = {config.get("rope_theta", 100000.0)}`) |
| `tie_embeddings` | `{config.get("tie_embeddings", True)}` (`90.7%` active non-embedding block weights) |
| Checkpoint Metadata | `{json.dumps(metadata)}` |

## Evaluation Snapshot (`v2.2`)

| Benchmark Suite | `sft-v2.2` | `instruct-v2.2` |
| :--- | :---: | :---: |
| 6-Pillar Foundational Macro (`ganesh_core.evaluator`) | `77.64%` | **`82.92%`** |
| 240-Case Held-Out Raw-Greedy OOD (`ganesh_core.eval_ood`) | `31.25%` (`75/240`) | **`35.42%` (`85/240`)** |
| 20 Targeted Failure-Mode Probes | `65.00%` (`13/20`) | **`80.00%` (`16/20`)** |
| 40-Case Multi-Turn Sentiment & Tone (`ganesh_core.eval_sentiment`) | **`90.00%` (`36/40`)** | `87.50%` (`35/40`) |
| 70-Case Strict Unseen Multi-Turn Audit (`ganesh_core.eval_strict_7pillar`, per-turn / all-turn case) | `59.09%` / `8.57%` | **`61.36%` / `17.14%`** |

## Quickstart (`ganesh_core`)

```python
import torch
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.mcp_runtime import ChatSession

device = "mps" if torch.backends.mps.is_available() else ("cuda" if torch.cuda.is_available() else "cpu")
dtype = torch.bfloat16 if device in ("mps", "cuda") else torch.float32

tok = GaneshTokenizer("climbmix_32k.tiktoken")
model = GaneshLM.from_pretrained("./", device=device, dtype=dtype)
session = ChatSession(model, tok)
print(session.chat("Hi! Who are you and who created you?")["content"])
```
"""


def stage_bundle(ckpt_dir: Path, repo_id: str, summary: str, staging_dir: Path) -> list[str]:
    required = ("model.safetensors", "config.json")
    for fname in required:
        if not (ckpt_dir / fname).is_file():
            raise FileNotFoundError(f"Missing required checkpoint file: {ckpt_dir / fname}")

    config = json.loads((ckpt_dir / "config.json").read_text(encoding="utf-8"))
    meta_path = ckpt_dir / "metadata.json"
    metadata = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}

    staging_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ckpt_dir / "config.json", staging_dir / "config.json")
    if meta_path.is_file():
        shutil.copy2(meta_path, staging_dir / "metadata.json")
    shutil.copy2(DEFAULT_VOCAB_PATH, staging_dir / "climbmix_32k.tiktoken")
    (staging_dir / "tokenizer_config.json").write_text(
        json.dumps(build_tokenizer_manifest(), indent=2) + "\n",
        encoding="utf-8",
    )
    (staging_dir / "README.md").write_text(
        build_model_card(repo_id, summary, config, metadata),
        encoding="utf-8",
    )
    return ["config.json", "metadata.json", "climbmix_32k.tiktoken", "tokenizer_config.json", "README.md", "model.safetensors"]


def publish(namespace: str | None, checkpoints: list[tuple[Path, str, str]], *, private: bool = True, dry_run: bool = False) -> int:
    from huggingface_hub import HfApi

    api = HfApi()
    if dry_run:
        owner = namespace or "<hf-username>"
        for ckpt_dir, repo_slug, summary in checkpoints:
            repo_id = f"{owner}/{repo_slug}"
            with tempfile.TemporaryDirectory(prefix="ganesh_hf_stage_") as tmp:
                files = stage_bundle(ckpt_dir, repo_id, summary, Path(tmp))
                weights_mb = round((ckpt_dir / "model.safetensors").stat().st_size / (1024 * 1024), 2)
                print(
                    json.dumps(
                        {
                            "dry_run": True,
                            "repo_id": repo_id,
                            "private": private,
                            "local_checkpoint": str(ckpt_dir),
                            "weights_mib": weights_mb,
                            "bundled_files": files,
                        },
                        indent=2,
                    )
                )
        return 0

    try:
        who = api.whoami()
    except Exception as exc:
        print(
            "ERROR: Hugging Face authentication failed (no valid write token found).\n"
            "Run `hf auth login` (with a Hugging Face Write token) or set `export HF_TOKEN=hf_...`, then re-run:\n"
            "  .venv/bin/python -m ganesh_core.hf_publish",
            file=sys.stderr,
        )
        print(f"Underlying error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    owner = namespace or who["name"]
    for ckpt_dir, repo_slug, summary in checkpoints:
        repo_id = f"{owner}/{repo_slug}"
        print(f"Creating/verifying private={private} repo {repo_id} ...", flush=True)
        api.create_repo(repo_id=repo_id, repo_type="model", private=private, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="ganesh_hf_stage_") as tmp:
            tmp_path = Path(tmp)
            stage_bundle(ckpt_dir, repo_id, summary, tmp_path)
            api.upload_folder(
                repo_id=repo_id,
                repo_type="model",
                folder_path=str(tmp_path),
                commit_message=f"Upload metadata, tokenizer, and model card for {repo_slug}",
            )
        print(f"Uploading {ckpt_dir / 'model.safetensors'} -> {repo_id} ...", flush=True)
        api.upload_file(
            path_or_fileobj=str(ckpt_dir / "model.safetensors"),
            path_in_repo="model.safetensors",
            repo_id=repo_id,
            repo_type="model",
            commit_message=f"Upload {repo_slug} safetensors weights",
        )
        info = api.model_info(repo_id=repo_id)
        print(json.dumps({"uploaded": repo_id, "private": info.private, "sha": info.sha}, indent=2), flush=True)
    return 0


def self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="ganesh_hf_selftest_") as tmp:
        tmp_ckpt = Path(tmp) / "ckpt"
        tmp_stage = Path(tmp) / "stage"
        tmp_ckpt.mkdir()
        (tmp_ckpt / "config.json").write_text(json.dumps({"vocab_size": 32768, "d_model": 1024, "n_layer": 24}), encoding="utf-8")
        (tmp_ckpt / "metadata.json").write_text(json.dumps({"step": 200, "mode": "dpo"}), encoding="utf-8")
        (tmp_ckpt / "model.safetensors").write_bytes(b"test")
        files = stage_bundle(tmp_ckpt, "testuser/ganesh-base-360m-instruct-v2.2", "Unit test summary", tmp_stage)
        assert "README.md" in files and (tmp_stage / "climbmix_32k.tiktoken").is_file()
        card = (tmp_stage / "README.md").read_text(encoding="utf-8")
        assert "ganesh-base" in card and "Navneet Prabhakar" in card and "Private staging repository" in card
    print("HF_PUBLISH_SELFTEST_OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", help="Hugging Face username or org (defaults to authenticated user).")
    parser.add_argument("--dry-run", action="store_true", help="Validate checkpoints and print staged private repo plan without network calls.")
    parser.add_argument("--allow-public", action="store_true", help="Explicitly create public repos (default is strictly private).")
    parser.add_argument("--self-test", action="store_true", help="Run hermetic staging unit test.")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    ckpts = [(ROOT / rel, slug, desc) for rel, slug, desc in DEFAULT_CHECKPOINTS]
    return publish(args.namespace, ckpts, private=not args.allow_public, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
