# ganesh-base

- **Model Name:** `ganesh-base`
- **Creator:** Navneet Prabhakar
- **Hugging Face Weights (Public Base):** [Executespec/ganesh-base](https://huggingface.co/Executespec/ganesh-base)
- **Origin:** 100% from-scratch random initialization (zero inherited open weights)
- **Parameters:** `360,763,392` (`90.7%` active Transformer block weights, `9.3%` tied 32,768-token BPE embeddings)
- **Geometry:** 24 layers, `d_model=1024`, 16 query heads / 4 KV heads (GQA), QK-RMSNorm, SwiGLU (`ffn_dim=3584`), RoPE (`theta=100,000`), full `4,096`-token causal context across all layers.
- **Attention & Dual-Backend Execution (GPU/MPS + Cloud TPU):**
  - **PyTorch (`cuda` / `mps` / `cpu`):** Per-segment native causal FlashAttention-2 (`F.scaled_dot_product_attention(..., is_causal=True, enable_gqa=True)`) with intra-document `<|bos|>` isolation, 0-based RoPE position resets per document, and cross-document `<|bos|>` loss masking (`-100`).
  - **Cloud TPU (`JAX` / `Pallas`, `v5litepod` & `v6e`):** Hardware-native Pallas Causal Splash-Attention with dynamic document segment IDs, `jax.shard_map` multi-chip data-parallel step and validation (`84.9k tok/s` measured on `4`-chip `v5litepod-4` at `seq_len=4096`), atomic GCS snapshot recovery, and exact BF16 `safetensors` export parity with PyTorch.

![ganesh-base Measured Progress](docs/ganesh_base_progress_chart.png)

## System Role & Uniform `360.8M` Fleet Architecture
`ganesh-base` (`360.8M`, `24` layers fixed) serves as the **core Orchestrator and shared foundational trunk** for a verifier-gated fleet of uniform `360.8M` domain specialists (`Executespec/ganesh-base`, `Executespec/ganesh-instruct`, `Executespec/ganesh-stem`):
1. **Operational Task Routing & Multi-Turn Execution:** Natural multi-turn English execution as `ganesh-base` (created by `Navneet Prabhakar`), strict user/assistant persona separation, and structured specialist delegation.
2. **Context Holding & Zero-Leak Corrections:** Multi-turn state tracking, mid-dialogue updates, and zero-leak field recall across 4–5+ turns.
3. **Symmetric Stepwise BODMAS, Algebra & Calculator Escalation:** Verified step-by-step mental BODMAS (`a*(b-c)+d` and `d+a*(b-c)`) and linear algebra for compact expressions; deterministic tool delegation for heavy computation.
4. **Native Internal & MCP Tool Calling:** Draft-07 JSON Schema tool calling across internal functions and standard Model Context Protocol (MCP) JSON-RPC 2.0 servers (`stdio` and HTTP), missing-parameter clarification, structured `<|tool_result|>` error recovery, and strict no-call abstention.
5. **Grounded Passage/Log Reading & Conflict Abstention:** Position-balanced multi-entity extraction, explicit abstention when evidence is missing, and conflicting-record detection.
6. **`ganesh-stem` (`360.8M` STEM & Competitive Exam Specialist):** Branch specialist trained with anchor-replayed STEM derivations (OpenStax, NCERT, JEE/NEET/Olympiad math, physics, chemistry, biology), contract-verified dual-mode SFT, and SFT-anchored RSO-DPO — evaluated strictly in separated **`CoT (Tools-Off)`** and **`TIR (Tools-On, python_stem_exec)`** columns.

## Measured Status (`360.8M` From Scratch)
- **Pretrained Base (`Executespec/ganesh-base`, `15.39B` tokens, `0` SFT steps):**
  - **6-Benchmark Public Zero-Shot Macro (`ARC-Easy`, `ARC-Challenge`, `PIQA`, `HellaSwag`, `WinoGrande`, `BoolQ`):** **`51.60%` `acc_norm`** (`PIQA 70.0%`, `BoolQ 62.4%`, `ARC-Easy 58.8% acc / 54.8% norm`, `WinoGrande 57.6% acc / 50.4% norm`, `HellaSwag 41.2%`, `ARC-Challenge 30.8%`).
  - **240-Case Uncontaminated Symmetry & Grounding Exam (raw base, `0` SFT steps):** **`78.8%` (`189/240`)** — including `40/40 (100%)` step-checked linear algebra, `60/60 (100%)` bi-directional 2-entity evidence & abstention, and `30/30 (100%)` symmetric BODMAS.
- **Orchestrator Alignment (`ganesh-instruct`, `$0.00` Apple M4 MacBook Air MPS, WiSE-FT + On-Policy DPO):**
  - **240-Case Uncontaminated Confirmation Exam:** **`83.3%` (`200/240`)** (`100%` bi-directional evidence, `100%` symmetric BODMAS, `92.5%` fact retention, `87.5%` step-checked algebra, `62.5%` unseen MCP schemas).
  - **600-Case / 1,060-Turn Unseen Codex Orchestrator Suite:** **`48.3%` full cases (`290/600`) | `63.1%` turns (`669/1060`)** (up from `24.8%` / `149/600` raw baseline).
  - **Multi-Turn Blind Suites:** **`77.4%` turns (`147/190`)** on Locked 4-Pillar Suite C and **`79.9%` turns (`115/144`)** on Unseen 4-Pillar Suite D (`100%` natural multi-turn chat), while retaining **`51.20%`–`51.40%`** on the 6 public zero-shot benchmarks.
- **STEM Specialist (`ganesh-stem`, `360.8M` Fixed Geometry, Dual-Backend GPU + Cloud TPU `v5litepod-4`):**
  - Evaluated strictly in separated **`CoT (Tools-Off)`** and **`TIR (Tools-On)`** columns across `MATH-500`, `GSM8K`, `MMLU-STEM-19`, `40`-case `STEM Precision & Missing-Variable Abstention Gate`, and held-out `JEEBench` + `NEET 2025/2026` suites (`31.58%` CoT / `36.84%` TIR on `MMLU-STEM-19` canary with `10.5%` selective tool invocation, `16.0%–19.0%` `GSM8K`, `10.0%` `MATH-500`, `45.0%` CoT `Precision Gate 40`).

## Repository Layout
- `ganesh_core/tokenizer.py` — 32,768 BPE tokenizer (`climbmix_32k.tiktoken`, binary-compatible with `.u16` shards) + chat/thought/tool encoder.
- `ganesh_core/model.py` — `GaneshLM` 360.8M Transformer with Per-Segment Native Causal FlashAttention-2, KV-cached generation, and `safetensors` checkpoint IO.
- `ganesh_core/trainer.py` & `ganesh_core/dpo.py` — Unified `mps` / `cuda` / `cpu` BF16 pretrain (with intra-document `<|bos|>` isolation), packed/unpacked SFT, configurable decoupled weight decay, and SFT-Anchored DPO trainers with 20 GiB disk-floor guard.
- `tpus/` — Native Cloud TPU (`v5litepod` / `v6e`) JAX + Pallas Splash-Attention continual pretrain and packed SFT trainer (`tpus/model.py`, `tpus/trainer.py`), offline `--internal-ips` VM supervisor (`tpus/worker.py`), budget-capped Spot queue watchdog (`tpus/watchdog.py`, `tpus/tpu_campaign.py`, `tpus/launch_comp_stem_tpu.py`), and 4-chip HLO/watchdog unit tests (`tpus/test_tpus.py`, `tpus/test_watchdog.py`).
- `ganesh_core/bodmas.py`, `ganesh_core/verifiers.py`, & `ganesh_core/stem_verifier.py` — Exact AST/Fraction BODMAS solver, step-checked algebra verifier, zero-leak state verifier, Draft-07 JSON Schema MCP verifier, and sandboxed `python_stem_exec` + symbolic/numeric `\boxed{}` STEM verifier.
- `ganesh_core/mcp_runtime.py` & `ganesh_core/builtin_mcp_server.py` — `InternalToolRegistry`, `MCPStdioClient`, `MCPHttpClient`, `ToolHub`, multi-turn `ChatSession`, and reference MCP JSON-RPC 2.0 `stdio` server.
- `ganesh_core/build_comp_stem_v2_contract_data.py`, `ganesh_core/build_ganesh_stem_dual_sft.py`, `ganesh_core/build_ganesh_stem_dpo.py`, & `ganesh_core/run_anchored_stem_dpo_and_canary.py` — Anchor-replayed zero-overlap STEM pretrain packer, `100%`-contract-gated dual CoT/TIR SFT builder, and stratified SFT-anchored RSO-DPO + `5`-canary non-regression pipeline.
- `ganesh_core/eval_ganesh_stem.py`, `ganesh_core/eval_indian_exams.py`, `ganesh_core/eval_public_protocols.py`, `ganesh_core/eval_public_base_suite.py`, `ganesh_core/eval_symmetry_confirm.py`, & `ganesh_core/eval_orchestrator_large_codex.py` — Dual-column STEM (`MATH-500`, `GSM8K`, `MMLU-STEM-19`, `Precision Gate 40`), held-out Indian competitive exam (`JEEBench`, `NEET 2025/2026`), public academic zero-shot, and multi-turn Orchestrator evaluation suites.
- `ganesh_core/hf_publish.py` — Hugging Face Hub publisher for `Executespec/`.
- `tests/` — End-to-end foundation, STEM verifier, and knowledge pipeline unit tests.
