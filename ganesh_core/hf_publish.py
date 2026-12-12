"""Publish `ganesh-base` and `ganesh-instruct` to private Hugging Face Hub repositories.

Simplified External Release Naming Convention:
- `<namespace>/ganesh-base`     -> Canonical pretrained base checkpoint
- `<namespace>/ganesh-instruct` -> Canonical instruction & MCP tool-aligned checkpoint
- Versions are tracked cleanly via Hugging Face Git tags (e.g. `--tag v0.2`) rather than
  cluttering repository names with internal `-360m-pretrained-v2` / `-v2.2` suffixes.

Default safety posture:
- Repositories are ALWAYS created/verified with `private=True` unless `--allow-public` is explicitly set.
- Bundles `model.safetensors`, `config.json`, `metadata.json`, `climbmix_32k.tiktoken`,
  `tokenizer_config.json`, and an honest Hugging Face Model Card (`README.md`).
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

DEFAULT_RELEASE_TARGETS: tuple[tuple[str, str, str], ...] = (
    (
        "checkpoints/ganesh-base-360m-pretrained-v3-2b",
        "ganesh-base",
        "100% from-scratch 360.8M dense causal Transformer foundational base model (24 layers, 4K context, Per-Segment FlashAttention-2, 13.55B total pretraining tokens including +1.98B 4-pillar continual base).",
    ),
    (
        "checkpoints/ganesh-base-360m-instruct-v2.2",
        "ganesh-instruct",
        "Instruction, BODMAS, Multi-Turn Sentiment, and MCP JSON-RPC 2.0 tool-aligned 360.8M model built from scratch on ganesh-base.",
    ),
)

LEGACY_REPO_SLUGS: tuple[str, ...] = (
    "ganesh-base-360m-pretrained-v2",
    "ganesh-base-360m-sft-v2.2",
    "ganesh-base-360m-instruct-v2.2",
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


def build_model_card(repo_id: str, release_tag: str, variant_summary: str, config: dict, metadata: dict) -> str:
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

# {repo_id} (`{release_tag}`)

- **Canonical Model Family:** `{MODEL_NAME}`
- **Creator:** {MODEL_CREATOR}
- **Release Tag:** `{release_tag}`
- **Initialization:** 100% random-init from scratch (`0` inherited open-weight parameters)
- **Summary:** {variant_summary}
- **Visibility:** Private staging repository (prior to public release)

## External Repository Pair

| Repository | Role |
| :--- | :--- |
| `ganesh-base` | Clean pretrained foundational base weights for downstream specialized fine-tuning |
| `ganesh-instruct` | Multi-turn chat, BODMAS, sentiment analysis, and MCP JSON-RPC 2.0 tool-calling instruct weights |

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

## Evaluation Snapshot (`{release_tag}`)

| Benchmark Suite | Score |
| :--- | :---: |
| Locked Blind Set C (`40` 4–5 turn dialogues / `190` turns, **raw `ganesh-base`**, 0 SFT steps) | **`73.7%` turns (`140/190`) / `27.5%` cases (`11/40`)** |
| Pretraining Validation Loss (`ganesh-base`, `+1.98B` continual 4-pillar base) | **`1.7238`** (down from `2.1722`) |
| 6-Pillar Foundational Macro (`ganesh-instruct` prior staging) | **`82.92%`** |
| 40-Case Multi-Turn Sentiment & Tone (`ganesh-instruct` prior staging) | **`87.50%` (`35/40`)** |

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


def stage_bundle(ckpt_dir: Path, repo_id: str, release_tag: str, summary: str, staging_dir: Path) -> list[str]:
    for fname in ("model.safetensors", "config.json"):
        if not (ckpt_dir / fname).is_file():
            raise FileNotFoundError(f"Missing required checkpoint file: {ckpt_dir / fname}")

    config = json.loads((ckpt_dir / "config.json").read_text(encoding="utf-8"))
    meta_path = ckpt_dir / "metadata.json"
    metadata = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    metadata["release_tag"] = release_tag

    staging_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ckpt_dir / "config.json", staging_dir / "config.json")
    (staging_dir / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    shutil.copy2(DEFAULT_VOCAB_PATH, staging_dir / "climbmix_32k.tiktoken")
    (staging_dir / "tokenizer_config.json").write_text(
        json.dumps(build_tokenizer_manifest(), indent=2) + "\n",
        encoding="utf-8",
    )
    (staging_dir / "README.md").write_text(
        build_model_card(repo_id, release_tag, summary, config, metadata),
        encoding="utf-8",
    )
    return ["config.json", "metadata.json", "climbmix_32k.tiktoken", "tokenizer_config.json", "README.md", "model.safetensors"]


def cleanup_or_migrate_legacy_repos(api, owner: str) -> None:
    legacy_base = f"{owner}/ganesh-base-360m-pretrained-v2"
    clean_base = f"{owner}/ganesh-base"
    try:
        api.model_info(legacy_base)
        try:
            api.model_info(clean_base)
            print(f"Deleting superseded partial legacy repo {legacy_base} ...", flush=True)
            api.delete_repo(repo_id=legacy_base, repo_type="model")
        except Exception:
            print(f"Renaming {legacy_base} -> {clean_base} ...", flush=True)
            api.move_repo(from_id=legacy_base, to_id=clean_base, repo_type="model")
    except Exception:
        pass

    for slug in LEGACY_REPO_SLUGS:
        if slug == "ganesh-base-360m-pretrained-v2":
            continue
        rid = f"{owner}/{slug}"
        try:
            api.model_info(rid)
            print(f"Deleting superseded legacy repo {rid} ...", flush=True)
            api.delete_repo(repo_id=rid, repo_type="model")
        except Exception:
            pass


def publish(
    namespace: str | None,
    targets: list[tuple[Path, str, str]],
    *,
    release_tag: str = "v0.2",
    private: bool = True,
    dry_run: bool = False,
) -> int:
    from huggingface_hub import HfApi

    api = HfApi()
    if dry_run:
        owner = namespace or "<hf-username>"
        for ckpt_dir, repo_slug, summary in targets:
            repo_id = f"{owner}/{repo_slug}"
            with tempfile.TemporaryDirectory(prefix="ganesh_hf_stage_") as tmp:
                files = stage_bundle(ckpt_dir, repo_id, release_tag, summary, Path(tmp))
                weights_mb = round((ckpt_dir / "model.safetensors").stat().st_size / (1024 * 1024), 2)
                print(
                    json.dumps(
                        {
                            "dry_run": True,
                            "repo_id": repo_id,
                            "release_tag": release_tag,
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
            "ERROR: Hugging Face authentication failed.\n"
            "Run `hf auth login` with a Write token, then re-run `.venv/bin/python -m ganesh_core.hf_publish`.",
            file=sys.stderr,
        )
        print(f"Underlying error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    owner = namespace or who["name"]
    cleanup_or_migrate_legacy_repos(api, owner)

    for ckpt_dir, repo_slug, summary in targets:
        repo_id = f"{owner}/{repo_slug}"
        print(f"Creating/verifying private={private} repo {repo_id} (tag={release_tag}) ...", flush=True)
        api.create_repo(repo_id=repo_id, repo_type="model", private=private, exist_ok=True)
        if private:
            api.update_repo_settings(repo_id=repo_id, repo_type="model", private=True)
        with tempfile.TemporaryDirectory(prefix="ganesh_hf_stage_") as tmp:
            tmp_path = Path(tmp)
            stage_bundle(ckpt_dir, repo_id, release_tag, summary, tmp_path)
            api.upload_folder(
                repo_id=repo_id,
                repo_type="model",
                folder_path=str(tmp_path),
                commit_message=f"Update metadata, tokenizer, and model card ({release_tag})",
            )
        print(f"Uploading {ckpt_dir / 'model.safetensors'} -> {repo_id} ...", flush=True)
        api.upload_file(
            path_or_fileobj=str(ckpt_dir / "model.safetensors"),
            path_in_repo="model.safetensors",
            repo_id=repo_id,
            repo_type="model",
            commit_message=f"Upload {repo_slug} safetensors weights ({release_tag})",
        )
        try:
            api.create_tag(
                repo_id=repo_id,
                repo_type="model",
                tag=release_tag,
                tag_message=f"{repo_slug} {release_tag} checkpoint",
                exist_ok=True,
            )
        except TypeError:
            try:
                api.create_tag(repo_id=repo_id, repo_type="model", tag=release_tag, tag_message=f"{repo_slug} {release_tag}")
            except Exception:
                pass
        info = api.model_info(repo_id=repo_id)
        print(json.dumps({"uploaded": repo_id, "tag": release_tag, "private": info.private, "sha": info.sha}, indent=2), flush=True)
    return 0


def self_test() -> int:
    assert [slug for _, slug, _ in DEFAULT_RELEASE_TARGETS] == ["ganesh-base", "ganesh-instruct"]
    with tempfile.TemporaryDirectory(prefix="ganesh_hf_selftest_") as tmp:
        tmp_ckpt = Path(tmp) / "ckpt"
        tmp_stage = Path(tmp) / "stage"
        tmp_ckpt.mkdir()
        (tmp_ckpt / "config.json").write_text(json.dumps({"vocab_size": 32768, "d_model": 1024, "n_layer": 24}), encoding="utf-8")
        (tmp_ckpt / "metadata.json").write_text(json.dumps({"step": 200, "mode": "dpo"}), encoding="utf-8")
        (tmp_ckpt / "model.safetensors").write_bytes(b"test")
        files = stage_bundle(tmp_ckpt, "adminspec/ganesh-instruct", "v0.2", "Unit test summary", tmp_stage)
        assert "README.md" in files and (tmp_stage / "climbmix_32k.tiktoken").is_file()
        card = (tmp_stage / "README.md").read_text(encoding="utf-8")
        assert "adminspec/ganesh-instruct (`v0.2`)" in card and "Navneet Prabhakar" in card
    print("HF_PUBLISH_SELFTEST_OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", help="Hugging Face username or org (defaults to authenticated user).")
    parser.add_argument("--tag", default="v0.2", help="Git release tag to create on Hugging Face Hub (default: v0.2).")
    parser.add_argument("--base-checkpoint", type=Path, default=ROOT / DEFAULT_RELEASE_TARGETS[0][0])
    parser.add_argument("--instruct-checkpoint", type=Path, default=ROOT / DEFAULT_RELEASE_TARGETS[1][0])
    parser.add_argument("--only", choices=("all", "base", "instruct"), default="all", help="Publish both repos or only base/instruct.")
    parser.add_argument("--dry-run", action="store_true", help="Validate checkpoints and print staged private repo plan.")
    parser.add_argument("--allow-public", action="store_true", help="Explicitly create public repos (default is strictly private).")
    parser.add_argument("--self-test", action="store_true", help="Run hermetic staging unit test.")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    targets = []
    if args.only in ("all", "base"):
        targets.append((args.base_checkpoint, "ganesh-base", DEFAULT_RELEASE_TARGETS[0][2]))
    if args.only in ("all", "instruct"):
        targets.append((args.instruct_checkpoint, "ganesh-instruct", DEFAULT_RELEASE_TARGETS[1][2]))
    return publish(args.namespace, targets, release_tag=args.tag, private=not args.allow_public, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
