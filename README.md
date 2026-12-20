# ganesh-base, ganesh-instruct & ganesh-stem

- **Model Family:** `ganesh-base` (Foundational Trunk), `ganesh-instruct` (Operational Orchestrator), & `ganesh-stem` (STEM, NCERT, IIT-JEE & NTA NEET Specialist)
- **Creator:** Navneet Prabhakar
- **Public Hugging Face Repositories:**
  - **Base Trunk (`360.8M`, `24L`):** [Executespec/ganesh-base](https://huggingface.co/Executespec/ganesh-base)
  - **Operational Orchestrator (`360.8M`, `24L`):** [Executespec/ganesh-instruct](https://huggingface.co/Executespec/ganesh-instruct)
  - **STEM & Competitive Exam Specialist (`360.8M` `24L` & `< 500M` `497.1M` `34L`):** [Executespec/ganesh-stem](https://huggingface.co/Executespec/ganesh-stem)
- **Origin:** 100% from-scratch random initialization (zero inherited open weights)
- **Geometries (`32,768`-Token Shared BPE, `4,096`-Token Full Causal Context):**
  - **`360.8M` Core Trunk & Lightweight Specialists:** `360,763,392` parameters (`24` layers, `d_model=1024`, `16` query / `4` KV GQA heads, `QK-RMSNorm`, `SwiGLU` `ffn_dim=3584`, `RoPE theta=100,000`, `90.7%` active Transformer block weights).
  - **`497.1M` (`< 500M`) Dense STEM Specialist:** `497,100,032` parameters (`34` layers, `93.25%` active Transformer block weights), expanded from the `15.39B`-token `ganesh-base` trunk via function-preserving zero-output-init depth upcycling (`0.0` Step-0 BF16 drift).
- **Dual-Backend Execution (PyTorch GPU/MPS + Cloud TPU `v5e` & `v6e` Trillium):**
  - **PyTorch (`cuda` / `mps` / `cpu`):** Per-segment native causal FlashAttention-2 (`F.scaled_dot_product_attention(..., is_causal=True, enable_gqa=True)`) with intra-document `<|bos|>` (`32759`) isolation, 0-based RoPE resets per document, and `-100` cross-document `<|bos|>` loss masking.
  - **Cloud TPU (`JAX` / `Pallas`, `v5litepod-4` & `v6e-4` Trillium):** Hardware-native Pallas Causal Splash-Attention with dynamic document segment IDs, `jax.shard_map` multi-chip data-parallel step and validation (`84.9k tok/s` on `v5litepod-4` `360.8M`; `112.9k tok/s` on `v6e-4` Trillium `497.1M`), multi-branch phase DAG (`init_from_phase` & `export_bf16`), atomic GCS snapshot recovery, and exact BF16 `safetensors` round-trip parity with PyTorch.

![ganesh-base Measured Progress](docs/ganesh_base_progress_chart.png)

![Cloud TPU vs GPU Per-Token Training Efficiency](docs/tpu_vs_gpu_cost_comparison.png)

## Fleet Architecture & Design Principles
`ganesh-base` replaces heavy monolithic MoEs with a compact, verifier-gated fleet optimized strictly for **operational precision**:
1. **Operational Task Routing & Multi-Turn Execution:** Natural multi-turn English execution as `ganesh-base` (created by `Navneet Prabhakar`), strict user/assistant persona separation, and deterministic specialist delegation.
2. **Context Holding & Zero-Leak Revisions:** Multi-turn entity/state tracking, mid-dialogue user corrections, and zero-leak field recall across 4–5+ turns.
3. **Symmetric Stepwise BODMAS, Algebra & Tool Escalation:** Exact step-by-step mental BODMAS and linear algebra for compact expressions; deterministic tool delegation for heavy computation.
4. **Native Internal & MCP Tool Calling:** Draft-07 JSON Schema tool calling across internal functions and standard Model Context Protocol (MCP) JSON-RPC 2.0 servers (`stdio` and HTTP), missing-parameter clarification, `-100`-masked Turn-1 `<|tool_result|>` error recovery, and strict no-call abstention.
5. **Grounded Passage/Log Reading & Conflict Abstention:** Position-balanced multi-entity extraction, explicit abstention when evidence is missing, and conflicting-record detection.
6. **`ganesh-stem` (`360.8M` & `497.1M` NCERT / IIT-JEE / NTA NEET Specialist):** Trained over vetted textbooks (OpenStax, NCERT Class 6–12, `117`-chapter JEE/NEET syllabus), structured competitive exam derivations, contrastive concept-polarity explanations (`"Explain..."`), and sandboxed `python_stem_exec` execution — evaluated strictly in separated **`CoT (Tools-Off)`** and **`TIR (Tools-On)`** columns with a hard `Tools-Off` non-regression promotion gate.

## Measured Evaluation Snapshot (From-Scratch Weights)
- **Pretrained Base (`Executespec/ganesh-base`, `360.8M`, `15.39B` tokens, `0` SFT steps):**
  - **6-Benchmark Public Zero-Shot Macro (`ARC-Easy`, `ARC-Challenge`, `PIQA`, `HellaSwag`, `WinoGrande`, `BoolQ`):** **`51.60%` `acc_norm`** (`PIQA 68.1%–70.0%`, `BoolQ 62.1%–62.7%`, `ARC-Easy 61.2%–61.5%`, `CommonsenseQA 45.9%`, `HellaSwag 42.0%`, `ARC-Challenge 30.8%–31.1%`).
  - **240-Case Uncontaminated Symmetry & Grounding Exam (`0` SFT steps):** **`78.8%` (`189/240`)** (`40/40` step-checked linear algebra, `60/60` bi-directional 2-entity evidence & abstention, `30/30` symmetric BODMAS).
- **Operational Orchestrator (`Executespec/ganesh-instruct`, `360.8M`):**
  - **240-Case Uncontaminated Confirmation Exam:** **`82.92%` (`199/240`)** (`40/40` step-checked algebra, `57/60` grounded evidence & abstention, `100%` symmetric BODMAS).
  - **600-Case / 1,060-Turn Unseen Orchestrator & MCP Suite:** **`63.83%` full cases (`383/600`) | `77.64%` turns (`823/1,060`)**, while simultaneously lifting the **6-Benchmark Public Zero-Shot Macro to `52.20%` `acc_norm`**.
- **STEM & Indian Competitive Exam Specialists (`ganesh-stem` `360.8M` & `497.1M`, Strict Dual-Column `CoT` vs `TIR`):**
  - **`MATH-500`:** **`15.0%` `CoT (Tools-Off)` | `11.0%` `TIR (Tools-On)`** (`497.1M`; `14.0%` `CoT` on `360.8M`).
  - **`GSM8K`:** **`13.0%–16.0%` `CoT (Tools-Off)` | `19.0%` `TIR (Tools-On)`**.
  - **`MMLU-STEM-19`:** **`31.58%` `CoT (Tools-Off)` | `27.37%` `TIR (Tools-On)`** (`<= 4.2%` selective tool invocation on `360.8M`).
  - **`40`-Case STEM Precision & Missing-Variable Abstention Gate:** **`40.0%–45.0%` `CoT` | `32.5%` `TIR`**.
  - **Held-Out `IIT-JEE Advanced` (`JEEBench`, Official `/360` Negative-Marked Scoring):** **`42.5 / 360` `TIR` (`497.1M`) | `39.3 / 360` `CoT` (`360.8M`)**.
  - **Held-Out `NTA NEET 2025/2026` (Official `/720` `+4/-1` Scoring):** **`94.5 / 720` `CoT` (`497.1M`, `37.5%` boxed attempt precision) | `99.0–101.2 / 720` Calibrated OMR (`360.8M`)**.

## Repository Layout
- `ganesh_core/tokenizer.py` — `32,768` BPE tokenizer (`climbmix_32k.tiktoken`, binary-compatible with `.u16` shards) + chat/thought/tool encoder with per-turn `"supervised": False` (`-100`) error-recovery masking.
- `ganesh_core/model.py` & `ganesh_core/upcycle_stem_34l.py` — `GaneshLM` (`24L` `360.8M` & `34L` `497.1M`) with Per-Segment Native Causal FlashAttention-2, KV-cached generation, BF16 `safetensors` IO, and zero-drift `24L -> 34L` depth upcycling.
- `ganesh_core/trainer.py` & `ganesh_core/dpo.py` — Unified `mps` / `cuda` / `cpu` BF16 pretrain, packed/unpacked SFT, decoupled weight decay, and SFT-Anchored RSO-DPO trainers with `20 GiB` disk-floor guard.
- `tpus/` — Native Cloud TPU (`v5litepod` & `v6e` Trillium) JAX + Pallas Splash-Attention continual pretrain and packed SFT trainer (`tpus/model.py`, `tpus/trainer.py`, `tpus/checkpoint.py`), multi-branch phase DAG VM supervisor (`tpus/worker.py`), budget-capped Spot queue watchdog & parallel campaign launcher (`tpus/watchdog.py`, `tpus/tpu_campaign.py`, `tpus/launch_parallel_instruct_stem.py`), and offline regression tests (`tpus/test_tpus.py`, `tpus/test_watchdog.py`).
- `ganesh_core/bodmas.py`, `ganesh_core/verifiers.py`, & `ganesh_core/stem_verifier.py` — Exact AST/Fraction BODMAS solver, step-checked algebra verifier, zero-leak state verifier, Draft-07 JSON Schema MCP verifier, and AST-sandboxed `python_stem_exec` + symbolic/numeric `\boxed{}` STEM verifier.
- `ganesh_core/mcp_runtime.py` & `ganesh_core/builtin_mcp_server.py` — `InternalToolRegistry`, `MCPStdioClient`, `MCPHttpClient`, `ToolHub`, multi-turn `ChatSession`, and reference MCP JSON-RPC 2.0 `stdio` server.
- `ganesh_core/build_shared_v3_360m_497m.py`, `ganesh_core/build_dense_stem_10b_open_v1.py`, `ganesh_core/build_unified_nonconflicting_v4.py`, & `ganesh_core/harvest_kaggle_archive.py` — Unified zero-FineWeb textbook/exam/logic annealing & 7-pillar SFT packers across `360.8M` and `497.1M`, `1.21M`-entry `13`-gram benchmark decontamination, and `0`-open-weights Kaggle archive harvester.
- `ganesh_core/eval_ganesh_stem.py`, `ganesh_core/eval_indian_exams.py`, `ganesh_core/eval_public_protocols.py`, `ganesh_core/eval_symmetry_confirm.py`, & `ganesh_core/eval_orchestrator_large_codex.py` — Dual-column STEM, official `/360` IIT-JEE & `/720` NTA NEET exam grading (with `<|thought|>`-prefixed OMR posterior calibration), `verify_cot_non_regression()` promotion gate, WiSE-FT weight blending, public zero-shot suites, and `600`-case multi-turn Orchestrator evaluations.
- `ganesh_core/hf_publish.py` — Hugging Face Hub publisher for `Executespec/`.
- `tests/` — Foundation, STEM verifier, `-100` error-recovery masking, `CoT` non-regression gate, and knowledge pipeline unit tests.
