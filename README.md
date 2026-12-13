# ganesh-base

- **Model Name:** `ganesh-base`
- **Creator:** Navneet Prabhakar
- **Hugging Face Weights (Public Base):** [Executespec/ganesh-base](https://huggingface.co/Executespec/ganesh-base)
- **Origin:** 100% from-scratch random initialization (zero inherited open weights)
- **Parameters:** `360,763,392` (`90.7%` active Transformer block weights, `9.3%` tied 32,768-token BPE embeddings)
- **Geometry:** 24 layers, `d_model=1024`, 16 query heads / 4 KV heads (GQA), QK-RMSNorm, SwiGLU (`ffn_dim=3584`), RoPE (`theta=100,000`), full `4,096`-token causal context across all layers.
- **Attention & Document Isolation:** Per-segment native causal FlashAttention-2 (`F.scaled_dot_product_attention(..., is_causal=True, enable_gqa=True)`) with intra-document `<|bos|>` isolation, 0-based RoPE position resets per document, and cross-document `<|bos|>` loss masking (`-100`).

![ganesh-base Measured Progress](docs/ganesh_base_progress_chart.png)

## System Role & Core Capabilities
`ganesh-base` (`360.8M`) is an operational **Orchestrator and shared foundational trunk** designed to route, verify, and coordinate compact (`360.8M–500M`) domain specialists on lightweight infrastructure:
1. **Operational Task Routing & Multi-Turn Execution:** Natural multi-turn English execution as `ganesh-base` (created by `Navneet Prabhakar`), strict user/assistant persona separation, and structured specialist delegation.
2. **Context Holding & Zero-Leak Corrections:** Multi-turn state tracking, mid-dialogue updates, and zero-leak field recall across 4–5+ turns.
3. **Symmetric Stepwise BODMAS, Algebra & Calculator Escalation:** Verified step-by-step mental BODMAS (`a*(b-c)+d` and `d+a*(b-c)`) and linear algebra for compact expressions; deterministic tool delegation for large-digit arithmetic.
4. **Native Internal & MCP Tool Calling:** Draft-07 JSON Schema tool calling across internal functions and standard Model Context Protocol (MCP) JSON-RPC 2.0 servers (`stdio` and HTTP), missing-parameter clarification, structured `<|tool_result|>` error recovery, and strict no-call abstention.
5. **Grounded Passage/Log Reading & Conflict Abstention:** Position-balanced multi-entity extraction, explicit abstention when evidence is missing, and conflicting-record detection.

## Measured Status (`360.8M` From Scratch)
- **Public Pretrained Base (`Executespec/ganesh-base`, `13.89B` tokens, `0` SFT steps):**
  - **6-Benchmark Public Zero-Shot Macro (`ARC-Easy`, `ARC-Challenge`, `PIQA`, `HellaSwag`, `WinoGrande`, `BoolQ`):** **`51.60%` `acc_norm`** (`PIQA 70.0%`, `BoolQ 62.4%`, `ARC-Easy 58.8% acc / 54.8% norm`, `WinoGrande 57.6% acc / 50.4% norm`, `HellaSwag 41.2%`, `ARC-Challenge 30.8%`).
  - **240-Case Uncontaminated Symmetry & Grounding Exam (raw base, `0` SFT steps):** **`78.8%` (`189/240`)** — including `40/40 (100%)` step-checked linear algebra, `60/60 (100%)` bi-directional 2-entity evidence & abstention, and `30/30 (100%)` symmetric BODMAS.
- **Local M4 Orchestrator Alignment (`$0.00` Apple M4 MacBook Air MPS, WiSE-FT Damped Lineage):**
  - **240-Case Uncontaminated Confirmation Exam:** **`83.3%` (`200/240`)** (`100%` bi-directional evidence, `100%` symmetric BODMAS, `92.5%` fact retention, `87.5%` step-checked algebra, `62.5%` unseen MCP schemas).
  - **600-Case / 1,060-Turn Unseen Codex Orchestrator Suite:** **`48.3%` full cases (`290/600`) | `63.1%` turns (`669/1060`)** (up from `24.8%` / `149/600` raw baseline).
  - **Multi-Turn Blind Suites:** **`77.4%` turns (`147/190`)** on Locked 4-Pillar Suite C, **`79.9%` turns (`115/144`)** on Unseen 4-Pillar Suite D (`100%` natural multi-turn chat), and **`65.3%`–`70.8%` turns (`94–102/144`)** on Codex Unseen Suite E, while retaining **`51.20%`–`51.40%`** on the 6 public zero-shot benchmarks.

## Repository Layout
- `ganesh_core/tokenizer.py` — 32,768 BPE tokenizer (`climbmix_32k.tiktoken`, binary-compatible with `.u16` shards) + chat/thought/tool encoder.
- `ganesh_core/model.py` — `GaneshLM` 360.8M Transformer with Per-Segment Native Causal FlashAttention-2, KV-cached generation, and `safetensors` checkpoint IO.
- `ganesh_core/trainer.py` & `ganesh_core/dpo.py` — Unified `mps` / `cuda` / `cpu` BF16 pretrain (with intra-document `<|bos|>` isolation), packed/unpacked SFT, and Calibrated Anchored DPO trainers with 20 GiB disk-floor guard and `safetensors` resume.
- `ganesh_core/bodmas.py` & `ganesh_core/verifiers.py` — Exact AST/Fraction BODMAS solver, step-checked linear algebra verifier, zero-leak state verifier, and Draft-07 JSON Schema MCP verifier.
- `ganesh_core/mcp_runtime.py` & `ganesh_core/builtin_mcp_server.py` — `InternalToolRegistry`, `MCPStdioClient`, `MCPHttpClient`, `ToolHub`, multi-turn `ChatSession`, and reference MCP JSON-RPC 2.0 `stdio` server.
- `ganesh_core/build_targeted_500m_shards.py`, `ganesh_core/build_lineage_v3_core.py`, `ganesh_core/build_corrective_sft_v1.py`, `ganesh_core/build_orchestrator_protocol_v1.py` — Zero-replay continual pretraining packer and verifier-gated Orchestrator SFT builders.
- `ganesh_core/eval_public_base_suite.py`, `ganesh_core/eval_symmetry_confirm.py`, `ganesh_core/eval_orchestrator_large_codex.py`, `ganesh_core/eval_strict_4pillar_iit_teach_ready.py`, `ganesh_core/eval_unseen_set_d.py`, `ganesh_core/eval_unseen_set_e_codex.py` — Public academic zero-shot and uncontaminated multi-turn Orchestrator evaluation suites.
- `ganesh_core/hf_publish.py` — Hugging Face Hub publisher for `Executespec/ganesh-base`.
- `tests/test_foundation.py` — End-to-end verification tests.
