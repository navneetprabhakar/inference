# `ganesh-base` & `ganesh-stem` (`360.8M`) — Master Decision & Engineering Audit Log

**Creator:** Navneet Prabhakar  
**Last Updated:** `2026-12-16 10:15 IST`  
**Workspace:** `/Users/navneetprabhakar/Documents/git/image/inference`

> [!IMPORTANT]
> **Immutable Fleet Invariants:**
> 1. **100% From-Scratch Weights:** Random initialization only; zero open-weight checkpoints or external teacher-weight copies.
> 2. **Strict Parameter Lock:** **`360,763,392` parameters (`360.8M`, `24` layers, `d_model=1024`, `16/4` GQA, `ffn_dim=3584`, `vocab_size=32768`)** locked across both `ganesh-base` and `ganesh-stem` (`0` layer or parameter expansion).
> 3. **Dual-Column Benchmark Integrity:** `CoT (Tools-Off)` and `TIR (Tools-On)` scores are strictly separated and never mixed when comparing against external models.

---

## 1. System Architecture & Checkpoint Lineage

```mermaid
flowchart TD
    Init["Random Init (360,763,392 Params, 24 Layers)"] --> Base11B["Stage 1–2 Base Pretrain (11.39B Tokens)"]
    Base11B --> Base1389["v3 Continual Base: 13.89B Tokens"]
    Base1389 --> Orch25["Active Orchestrator: Confirm-240 200/240 & Strict Orchestrator-600 330/600"]
    Base1539["+1.50B 0%-Chat STEM/Wiki/Math Base: 15.39B Tokens (ganesh-base-360m-pretrained-v3-4b)"]
    Base1389 --> Base1539
    Base1539 --> StemDualSFT["ganesh-stem-360m-dual-sft-v1 (119.40M CoT+TIR, MATH-500 CoT 10%, MMLU CoT 30.53%)"]
    StemDualSFT --> StemDualV1["Active STEM: ganesh-stem-360m-dual-v1 (Local RSO-DPO: GSM8K TIR 19%, MATH-500 TIR 10%)"]
    Base1539 --> StemComp["ganesh-stem-360m-comp-v1 (+696M STEM Pretrain + 156M SFT: GSM8K CoT 16%, MMLU TIR Tool% 4.2% — Held)"]
```

---

## 2. Chronological Decision Log (`D-01` – `D-23`)

| ID | Date (`2026`) | Decision / Trigger | Approved Choice & Technical Rationale | Status |
| :--- | :---: | :--- | :--- | :---: |
| **`D-01`** | `Nov–Dec` | **From-Scratch Foundation Trunk** | Train `ganesh-base` (`360,763,392` params, `24` layers) 100% from random initialization with native `<\|bos\|>`, `<\|thought\|>`, `<\|tool_call\|>`, and `<\|tool_result\|>` tokens; bake identity (`ganesh-base`, creator `Navneet Prabhakar`) natively into SFT weights, never regex overrides. | **Locked** |
| **`D-02`** | `Dec 08–11` | **Pretrain Document Isolation & Zero-Replay Rule** | Enforce `<\|bos\|>` (`32759`) document boundaries, `0`-based intra-document RoPE resets, `-100` cross-document label masking, Per-Segment Native Causal FlashAttention-2 (`_extract_doc_segments` in [model.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/model.py)), and `replay_factor <= 1.0`. | **Locked** |
| **`D-03`** | `Dec 11` | **Autonomous Local M4 Execution & Frugal GPU Rule** | Any training, DPO, data packing, or evaluation manageable on the local Apple M4 MacBook Air (`24 GB` RAM, `$0.00`) runs immediately without waiting for confirmation. Every paid GPU proposal must show Local M4 (`$0.00`) and single-GPU Spot (`T4`/`L4`/`1x A100`) side-by-side before multi-GPU SKUs, with `+25%` hard USD caps and zero-token watchdogs. | **Locked** |
| **`D-04`** | `Dec 12` | **Public Release Namespace** | Publish base weights under `Executespec/ganesh-base` (keeping internal `v2.x`/`v3.x` tags out of external repo names) while preserving `>= 20 GiB` free local disk space (`~225+ GiB` maintained after snapshot cleanup). | **Done** |
| **`D-05`** | `Dec 12–13` | **Fleet / Orchestrator Strategy vs. Monolithic MoE** | Reject creative-writing bloat; optimize strictly for **operational precision**. Use `ganesh-base` (`360.8M`) as the shared trunk and operational **Orchestrator**, routing domain tasks to verifier-gated compact specialists (`ganesh-stem`, language-specific coding, `Laxmi` code review) instead of hosting heavyweight MoEs. | **Locked** |
| **`D-06`** | `Dec 13` | **Reject GPT-6.3 Astra Plan & Fix SFT Lineage** | Audit of [ganesh-knowledge-diagnosis.md](file:///Users/navneetprabhakar/Documents/git/image/inference/docs/ganesh-knowledge-diagnosis.md) exposed data-mix flaws; executed `+2.0B` + `+0.5B` targeted pretraining (`13.89B` cumulative tokens) and repaired 4-stage `<\|bos\|>`-isolated Orchestrator lineage (`200/240` `Confirm-240`, `330/600` strict regraded `Orchestrator-600` [`351/600` before `retry_allowed: false` polarity & status-only fix]). | **Done** |
| **`D-07`** | `Dec 14` | **Pause Premature Specialist Work; Benchmark Base First** | Halted early specialist drafts and cleaned temporary files to first benchmark `ganesh-base` (`13.89B`) honestly against `SmolLM2-360M`, `SmolLM2-135M`, `Gemma-3-270M PT`, and `Qwen2.5-0.5B` on their published suites. | **Done** |
| **`D-08`** | `Dec 14–15` | **Zero-Trust Forensic Audit of Prior Agent Harness** | Never accept another model's output unverified. Audited [eval_public_protocols.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/eval_public_protocols.py) against official `lighteval@ea46419a` and fixed **6 bugs**: (1) double `RMSNorm` (`BoolQ` `61.65%` was an artifact; true `13.89B` raw `acc` was `53.88%`), (2) exact `LogProbCharNorm(ignore_first_space=True)` + `PMI`, (3) bare `CSQA`/`OBQA` prompts & full `Winogrande` suffix scoring, (4) special-token masking in greedy decode, (5) offline-first `hf_hub_download` preventing macOS IPv6 ETag hangs, and (6) fused single-`lm_head` MPS batching (`4x` speedup). | **Done** |
| **`D-09`** | `Dec 15` | **Root-Cause Diagnosis of `13.89B` Base Recall & STEM Gaps** | Logged full evidence in [ganesh-base-gap-analysis.md](file:///Users/navneetprabhakar/Documents/git/image/inference/docs/ganesh-base-gap-analysis.md): conversational chat contamination inside base pretraining caused `"Answer:"` to emit `"I don't have..."` (`TriviaQA 0-shot = 0.07%`), and `7` core quantitative OpenStax textbooks (Calculus, College Algebra, Prealgebra, University Physics, Statistics, Organic Chemistry, Microbiology — `1,543` CNXML/MathML modules) were missing from `raw_data/openstax/`. | **Done** |
| **`D-10`** | `Dec 15` | **`$0.00` Overnight Local `+2.46M`-Token STEM/Recall Pilot** | Downloaded all `1,543` missing OpenStax STEM modules (`0` images), indexed `1,075,158` evaluation `13`-grams, and ran `150` local M4 MPS steps (`0%` chat). Lifted `TriviaQA 0-shot` `0.10% -> 6.80%`, `CSQA` `33.99% -> 43.08%`, and `ARC-Easy` `54.04% -> 60.48%` at `$0.00`, proving the data recipe before spending cloud dollars. | **Done** |
| **`D-11`** | `Dec 15` | **Approve Option-3 `+1.50B` Continual Base Pretraining (`4x A100` Spot)** | Packed `1,500,515,502` `0%`-chat, `13`-gram-decontaminated tokens (`0.9804` builder replay; `366,315` unique `4096`-token `train` windows vs `366,336` consumed windows across `8` probe + `5,724` midtrain steps = `21`-window / `0.0057%` boundary wrap, now blocked by `count_pretrain_train_windows` in [a100_4x_stem_1p5b_campaign.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/a100_4x_stem_1p5b_campaign.py)). Completed `5,724 / 5,724` steps (`val_loss 1.8770 -> 1.7371`) for **`$23.77`** (`$14.36` under `$38.13` cap) -> [ganesh-base-360m-pretrained-v3-4b](file:///Users/navneetprabhakar/Documents/git/image/inference/checkpoints/ganesh-base-360m-pretrained-v3-4b) (`15.39B` tokens). | **Done** |
| **`D-12`** | `Dec 15` | **Token Frugality & `~30-Minute` Update Cadence** | Eliminated short polling loops; enforce `~30-minute` concise executive-bullet status updates backed by zero-LLM-token background watchdogs, plus HTML benchmark reports emailed to `navneet.prabhakar007@gmail.com`. | **Locked** |
| **`D-13`** | `Dec 15` | **Verified `15.39B` `ganesh-base` Full Benchmark Gate & `85/15` WiSE-FT Check** | Completed all 4 verified `lighteval@ea46419a` suites ([smollm2_verified_15p39B_full.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/public_compare/smollm2_verified_15p39B_full.json), [gemma3_verified_15p39B.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/public_compare/gemma3_verified_15p39B_full.json)): **`6 of 9` `SmolLM2` `acc_norm` tasks rose** (`GSM8K` `0.91% -> 4.85%`, `TriviaQA` `0.07% -> 6.57%`, `CSQA` `33.99% -> 45.86%`, `ARC Avg` `41.31% -> 46.00%`, `MMLU-57` `28.71% -> 29.42%`, `OBQA` `32.00% -> 32.60%`; `HellaSwag`, `PIQA`, and `Winogrande acc_norm` dipped slightly while `Winogrande` raw `acc` rose `50.99% -> 51.85%`), plus `BoolQ` `53.88% -> 62.05%` (`Gemma-3` suite, beating `Gemma-3-270M PT` `6T` on `4/7` tasks). Both reports emailed. | **Done** |
| **`D-14`** | `Dec 15` | **Fork First Specialist: `ganesh-stem` Using Current `gcloud` Auth** | Fork `ganesh-stem` from pure `15.39B` `ganesh-base` using active `executespecv1` credentials (`gs://forge-ownbase-a100-20261110`) for all GPUs until developer-credit account switch is set up later. | **Locked** |
| **`D-15`** | `Dec 15` | **First `ganesh-stem` Pass (`60.08M` TIR-Only SFT on `1x L4` Spot + Local DPO)** | Built AST-sandboxed Python/SymPy verifier ([stem_verifier.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/stem_verifier.py)) and completed `981` SFT steps on `1x L4` Spot (`$0.70`, `val_loss = 0.3714`) + `24` local RSO-DPO steps (`$0.00`). Lifted `MATH-500 (TIR)` `0.0% -> 10.0%` and `Precision Gate 40` `17.5% -> 42.5%` (`missing_var` `9/10`), **but** audit exposed two issues: (1) `12,779` no-tool `NuminaMath-CoT` rows in `Bucket 3` had `PYTHON_STEM_TOOL` attached, causing `57%` tool-skipping on quantitative problems, and (2) TIR-only training left **`Tools-Off` neural arithmetic weak (`GSM8K CoT = 2.0%–4.85%`)**. | **Audited** |
| **`D-16`** | `Dec 15` | **Benchmark Transparency Rule (`Tools-Off CoT` vs. `Tools-On TIR`)** | Confirmed that Python arithmetic execution belongs to the harness while physical law selection, missing-variable detection, and equation formulation belong to model weights. Standard general models (`SmolLM2`, `Gemma-3`, `Qwen2.5-0.5B`) report `Tools-Off` only; math specialists (`Qwen2.5-Math`) report `CoT (Tools-Off)` and `TIR (Tools-On)` in two separate columns. Upgraded [eval_ganesh_stem.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/eval_ganesh_stem.py) (`--mode dual`) to always report both columns separately. | **Locked** |
| **`D-17`** | `Dec 15` | **Approve Option B: `119.40M`-Token Dual-Mode STEM SFT (`1x L4` Spot)** | Packed `119,397,637` tokens (`60.00M` Pure `Tools-Off CoT` + `59.40M` `Tools-On TIR`). Reached `1,904/1,904` steps (`$1.3873` < `$1.40` cap; `step-00001800-best` `val_loss=0.3892` downloaded -> [ganesh-stem-360m-dual-sft-v1](file:///Users/navneetprabhakar/Documents/git/image/inference/checkpoints/ganesh-stem-360m-dual-sft-v1)). Strict dual-column eval ([ganesh_stem_eval_dual_sft_v1_strict_dual.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/ganesh_stem_eval_dual_sft_v1_strict_dual.json)): **`Tools-Off CoT` surged** (`MATH-500 3.0% -> 10.0%`, `GSM8K 2.0% -> 10.0%`, `MMLU-STEM-19 25.26% -> 30.53%`, `Precision Gate 40 25.0% -> 30.0%` [`quant 4/20`]); `TIR` lifted `GSM8K 2.0% -> 7.0%` and `Precision Gate 40 25.0% -> 32.5%` (`quant 7/20`), while exposing `TIR` over-calling on conceptual/MCQ items (`41%` tool use on MMLU). | **Done** |
| **`D-18`** | `Dec 15` | **Permanently Reject `24 -> 32` Layer / Parameter Increase** | User explicitly locked `360.8M` (`24` layers) permanently: adding blank layers requires expensive healing pretraining and slows inference by `+33%`, whereas `360.8M` parameters at `15.39B` tokens are still far below their single-model capacity limit. All future gains come strictly from better data density and targeted supervision at `360,763,392` parameters. | **Locked** |
| **`D-19`** | `Dec 15` | **Expand `ganesh-stem` Corpus With NCERT, NEET, JEE & Competitive STEM** | Cached all `56` ungated Hugging Face files (`1.77 GB`, `0` errors via [download_open_stem_exams.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/download_open_stem_exams.py)) for **NCERT** (`vibhuiitj`, `NcertK12Math-LBT`), **NEET** (`medmcqa`, `MedMCQA-Mixtral-CoT`, `dipikakhullar/neet`), **IIT-JEE** (`grafite-jee-mains-qna-no-img`, `camel-ai`), and `OpenMathInstruct-2`, holding out **`JEEBench` (`515` JEE Advanced)** and **`NEET 2025/2026`** strictly for unseen evaluation. | **Cached** |
| **`D-20`** | `Dec 15` | **Cap `gpt-6.3-astra` Codex CLI Synthesis at `Required * 1.20` (`24.0M` Verified Tokens)** | Built [codex_astra_stem_factory.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/codex_astra_stem_factory.py) across `66` NCERT/NEET/JEE/Olympiad/GATE tracks with live AST-sandboxed Python verification. Completed and auto-stopped cleanly at **`24,110,728` verified tokens** (`22,543` dual-mode SFT conversations = `17.28M` tok + `13,192` textbook docs = `6.83M` tok, **`96.22%`** pass rate), preserving Codex CLI quota (`$1,000` API key untouched). | **Done** |
| **`D-21`** | `Dec 15` | **Patch All Codex Independent-Review Findings & Double-Check Across Both Models Simultaneously** | Audited [ganesh-independent-review-2026-12-15.md](file:///Users/navneetprabhakar/Documents/git/image/inference/docs/ganesh-independent-review-2026-12-15.md) and patched: (1) Draft-07 schema enforcement in [mcp_runtime.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/mcp_runtime.py), (2) strict `retry_allowed` (`False` & `True`) + status-only grading in [eval_orchestrator_large_codex.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/eval_orchestrator_large_codex.py), (3) blind MMLU single-letter extractor + missing-variable identity check in [eval_ganesh_stem.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/eval_ganesh_stem.py), (4) `MATH-500` + `<13`-word short-prompt banlist (`1,216,065` entries) in [build_stem_recall_local.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/build_stem_recall_local.py), and (5) problem-grouped splits (`0` cross-split prompt overlap) across builders. Local `$0.00` P0 Orchestrator trial lifted strict `Orchestrator-600` `330/600 -> 356/600` (`false_retry_allowed_claim 40 -> 0`) but over-collapsed Stage 6 DPO (`Confirm-240 200/240 -> 149/240`); held from promotion, keeping [orchestrator_2_5b_onpolicy_dpo](file:///Users/navneetprabhakar/Documents/git/image/inference/checkpoints/orchestrator_2_5b_onpolicy_dpo) (`200/240`). | **Done** |
| **`D-22`** | `Dec 15–16` | **Harden Unified GPU + Cloud TPU Stack ([tpus/](file:///Users/navneetprabhakar/Documents/git/image/inference/tpus) + [ganesh_core/](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core))** | Verified `2.75e-5` loss parity across `24` layers, unified `.u16` pretrain + `.sft.u16` `-100`-masked packed SFT shards (`BinaryPackedSFTDataset` + `PackedSFTShardDataset`, `41,461`-window parity), fixed JAX TPU bottlenecks (`jax.lax.scan` `24`-layer stack = `3.1x` faster compile, `512x512` `use_fused_bwd_kernel=True` Splash Attention, `1024`-chunked `lm_head`), added Queued Resources Spot controller + standalone `--internal-ips` Python 3.12 bundle, and fixed `gcloud storage cp` `-m` flag in [launch_comp_stem_tpu.py](file:///Users/navneetprabhakar/Documents/git/image/inference/tpus/launch_comp_stem_tpu.py). (`7/7` single & multi-chip `pmap` tests pass in `5.86s`). | **Patched (Awaiting Live TPU Smoke Test)** |
| **`D-23`** | `Dec 16` | **Step-1 Local RSO-DPO (`dual-v1`) + Two-Stage `+696M` Pretrain / `156M` Competitive STEM SFT (`comp-v1`) & Training Freeze** | (1) `$0.00` local RSO-DPO ([ganesh-stem-360m-dual-v1](file:///Users/navneetprabhakar/Documents/git/image/inference/checkpoints/ganesh-stem-360m-dual-v1)) lifted `GSM8K (TIR)` `7.0% -> 19.0%` (`tool_error 20% -> 4%`), `MATH-500 (TIR)` `8.0% -> 10.0%`, and `Precision Gate 40 (CoT)` `30.0% -> 35.0%`. (2) Completed `+696.0M` NCERT/OpenMath/NEET/JEE/Astra pretrain (`val_loss 0.5825 -> 0.4993`) + `156.0M` SFT on `4x A100` Spot failover (`$16.10` ledger, `0` active VMs) -> [ganesh-stem-360m-comp-v1](file:///Users/navneetprabhakar/Documents/git/image/inference/checkpoints/ganesh-stem-360m-comp-v1). Strict eval ([ganesh_stem_eval_comp_v1_strict_dual.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/ganesh_stem_eval_comp_v1_strict_dual.json)) lifted **`GSM8K (CoT)` `10.0% -> 16.0%`** (`5.0x` `SmolLM2-360M`) and cut **`MMLU (TIR)` tool over-calling `41.05% -> 4.21%`**, but unboxed Camel/MedMCQA prose adapters caused `80/95` empty `\boxed{}` extractions on `MMLU (CoT)` (`4.21%`) and lower TIR mix (`~24%`) + no post-SFT DPO raised `TIR` tool errors (`23%–40%`). **Decision:** Keep `dual-v1` as active STEM specialist, retain `comp-v1` pretrained/SFT weights on disk, and **pause all training** until TPU + personal GCP account (`~₹3,600/mo`) validation. | **Paused (Per User Directive)** |

---

## 3. Verified Benchmark Scorecard Snapshot (`Tools-Off` vs. `Tools-On`)

### A. `ganesh-base` (`360.8M`) — `100% Tools-Off` (`lighteval@ea46419a` Single-`RMSNorm`)

| Public Benchmark (`Tools-Off`) | `13.89B` Base | `15.39B` Base (`+1.50B` STEM/Wiki/Math) | `85/15` WiSE-FT Base | Reference Landmarks (`4T–18T` Tokens, `Tools-Off`) |
| :--- | :---: | :---: | :---: | :--- |
| **`GSM8K` 5-shot** (`n=1,319`) | `0.91%` | **`4.85%`** (`5.80%` on `n=500`) | `4.80%` (`n=500`) | Surpasses `SmolLM2-360M` `4T` (`3.2%`); trails `Qwen2.5-0.5B` `18T` (`33.4%`) |
| **`TriviaQA` 0-shot** (`n=3,000`) | `0.07%` | **`6.57%`** (`7.17%` cont.) | `6.20%` (`n=1,000`) | Surpasses `Qwen2.5-0.5B` (`4.3%`) & `SmolLM2-135M` (`4.1%`); trails `SmolLM2-360M` (`16.9%`) |
| **`BoolQ` 0-shot** (`n=3,270` raw `acc`) | `53.88%` | **`62.05%`** (`62.66%` norm) | — | Within `1.35` pts of `Gemma-3-270M PT` `6T` (`63.4%`) |
| **`CommonsenseQA`** (`n=1,221`) | `33.99%` | **`45.86%`** | `43.90%` | Surpasses `SmolLM2-360M` (`38.0%`) & `Qwen2.5-0.5B` (`31.6%`) |
| **`ARC-Easy`** (`n=2,376`) | `54.04%` | **`61.20%`** (`62.96%` raw) | **`61.53%`** | Surpasses `Gemma-3-270M PT` `6T` (`57.7%`) |
| **`ARC-Challenge` 0-shot / 25-shot** | `28.58%` / `32.51%` | **`30.80%` / `32.68%`** (`36.09%` PMI) | **`31.06%`** (`0`-shot) | Surpasses `Gemma-3-270M PT` `25`-shot (`28.2%`); `ARC Avg 46.0%` trails `SmolLM2-360M` (`53.0%`) |
| **`MMLU` All `57` Subjects** (`n=14,042`) | `28.71%` | **`29.42%`** (`29.89%` PMI) | — (`28.37%` STEM-19) | `conceptual_physics 37.45%`, `college_math 31.00%`; trails `SmolLM2-360M` (`35.8%`) |
| **`PIQA`** (`n=1,838`) | **`69.91%`** | `68.06%` | `68.34%` | Surpasses `Gemma-3-270M PT` (`67.7%`); trails `SmolLM2-360M` (`71.7%`) |
| **`HellaSwag` 0-shot / 10-shot** | **`42.82%`** / `42.00%` | `42.04%` / `41.50%` | — | Matches `SmolLM2-135M` (`42.1%`) & `Gemma-3-270M` `10`-shot (`41.4%`); trails `SmolLM2-360M` (`54.5%`) |

### B. `ganesh-stem` (`360.8M`) — Strict Dual-Column Tracking (`CoT Tools-Off` vs. `TIR Tools-On`)

| Model Checkpoint (`360,763,392` Params) | `MATH-500` `CoT` / `TIR` | `GSM8K` `CoT` / `TIR` | `MMLU-STEM-19` `CoT` / `TIR` (`Tool%`) | `Precision Gate 40` `CoT` / `TIR` | Status |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Unspecialized `360.8M` Orchestrator** | `3.0%` / `0.0%` | `2.0%` / `0.0%` | — | `17.5%` / `17.5%` | Baseline |
| **`ganesh-stem` `sft-v1` (`60M` TIR-Only)** | `3.0%` / **`11.0%`** | `2.0%` / `2.0%` | `25.26%` / `21.05%` (`16.8%`) | `25.0%` / `25.0%` | Superseded |
| **`ganesh-stem` `dual-sft-v1` (`119.4M` CoT+TIR)** | **`10.0%`** / `8.0%` | `10.0%` / `7.0%` | **`30.53%`** / `8.42%` (`41.1%`) | `30.0%` / **`32.5%`** | Retained |
| **`ganesh-stem` `dual-v1` (Step-1 `$0.00` Local RSO-DPO)** | `8.0%` / **`10.0%`** | `10.0%` / **`19.0%`** | `26.32%` / `11.58%` (`44.2%`) | **`35.0%`** / `22.5%` | **Active STEM** |
| **`ganesh-stem` `comp-v1` (`+696M` Pretrain + `156M` SFT, No DPO)** | `4.0%` / `5.0%` | **`16.0%`** / `2.0%` | `4.21%*` / `8.42%` (**`4.2%`**) | `27.5%` / `30.0%` | **Held (Format/TIR Audit)** |

*\*Note on `comp-v1`: `+696M` STEM pretraining lifted pure `GSM8K (CoT)` to `16.0%` (`5.0x` `SmolLM2-360M`) and `26.0M` `tir_qualitative_notool` rows cut `MMLU (TIR)` tool over-calling `41.1% -> 4.2%`, while unboxed Camel/MedMCQA prose caused `80/95` empty `\boxed{}` extractions on `MMLU (CoT)` and diluted Python TIR (`tool_error 23%–40%` pre-DPO).*

---

## 4. Cloud Spend & Cost-Governance Audit (`runs/*ledger*.json`)

| Campaign Ledger | Hardware SKU | Purpose | Preemptions | Final / Accrued USD | Hard Cap |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `campaign_ledger.json` | `A100` Spot | Initial `0 -> 8.39B` from-scratch base pretrain | `5` | `$128.44` | Within cap |
| `l4_stage2_3b_ledger.json` | `1x L4` Spot | `+3.0B` Stage-2 base pretrain (`-> 11.39B`) | `0` | `$42.69` | Within cap |
| `a100_v3_2b_ledger.json` | `A100` Spot | `+2.0B` v3 continual pretrain (`-> 13.39B`) | `3` | `$33.25` | Within cap |
| `a100_4x_targeted_500m_ledger.json` | `4x A100` Spot | `+0.5B` targeted knowledge pretrain (`-> 13.89B`) | `0` | `$8.78` | Within cap |
| `l4_stage1` / `v2.1`–`v2.3` / `v3_sft_dpo` (6 ledgers) | `1x L4` / `1x A100` Spot | Orchestrator SFT & on-policy DPO iterations | `12` | `$6.05` | Within caps |
| `a100_4x_stem_1p5b_ledger.json` | `4x A100` Spot | **`+1.50B` `0%`-chat STEM/Wiki/Math (`-> 15.39B`)** | `0` | **`$23.77`** | `$38.13` |
| `l4_ganesh_stem_sft_ledger.json` | `1x L4` Spot | `ganesh-stem` `60.08M` TIR-only SFT v1 | `0` | **`$0.70`** | `$0.70` |
| `l4_ganesh_stem_dual_sft_ledger.json` | `1x L4` Spot | **Option B `119.40M` Dual-Mode (`CoT + TIR`) SFT** | `3` *(auto-recovered)* | **`$1.39`** | **`$1.40`** |
| `tpu_comp_stem_ledger.json` (+ TPU debug probes) | `v5e` / `v6e` Spot | Cloud TPU live hardware profiling & Spot bootstrap trials | `2` | **`~$3.86`** | Stopped per rule |
| `a100_4x_comp_stem_ledger.json` | `4x A100` Spot | **`+696M` Competitive STEM Pretrain + `156M` SFT failover** | `0` | **`$16.10`** | `$16.10` |
| **Cumulative Project Cloud Spend** | — | **All base + Orchestrator + STEM runs to date (`0` active VMs/TPUs)** | `25` (`0` lost data) | **`~$265.03`** | — |

---

## 5. Paused State & Next Resume Plan (Awaiting User Input)

1. **System Paused (`$0.00/hr` Cloud Spend, `0` Active Background Tasks, `~246 GiB` Free Local Disk):**
   - `0` GCE GPU VMs and `0` Cloud TPU nodes/Queued Resources active across all regions.
2. **Next Actions When User Resumes:**
   - **Step A (`$0.00`):** Switch/evaluate personal GCP account (`~₹3,600/month` ≈ `~$42/month` Google credits) for regional Spot TPU (`v5litepod-4`, `v6e`) and Spot GPU (`1x L4`) quotas and org policies.
   - **Step B (`~$0.08`, `~3 min`):** Run a `10`-step `v5litepod-4` Spot verification test on the patched [tpus/](file:///Users/navneetprabhakar/Documents/git/image/inference/tpus) stack (`jax.lax.scan` + `512x512` Splash Attention + BF16 `safetensors` PyTorch round-trip).
   - **Step C (`$0.00` Local Fix Before Any Future STEM SFT):** Enforce `\boxed{}` output formatting on all open-corpus SFT adapters (`Camel-AI`, `MedMCQA`, `NCERT`) and maintain `>= 45%` Python-verified TIR weight before running post-SFT RSO-DPO on top of the `+696M`-pretrained `comp-v1` trunk.
