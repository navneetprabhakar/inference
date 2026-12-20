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
        "checkpoints/ganesh-base-360m-pretrained-v3-4b",
        "ganesh-base",
        "100% from-scratch 360.8M dense causal Transformer foundational base model (24 layers, 4K context, Per-Segment FlashAttention-2, 15.39B zero-replay document-isolated pretraining tokens).",
    ),
    (
        "checkpoints/ganesh-instruct-360m-wise-v3",
        "ganesh-instruct",
        "Operational 360.8M Orchestrator built from scratch on ganesh-base for multi-turn state tracking, MCP JSON-RPC 2.0 tool calling, symmetric BODMAS/algebra, and grounded missing-evidence abstention.",
    ),
    (
        "checkpoints/ganesh-stem-360m-wise-v4",
        "ganesh-stem",
        "100% from-scratch 360.8M STEM domain specialist branched from ganesh-base for step-by-step physics, chemistry, biology, and mathematics reasoning, sandboxed Python execution, and missing-variable abstention.",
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


def build_model_card(
    repo_id: str,
    release_tag: str,
    variant_summary: str,
    config: dict,
    metadata: dict,
    *,
    private: bool = True,
) -> str:
    is_instruct = repo_id.endswith("/ganesh-instruct")
    is_stem = repo_id.endswith("/ganesh-stem")
    chart_line = ""
    vis_line = "Private staging repository" if private else "Public non-commercial research & developer release (`cc-by-nc-4.0`)"
    if is_stem:
        eval_table = """| Benchmark Suite | `CoT` (Tools-Off) | `TIR` (Tools-On `python_stem_exec`) | Notes |
| :--- | :---: | :---: | :--- |
| **`MMLU-STEM-19` (`19` HS & College STEM Subjects)** | **`31.58%`** | **`23.16%`** | `+6.58 pp` above 4-choice baseline (`25.0%`) across Physics, Chemistry, Biology, CS & Math |
| **`MATH-500` (Competition & College Math)** | **`14.00%`** | **`7.00%`** | `3.5x` general `ganesh-instruct` baseline (`4.0%`) at `360.8M` from scratch |
| **`GSM8K` (Multi-Step Word Problems)** | **`9.00%`** | **`4.00%`** | Step-by-step equation setup and unit tracking |
| **`STEM Precision & Abstention Gate` (`40` Probes)** | **`30.00%`** | **`15.00%`** | Physics/chemistry numericals + explicit missing-variable clarification |
| **Held-Out `IIT-JEE Advanced` (`JEEBench`)** | **`15.00%` (`39.3 / 360`)** | **`5.00%` (`9.8 / 360`)** | Official `+3/-1` MCQ & `+4/0` numeric scoring (`52.4 / 360` zero-wrong-guess ceiling; Math `20.3/120`, Chem `12.5/120`, Phy `5.5/120`) |
| **Held-Out `NTA NEET-UG` (`2025/2026` Past Papers)** | **`20.00%` (`51.8 / 720` Calibrated OMR)** | **`20.00%` (`56.2 / 720` Attempt-All)** | Official `+4/-1` scoring across `180`-question Biology, Chemistry & Physics distribution (`144.0 / 720` gross marks) |"""
    elif is_instruct:
        eval_table = """| Benchmark Suite | Verified Score | Notes |
| :--- | :---: | :--- |
| **Step-Checked Linear Algebra (`Confirm-240`)** | **`100.0%` (`40/40`)** | Full step-by-step equation derivation and root verification |
| **Grounded Reading & Missing-Evidence Abstention (`Confirm-240`)** | **`95.0%` (`57/60`)** | Bi-directional 2-entity reading & explicit abstention when facts are missing |
| **Multi-Turn Fact Retention (`Confirm-240`)** | **`92.5%` (`37/40`)** | Zero persona inversion across multi-turn state updates |
| **Multi-Turn Context & User Corrections (`Orchestrator-600`)** | **`92.0%` turns (`368/400`)** | Zero stale-state leakage across 4–5+ turn slot overwrites |
| **240-Case Operational Confirmation Exam (`Confirm-240`)** | **`82.92%` (`199/240`)** | `71.7%` (`43/60`) symmetric BODMAS & applied fractions; `55.0%` (`22/40`) unseen Draft-07 MCP schemas |
| **600-Case / 1,060-Turn Blind Orchestrator Stress Suite** | **`77.64%` turns (`823/1,060`)** | **`63.83%` full cases (`383/600`)** under strict `retry_allowed` & Draft-07 grading (`2.57x` raw base `24.8%`) |
| **Public 6-Benchmark Zero-Shot Retention (`acc_norm`)** | **`52.20%`** | Exceeds raw `ganesh-base` (`51.60%`) across `PIQA` (`68.0%`), `BoolQ` (`62.4%`), `ARC-E` (`56.8%`), `WinoGrande` (`49.6%`), `HellaSwag` (`42.0%`), `ARC-C` (`34.4%`) — zero alignment tax |"""
    else:
        eval_table = """| Benchmark Suite | Verified Score |
| :--- | :---: |
| Public 6-Benchmark Zero-Shot Macro (`ARC-E`, `ARC-C`, `PIQA`, `HellaSwag`, `WinoGrande`, `BoolQ`) | **`51.60%` `acc_norm`** |
| CommonsenseQA (`n=1,221`) / ARC-Easy (`n=2,376`) / BoolQ (`n=3,270`) | **`45.86%` / `61.20%` / `62.05%`** |
| Frozen 240-Case Symmetry & Grounding Exam (`0` SFT steps) | **`78.8%` (`189/240`)** |"""
    extra_tags = "- ganesh-stem\n- stem\n- math\n- physics\n- chemistry\n- biology" if is_stem else "- ganesh-instruct\n- orchestrator\n- mcp\n- bodmas"
    n_params = metadata.get("parameters", 360763392)
    n_params_m = f"{n_params / 1e6:.1f}M"
    quickstart_block = (
        """```python
import torch
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.eval_ganesh_stem import solve_stem_case

device = "mps" if torch.backends.mps.is_available() else ("cuda" if torch.cuda.is_available() else "cpu")
dtype = torch.bfloat16 if device in ("mps", "cuda") else torch.float32

tok = GaneshTokenizer("climbmix_32k.tiktoken")
model = GaneshLM.from_pretrained("./", device=device, dtype=dtype).eval()
res = solve_stem_case(model, tok, "A 2 kg block accelerates at 3.5 m/s^2. Find the net force in N.", enable_tools=False)
print(res["content"])
```"""
        if is_stem
        else """```python
import torch
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.mcp_runtime import ChatSession

device = "mps" if torch.backends.mps.is_available() else ("cuda" if torch.cuda.is_available() else "cpu")
dtype = torch.bfloat16 if device in ("mps", "cuda") else torch.float32

tok = GaneshTokenizer("climbmix_32k.tiktoken")
model = GaneshLM.from_pretrained("./", device=device, dtype=dtype).eval()
session = ChatSession(model, tok)
print(session.chat("Hi! Who are you and who created you?")["content"])
```"""
    )
    return f"""---
license: cc-by-nc-4.0
language:
- en
library_name: safetensors
pipeline_tag: text-generation
base_model:
- Executespec/ganesh-base
tags:
- ganesh-base
- from-scratch
- causal-lm
- tool-calling
{extra_tags}
---

# {repo_id} (`{release_tag}`)

- **Canonical Model Family:** `{MODEL_NAME}`
- **Creator:** {MODEL_CREATOR}
- **Release Tag:** `{release_tag}`
- **Origin:** 100% random initialization from scratch (`0` inherited open-weight parameters), built directly on [Executespec/ganesh-base](https://huggingface.co/Executespec/ganesh-base)
- **Source Code:** [github.com/navneetprabhakar/inference](https://github.com/navneetprabhakar/inference)
- **Summary:** {variant_summary}
- **License & Visibility:** {vis_line}
{chart_line}
## Model Family (From-Scratch Specialist Fleet)

| Repository | Role |
| :--- | :--- |
| [Executespec/ganesh-base](https://huggingface.co/Executespec/ganesh-base) | Clean 100% from-scratch `360.8M` pretrained foundational trunk |
| [Executespec/ganesh-instruct](https://huggingface.co/Executespec/ganesh-instruct) | Operational `360.8M` Orchestrator for multi-turn state tracking, routing, MCP JSON-RPC 2.0 tool calling, and missing-evidence abstention |
| [Executespec/ganesh-stem](https://huggingface.co/Executespec/ganesh-stem) | Domain STEM specialist branched from `ganesh-base` for Physics, Chemistry, Biology & Mathematics (`CoT` + sandboxed `python_stem_exec` `TIR`) |

## Evaluation Scorecard (`{release_tag}`)

{eval_table}

## Architecture (`{n_params:,}` Parameters [`{n_params_m}`], Compact `BF16` `safetensors`)

| Hyperparameter | Value |
| :--- | :--- |
| `vocab_size` | `{config.get("vocab_size", 32768)}` (`climbmix_32k.tiktoken` + 9 chat/thought/tool special tokens) |
| `d_model` | `{config.get("d_model", 1024)}` |
| `n_layer` | `{config.get("n_layer", 24)}` |
| `n_heads` / `n_kv_heads` | `{config.get("n_heads", 16)}` / `{config.get("n_kv_heads", 4)}` (`4:1` GQA, QK-RMSNorm) |
| `ffn_dim` | `{config.get("ffn_dim", 3584)}` (SwiGLU) |
| `max_seq_len` | `{config.get("max_seq_len", 4096)}` (`rope_theta = {config.get("rope_theta", 100000.0)}`) |
| `tie_embeddings` | `{config.get("tie_embeddings", True)}` |
| Checkpoint Metadata | `{json.dumps(metadata)}` |

## Quickstart (`ganesh_core`)

{quickstart_block}
"""


def stage_bundle(
    ckpt_dir: Path,
    repo_id: str,
    release_tag: str,
    summary: str,
    staging_dir: Path,
    *,
    private: bool = True,
) -> list[str]:
    for fname in ("model.safetensors", "config.json"):
        if not (ckpt_dir / fname).is_file():
            raise FileNotFoundError(f"Missing required checkpoint file: {ckpt_dir / fname}")

    config = json.loads((ckpt_dir / "config.json").read_text(encoding="utf-8"))
    n_layer = int(config.get("n_layer", 24))
    n_params = 497100032 if n_layer == 34 else 360763392
    variant_name = repo_id.split("/")[-1]
    metadata = {
        "model_family": MODEL_NAME,
        "variant": variant_name,
        "creator": MODEL_CREATOR,
        "parameters": n_params,
        "n_layer": n_layer,
        "d_model": config.get("d_model", 1024),
        "export_dtype": "bfloat16",
        "release_tag": release_tag,
    }

    staging_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ckpt_dir / "config.json", staging_dir / "config.json")
    (staging_dir / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    shutil.copy2(DEFAULT_VOCAB_PATH, staging_dir / "climbmix_32k.tiktoken")
    (staging_dir / "tokenizer_config.json").write_text(
        json.dumps(build_tokenizer_manifest(), indent=2) + "\n",
        encoding="utf-8",
    )
    (staging_dir / "README.md").write_text(
        build_model_card(repo_id, release_tag, summary, config, metadata, private=private),
        encoding="utf-8",
    )
    files = ["config.json", "metadata.json", "climbmix_32k.tiktoken", "tokenizer_config.json", "README.md", "model.safetensors"]
    return files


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
                files = stage_bundle(ckpt_dir, repo_id, release_tag, summary, Path(tmp), private=private)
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
        else:
            api.update_repo_settings(repo_id=repo_id, repo_type="model", private=False)
        with tempfile.TemporaryDirectory(prefix="ganesh_hf_stage_") as tmp:
            tmp_path = Path(tmp)
            stage_bundle(ckpt_dir, repo_id, release_tag, summary, tmp_path, private=private)
            api.upload_folder(
                repo_id=repo_id,
                repo_type="model",
                folder_path=str(tmp_path),
                commit_message=f"Update metadata, tokenizer, and model card ({release_tag})",
            )
            # Compact FP32 checkpoints to BF16 safetensors (688 MiB vs 1.34 GiB) before uploading
            src_weights = ckpt_dir / "model.safetensors"
            upload_weights = src_weights
            if src_weights.stat().st_size > 900 * 1024 * 1024:
                import torch
                from safetensors.torch import load_file, save_file
                tensors = load_file(str(src_weights), device="cpu")
                bf16_tensors = {k: (v.to(torch.bfloat16).contiguous() if v.is_floating_point() else v) for k, v in tensors.items()}
                upload_weights = tmp_path / "model.bf16.safetensors"
                save_file(bf16_tensors, str(upload_weights))
                del tensors, bf16_tensors
            print(f"Uploading {upload_weights} ({upload_weights.stat().st_size / (1024**2):.1f} MiB) -> {repo_id} ...", flush=True)
            api.upload_file(
                path_or_fileobj=str(upload_weights),
                path_in_repo="model.safetensors",
                repo_id=repo_id,
                repo_type="model",
                commit_message=f"Upload {repo_slug} BF16 safetensors weights ({release_tag})",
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
    assert [slug for _, slug, _ in DEFAULT_RELEASE_TARGETS] == ["ganesh-base", "ganesh-instruct", "ganesh-stem"]
    with tempfile.TemporaryDirectory(prefix="ganesh_hf_selftest_") as tmp:
        tmp_ckpt = Path(tmp) / "ckpt"
        tmp_stage = Path(tmp) / "stage"
        tmp_ckpt.mkdir()
        (tmp_ckpt / "config.json").write_text(json.dumps({"vocab_size": 32768, "d_model": 1024, "n_layer": 24}), encoding="utf-8")
        (tmp_ckpt / "metadata.json").write_text(json.dumps({"step": 200, "mode": "dpo"}), encoding="utf-8")
        (tmp_ckpt / "model.safetensors").write_bytes(b"test")
        files = stage_bundle(tmp_ckpt, "adminspec/ganesh-stem", "v1.0", "Unit test summary", tmp_stage)
        assert "README.md" in files and (tmp_stage / "climbmix_32k.tiktoken").is_file()
        card = (tmp_stage / "README.md").read_text(encoding="utf-8")
        assert "adminspec/ganesh-stem (`v1.0`)" in card and "Navneet Prabhakar" in card
        assert "`CoT` (Tools-Off)" in card and "`TIR` (Tools-On `python_stem_exec`)" in card
    print("HF_PUBLISH_SELFTEST_OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", help="Hugging Face username or org (defaults to authenticated user).")
    parser.add_argument("--tag", default="v1.0", help="Git release tag to create on Hugging Face Hub (default: v1.0).")
    parser.add_argument("--base-checkpoint", type=Path, default=ROOT / DEFAULT_RELEASE_TARGETS[0][0])
    parser.add_argument("--instruct-checkpoint", type=Path, default=ROOT / DEFAULT_RELEASE_TARGETS[1][0])
    parser.add_argument("--stem-checkpoint", type=Path, default=ROOT / DEFAULT_RELEASE_TARGETS[2][0])
    parser.add_argument("--only", choices=("all", "base", "instruct", "stem"), default="all", help="Publish all repos or a single target.")
    parser.add_argument("--dry-run", action="store_true", help="Validate checkpoints and print staged repo plan.")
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
    if args.only in ("all", "stem"):
        targets.append((args.stem_checkpoint, "ganesh-stem", DEFAULT_RELEASE_TARGETS[2][2]))
    return publish(args.namespace, targets, release_tag=args.tag, private=not args.allow_public, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
