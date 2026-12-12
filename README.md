# ganesh-base (360.8M Clean-Slate Foundational Model)

- **Model Name:** `ganesh-base`
- **Creator:** Navneet Prabhakar
- **Origin:** 100% from-scratch random initialization (zero inherited open weights)
- **Parameters:** `360,763,392` (`90.7%` active Transformer block weights, `9.3%` tied 32,768-token BPE embeddings)
- **Geometry:** 24 layers, `d_model=1024`, 16 query heads / 4 KV heads (GQA), QK-RMSNorm, SwiGLU (`ffn_dim=3584`), RoPE (`theta=100,000`), full `4,096`-token causal context across all layers.
- **Attention & Document Isolation:** Per-segment native causal FlashAttention-2 (`F.scaled_dot_product_attention(..., is_causal=True, enable_gqa=True)`) with intra-document `<|bos|>` isolation, 0-based RoPE position resets per document, and cross-document `<|bos|>` loss masking (`-100`).

## Core Capabilities Targeted (4 Base Pillars for Specialist Fine-Tunes)
1. **Multi-Turn English Conversation & Identity:** Natural assistant dialogue as `ganesh-base` (created by `Navneet Prabhakar`), with strict user vs. assistant persona separation and instructional clarity suitable for downstream teaching and exam-prep fine-tunes.
2. **Context Holding & User Corrections:** Multi-turn entity tracking, constraint retention, mid-conversation fact updates, and zero-leak state tracking across 4–5+ turns.
3. **Basic Maths, Algebra & BODMAS Routing:** Exact step-by-step `<|thought|>` mental BODMAS and chained algebra for small/medium expressions; automatic calculator tool delegation for large-digit or high-precision expressions.
4. **Native Internal & MCP Tool Calling:** Unified Draft-07 JSON Schema tool calling across internal Python functions and standard Model Context Protocol (MCP) JSON-RPC 2.0 servers (`stdio` and HTTP), with strict no-call abstention when tools are unnecessary.
5. **General Knowledge & Sentiment Analysis:** Textbook/encyclopedic grounding (ClimbMix, equation/table/code-preserving OpenStax CNXML/MathML, SQuAD) plus multi-turn sentiment and tone analysis.

## Current Training Progression
- **Stage 0–1 Pretraining (`ganesh-base`):** `11.57B` base tokens + `+1.98B` continual 4-pillar zero-replay (`replay_factor <= 1.0`) base pretraining (`13.55B` total pretraining tokens; `val_loss` reduced `2.1722 -> 1.7238` on `4x A100-40GB` Spot).
  - Raw base (`ganesh-base-360m-pretrained-v3-2b`, 0 SFT steps) jumped on Locked Blind Set C (`40` deep 4–5 turn dialogues / `190` turns) from `sft-v2.3`'s `55/190 (28.9%)` turns (`0/40` cases) to **`140/190 (73.7%, +44.8 pts)` turns (`11/40` cases)**.
- **Stage 2–3 Alignment (`ganesh-instruct`, active):** Packed SFT (`datasets/sft_v3`, `98.3M` dense tokens) + On-Policy Python-Verified RSO-DPO (`datasets/onpolicy_v3_specs.jsonl` + `datasets/dpo_v3_seed`) on `1x A100-40GB` Spot (`a2-highgpu-1g`).

## Repository Layout
- `ganesh_core/tokenizer.py` — 32,768 BPE tokenizer (`climbmix_32k.tiktoken`, binary-compatible with `.u16` shards) + chat/thought/tool encoder.
- `ganesh_core/model.py` — `GaneshLM` 360.8M Transformer with Per-Segment Native Causal FlashAttention-2, KV-cached generation, and `safetensors` checkpoint IO.
- `ganesh_core/trainer.py` & `ganesh_core/dpo.py` — Unified `mps` / `cuda` / `cpu` BF16 pretrain (with intra-document `<|bos|>` isolation), packed/unpacked SFT, and Calibrated Anchored DPO trainers with 20 GiB disk-floor guard and `safetensors` resume.
- `ganesh_core/bodmas.py` — Exact AST/Fraction BODMAS step-by-step solver, curriculum generator, and mental-vs-tool boundary router.
- `ganesh_core/verifiers.py` & `ganesh_core/onpolicy_worker.py` — Deterministic Python AST math/step verifier, zero-leak state snapshot verifier, Draft-07 JSON Schema MCP verifier, and on-policy RSO-DPO rollout collector.
- `ganesh_core/mcp_runtime.py` & `ganesh_core/builtin_mcp_server.py` — `InternalToolRegistry`, `MCPStdioClient`, `MCPHttpClient`, `ToolHub`, multi-turn `ChatSession`, and reference MCP JSON-RPC 2.0 `stdio` server.
- `ganesh_core/data_pipeline.py`, `ganesh_core/stage2_midtrain_data.py`, `ganesh_core/base_v3_packer.py`, `ganesh_core/stream_v3_2b_shards.py` — Equation/code/table-preserving OpenStax CNXML/MathML parser and zero-replay 4-stream `.u16` shard packers.
- `ganesh_core/codex_bulk_generator.py`, `ganesh_core/build_v2_2_datasets.py`, `ganesh_core/build_v3_4pillar_sft.py` — Multi-turn Codex CLI + Python-verified 4-pillar SFT, DPO seed, and on-policy prompt spec builders.
- `ganesh_core/a100_v3_m1_campaign.py` & `ganesh_core/a100_1x_v3_sft_dpo_campaign.py` — Spot GPU budget-capped campaign controllers with GCS checkpointing, IPv4 REST transfers, and zero-LLM-token watchdogs.
- `ganesh_core/evaluator.py`, `ganesh_core/eval_ood.py`, `ganesh_core/eval_sentiment.py`, `ganesh_core/eval_strict_7pillar.py`, `ganesh_core/eval_strict_4pillar_iit_teach_ready.py`, `ganesh_core/eval_unseen_set_d.py` — Foundational, OOD, sentiment, Blind Set B (70-case), Locked Blind Set C (40-case / 190-turn), and Unseen Blind Set D (32-case / 144-turn) evaluation suites.
- `ganesh_core/hf_publish.py` — Private-by-default Hugging Face Hub publisher for `adminspec/ganesh-base` and `adminspec/ganesh-instruct`.
- `tests/test_foundation.py` — End-to-end verification tests (including intra-document FlashAttention equivalence).
