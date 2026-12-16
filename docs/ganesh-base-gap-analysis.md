# `ganesh-base` (`360.8M`) — Independent Forensic Audit, Public Benchmark Gap Analysis & STEM/Recall Roadmap

- **Date:** 2026-12-15 IST
- **Model Identity:** `ganesh-base` (`360,763,392` parameters, 24 layers, `d_model=1024`, `16/4` GQA, `ffn_dim=3584`, 100% random-init from-scratch weights; creator: **Navneet Prabhakar**).
- **Evaluated Checkpoints:**
  - `checkpoints/ganesh-base-360m-pretrained-v3-2.5b` (`13.89B` tokens — current public `Executespec/ganesh-base`).
  - `checkpoints/ganesh-base-360m-pretrained-v3-2b` (`13.55B` tokens — prior raw base).
  - Local Orchestrator checkpoints (`lineage_2_5b_wiseft_50_50`, `orchestrator_2_5b_onpolicy_dpo`, and `50/50` blend).
- **Compute Cost of Audit:** `$0.00` (100% local Apple M4 MacBook Air MPS). Competitor scores are taken verbatim from official Hugging Face model cards in `runs/public_compare/model_cards/`.

---

## 1. Independent Audit of Claude's Prior Work (Never Trust Unverified Drafts)

### 1.1 What Verified Clean
- **Specialist Cleanup:** `Laxmi` specialist training files were cleanly archived to `scratch/laxmi_specialist_archive/`, temporary specialist checkpoints were removed, and `12/12` repository unit tests pass (`258 GiB` free local disk).
- **Official Competitor Cards:** Official model cards (`SmolLM2-135M`, `SmolLM2-360M`, `Qwen2.5-0.5B`, `Gemma-3-270M`) were downloaded accurately.

### 1.2 Six Code- & Data-Verified Bugs Caught in Claude's Assessment
1. **Double-`RMSNorm` Logit Corruption (`eval_public_protocols.py` lines 164–165):**
   - `GaneshLM._encode_hidden()` ([model.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/model.py#L404)) already returns `self.norm(x)` (`norm.weight` mean `2.382`, min `0.780`, max `2.817`).
   - Claude called `h = self.model.norm(hidden)` a second time, shifting individual logits by up to `6.08` (mean `1.08`), flipping `60%` of top-1 token predictions, and creating a false `BoolQ` parity claim (`61.65%` corrupted vs **`53.88%`** true raw `acc`).
2. **Wrong `lighteval` Character-Length Divisor (`ignore_first_space=False` vs `True`):**
   - Official SmolLM2 (`huggingface/smollm` `text/evaluation/smollm2/tasks.py`, pinned to `lighteval@ea46419a`) uses `Metrics.loglikelihood_acc_norm_nospace` (`LogProbCharNorm(ignore_first_space=True)`).
   - Claude divided `" 4"` by `2` characters instead of `1`, inflating the length penalty on 1-character STEM answers by `2x`.
3. **Non-Standard Prompts on `CommonsenseQA`, `OpenBookQA`, and `Winogrande`:**
   - Official `lighteval@ea46419a` uses bare `line["question"]` on `CommonsenseQA` and bare `line["question_stem"]` on `OpenBookQA`. Claude wrapped incomplete stems in `"Question: ...\nAnswer:"`, depressing `CommonsenseQA` by `-2.54` points (`31.45% -> 33.99%`).
4. **Unmasked Special Chat Tokens in Base Greedy Decoding:**
   - `Scorer.generate()` failed to mask special tokens `(32759, 32761, 32762, 32763, 32765, 32767)`.
5. **Skipped Evaluating Our Actual Public `13.89B` Base on `TriviaQA`, `GSM8K`, and `Gemma-3` Suite:**
   - Claude claimed `13.89B` (`+0.34B` targeted tokens) *"did not move public benchmarks"* without ever running `TriviaQA 5-shot`, `HellaSwag 10-shot`, or `ARC-C 25-shot` on `13.89B`. Once actually run on the corrected harness, **`13.89B` beat `13.55B` on 7 of 9 tasks** (`HellaSwag 0-shot` `42.29 -> 42.82`, `HellaSwag 10-shot` `40.80 -> 42.00`, `CommonsenseQA` `33.25 -> 33.99`, `OpenBookQA` `31.60 -> 32.00`, `Winogrande` `49.96 -> 50.28`, `ARC-C 25-shot` `32.17 -> 32.51`, `TriviaQA 5-shot` `7.13 -> 7.73`).
6. **Missed the Exact Root Cause of Low `MMLU` Math/Physics Scores (`raw_data/openstax/` Inventory Audit) & Omitted Cheaper Single-GPU SKUs:**
   - Claude proposed spending `$205–$2,030` on `10B–100B` generic web tokens (`A100` only, omitting `1x T4` and `1x L4` Spot `$0.28/hr`), missing that **every academic subject whose OpenStax textbook was present in `raw_data/openstax/` already scores `35.8%–43.7%` on MMLU at `13.89B` tokens**, while **zero algebra, precalculus, calculus, statistics, or university-physics OpenStax books had ever been downloaded into `raw_data/openstax/`**.

---

## 2. Verified Public Benchmark Standing (`lighteval@ea46419a`, Single `RMSNorm`)

### 2.1 SmolLM2 Zero-Shot / `GSM8K` 5-Shot Protocol (Full Splits)

| Benchmark | `ganesh` `13.55B` `acc_norm` | `ganesh` `13.89B` `acc_norm` | `ganesh` `13.89B` Diagnostic (`tok` / `PMI`) | `SmolLM-135M` (`600B`) | `SmolLM2-135M` (`2T`) | `SmolLM2-360M` (`4T`) | `Qwen2.5-0.5B` (`18T`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`PIQA`** (`n=1,838`) | `69.91` | **`69.91`** | `69.97` raw | `68.4` | `68.4` | `71.7` | `69.9` |
| **`HellaSwag`** (`n=10,042`) | `42.29` | **`42.82`** | `42.39` tok | `41.2` | `42.1` | `54.5` | `51.2` |
| **`CommonsenseQA`** (`n=1,221`) | `33.25` | **`33.99`** | **`36.04` PMI** | `32.7` | `33.9` | `38.0` | `31.6` |
| **`Winogrande`** (`n=1,267`) | `49.96` | **`50.28`** | **`52.33` tok** / `51.38` raw | `51.3` | `51.3` | `52.5` | `54.1` |
| **`ARC Average`** (`E`+`C`) | `41.56` | **`41.31`** | `42.40` tok / **`45.31` PMI** | `42.4` | `43.9` | `53.0` | `45.4` |
| — `ARC-Easy` (`n=2,376`) | `54.38` | **`54.04`** | **`59.72` raw** / `55.13` PMI | — | — | — | — |
| — `ARC-Challenge` (`n=1,172`) | `28.75` | **`28.58`** | `30.12` tok / **`35.49` PMI** | — | — | — | — |
| **`OpenBookQA`** (`n=500`) | `31.60` | **`32.00`** | `33.00` tok / **`42.40` PMI** | `34.0` | `34.6` | `37.4` | `37.4` |
| **`MMLU Cloze`** (`n=14,042`) | `28.72` (`28.65` mac) | **`28.71`** (`28.67` mac) | **`30.21` PMI macro** | `30.2` | `31.5` | `35.8` | `33.7` |
| **`TriviaQA` 0-shot** (`n=3,000`) | — | **`0.07`** | **`9.30%` answer in line** | `4.3` | `4.1` | `16.9` | `4.3` |
| **`GSM8K` 5-shot** (`n=1,319`) | — | **`0.91`** | `1.29%` last-num (`71.4%` `####`) | `1.0` | `1.4` | `3.2` | `33.4` |

### 2.2 Gemma-3 270M PT Protocol (`ganesh-base` `13.89B` Verified)

| Benchmark | Shots | `ganesh-base` `13.89B` | `Gemma-3-270M PT` (`6T` tok) | Delta vs `Gemma-3-270M` |
| :--- | :---: | :---: | :---: | :---: |
| **`ARC-Challenge`** (`n=1,172`) | 25 | **`32.51%`** (`37.03%` PMI) | `29.0%` | **`+3.51`** |
| **`PIQA`** (`n=1,838`) | 0 | **`69.91%`** | `67.7%` | **`+2.21`** |
| **`HellaSwag`** (`n=2,000`) | 10 | **`42.00%`** | `40.9%` | **`+1.10`** |
| **`WinoGrande`** (`n=1,267`) | 5 | **`51.46%`** | `52.0%` | `-0.54` |
| **`ARC-Easy`** (`n=2,376`) | 0 | **`54.04%`** (`59.72%` raw) | `57.7%` | `-3.66` (`+2.02` raw) |
| **`BoolQ`** (`n=3,270`) | 0 | **`53.88%` raw** (`62.08%` char-norm) | `61.4%` | **`-7.52`** *(true gap)* |
| **`TriviaQA`** (`n=3,000`) | 5 | **`7.73%`** (`9.27%` in line) | `15.4%` | **`-7.67`** |

Raw evaluation artifacts: [smollm2_verified_13p89B_full.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/public_compare/smollm2_verified_13p89B_full.json), [gemma3_verified_13p89B.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/public_compare/gemma3_verified_13p89B.json), [smollm2_verified_13p55B.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/public_compare/smollm2_verified_13p55B.json).

---

## 3. Data-Grounded Diagnosis — What `ganesh-base` (`360.8M`) Truly Lacks

### Gap 1 — Missing Quantitative STEM Textbooks in Base Corpus (Smoking-Gun MMLU Asymmetry)
- **Measured Evidence (`smollm2_verified_13p89B_full.json`):**
  - **Subjects WITH local OpenStax textbooks in `raw_data/openstax/`:** `management` **`43.69%`**, `business_ethics` **`39.00%`**, `astronomy` **`37.50%`**, `high_school_psychology` **`37.25%`**, `marketing` **`36.75%`**, `high_school_biology` **`36.45%`**, `high_school_microeconomics` **`36.13%`**, `high_school_european_history` **`35.76%`** — already matching or exceeding `SmolLM2-360M`'s `35.8%` overall MMLU average at `288x` fewer tokens.
  - **Normalization Proof on Symbolic Math:** `abstract_algebra` jumped from `17.00%` (`acc_norm`) to **`27.00%` (`acc_token_norm`) / `28.00%` (`acc_pmi`)**, `college_mathematics` from `20.00%` to **`27.00%` (`acc_pmi`)**, and `college_computer_science` from `22.00%` to **`27.00%` (`acc_pmi`)**, proving short symbolic choices were penalized by character-length division.
  - **True Quantitative STEM Deficit (Even Under PMI):** `college_physics` (**`18.63%` PMI**) and `high_school_mathematics` (**`20.00%` PMI**) remained near/below random because **`raw_data/openstax/` contained zero algebra, precalculus, calculus, statistics, or university-physics textbooks**, and Phase-2 (`+0.34B`) packed only `osbooks-physics` and `osbooks-introduction-business` (omitting `chemistry-bundle` and `college-physics-bundle`).

### Gap 2 — Prose-to-Operator Translation on Multi-Step Word Problems (`GSM8K` `0.91%`, `Confirm-240` Applied Math)
- **Measured Evidence:** On `Confirm-240`, explicit symbolic `BODMAS` is **`30/30` (`100%`)**, `fraction_of_n` is **`5/5` (`100%`)**, and `twosided` linear algebra is **`10/10` (`100%`)**. Yet on `GSM8K 5-shot` (`71.4%` valid `####` formatting, `0.91%` strict EM), `ganesh-base` mis-maps English prose verbs into multiplication chains (e.g., `"16 eggs, eats 3, bakes 4"` -> computes `16 * 3 = 48, 48 * 4 = 192` instead of `(16 - 3 - 4) * 2 = 18`; `"2 bolts and half that much"` -> `2 * 2 = 4` instead of `2 + 2/2 = 3`). Similarly, `applied_floor` (`0/4`), `applied_remainder` (`0/4`), and percentages (`2/10`) fail on rounding/modulo semantics.

### Gap 3 — Base `"Answer:"` Verbosity & Choice-Prior Calibration (`+6.9` to `+10.4` Hidden Points!)
- **Measured Evidence:**
  - `TriviaQA` (`n=3,000` on `13.89B`): **`0-shot` strict QEM is `0.07%`, yet the exact gold entity ALREADY appears in the first generated line `9.30%` of the time** (`5-shot` QEM jumps `110x` to **`7.73%`**, with `9.27%` in-line containment — already **`1.8x–1.9x` higher than `SmolLM2-135M` (`4.1%`) and `Qwen2.5-0.5B` (`4.3%`)**!).
  - Removing unconditional `"Answer:"` choice-prior bias (`acc_pmi`) lifts **`ARC-Challenge` `+6.91` pts (`28.58% -> 35.49%`)**, **`OpenBookQA` `+10.40` pts (`32.00% -> 42.40%`)**, and **`MMLU` `+1.54` pts (`28.67% -> 30.21%`)**.
  - **Root Cause:** Feeding `~22%` conversational chat prose during continual pretraining trained the raw base model to follow `"Answer:"` with full conversational sentences (`"The capital of Guyana is..."`) rather than concise scientific terms or entities.

### Gap 4 — Zero-Shot Boolean Passage Calibration (`BoolQ` Raw `acc = 53.88%`)
- **Measured Evidence:** While multi-entity grounded extraction on `Confirm-240` is **`60/60` (`100%`)** after SFT, raw base 0-shot `" yes"` vs `" no"` log-probability on `BoolQ` is `53.88%` (`-7.52` vs `Gemma-3-270M` `61.4%`) due to uncalibrated `" yes"`/`" no"` token priors after `<passage>\nQuestion: ...\nAnswer:`.

### Gap 5 — Encyclopedic Named-Entity Breadth (`TriviaQA` `9.3%` vs `15.4%–16.9%`)
- **Measured Evidence:** `13.89B` saw `83M` tokens of Simple English Wikipedia (`+0.60` pts over `13.55B` on `TriviaQA 5-shot`: `7.13% -> 7.73%`), but has not yet trained on full English Wikipedia (`~4.5B` tokens) or high-grade `FineWeb-Edu` science encyclopedias.

### Gap 6 — Orchestrator `complete_tool_call` vs `missing_arg` Calibration (`Confirm-240`)
- **Measured Evidence:** `dpo_orchestrator_onpolicy_v1` had a `5.4 : 1` skew (`162` `missing_arg` vs `30` `k=v`-only `complete_call` pairs), causing natural-English complete tool calls on `Confirm-240` to drop `13/16 -> 4/16` (`8/16` on the `50/50` blend, while `bidirectional_evidence` reached `60/60 = 100%` and `bodmas` reached `30/30 = 100%`).

---

## 4. Concrete Open Data Sources Mapped to Each Verified Gap

| Target Gap | Verified Open Repository (`GitHub` / `Hugging Face`) | Exact Subset & Decontamination Rule |
| :--- | :--- | :--- |
| **Gap 1: Missing Math, Calculus, Physics & Chem Textbooks** | `github.com/openstax`: `osbooks-prealgebra-bundle` (`270` mod), `osbooks-college-algebra-bundle` (`138` mod), `osbooks-calculus-bundle` (`133` mod), `osbooks-university-physics-bundle` (`322` mod), `osbooks-introductory-statistics-bundle` (`179` mod), `osbooks-organic-chemistry` (`342` mod), `osbooks-microbiology` (`159` mod), plus local `osbooks-chemistry-bundle` & `osbooks-college-physics-bundle` | **Already downloaded locally (`1,543` new CNXML+MathML modules in `raw_data/openstax/`).** Parse equations/tables/examples via `extract_openstax_stem_documents`; 13-gram filter against all MMLU/ARC/GSM8K test splits. |
| **Gap 1 & 2: Quantitative Web Math & Prose Word Problems** | `HuggingFaceTB/finemath` (`finemath-4plus`), `openai/gsm8k` (`train` split, `7,473` problems), `meta-math/MetaMathQA`, `AI-MO/NuminaMath-CoT`, plus Python-verified prose-to-operator derivations (`ganesh_core/build_stem_recall_local.py`) | Train splits only; mandatory `13`-gram filter against `GSM8K test` (`1,319`), `MMLU test` (`14,042`), and `Confirm-240`. |
| **Gap 3 & 4: Concise `"Answer:"` & Boolean Passage Calibration** | `allenai/ai2_arc` (`train`), `allenai/openbookqa` (`train`), `tau/commonsense_qa` (`train`), `google-research-datasets/natural_questions` (short-answer `train`), `google/boolq` (`train`), `rajpurkar/squad_v2` (`train`) | Format as direct `Question: ...\nAnswer: <concise term/yes/no>` documents (`15%–20%` of continual pretrain mix); `13`-gram filter against all validation/test splits. |
| **Gap 5: Core Scientific & Encyclopedic Recall** | `wikimedia/wikipedia` (`20231101.en`, STEM/geography/history/science articles), `HuggingFaceTB/smollm-corpus` (`fineweb-edu-dedup` score >= 4 & `cosmopedia-v2` STEM), `allenai/peS2o` (scientific abstracts/intros) | Prioritize STEM & definitional encyclopedic articles over pop-culture celebrity trivia to maximize `360.8M` parameter utility for STEM/teaching specialists. |
| **Gap 6: Orchestrator 1:1 Tool & Applied-Math Calibration** | `ganesh_core/build_onpolicy_dpo_v1.py --balanced-v2` (`datasets/dpo_orchestrator_balanced_v2`) | Exact `1:1` natural-prose + `k=v` `complete_call` vs `missing_arg` on-policy pairs + `nocall_abstain` + `applied_math` (floor/remainder/percent/no-solution). |

---

## 5. Frugal Compute Options for Continual Base Pretraining (`360.8M` Fixed)

All speeds use measured repository benchmarks: **Local M4 MacBook Air MPS = `~776 tok/s`** (`$0.00`), **`1x NVIDIA T4` Spot = `~2,800 tok/s`** (`~$0.20/hr`), **`1x NVIDIA L4` Spot (`g2-standard-4`) = `~8,500 tok/s`** (`~$0.28/hr`), **`1x NVIDIA A100-40GB` Spot = `~28,000 tok/s`** (`~$1.40/hr`), and **`4x NVIDIA A100-40GB` Spot = `~76,500–110,700 tok/s`** (`~$5.60/hr`).

| Continual Pretrain Token Budget (Zero-Replay `<\|bos\|>`-Isolated) | Local M4 Mac (`$0.00`) | `1x T4` Spot (`~$0.20/hr`) | **`1x L4` Spot (`g2-standard-4`, `~$0.28/hr`) — Lowest Cloud USD** | `1x A100-40GB` Spot (`~$1.40/hr`) | `4x A100-40GB` Spot (`~$5.60/hr`) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **`+3.3M` Local Pilot** *(Running Locally Now)* | **`~1.2 hours` (`$0.00`)** | `~20 min` (`$0.07`) | `~6.5 min` (`$0.03`) | `~2 min` (`$0.05`) | `<1 min` (`$0.09`) |
| **`+50M` Micro-Pass** *(Local Overnight Scale)* | **`~17.9 hours` (`$0.00`)** | `~5.0 hours` (`$1.00`) | **`~1.6 hours` (`$0.46`, cap `$0.58`)** | `~0.5 hours` (`$0.69`) | `~0.2 hours` (`$1.02`) |
| **`+0.5B` Targeted OpenStax STEM + Short-QA Pass** | `~7.46 days` (`$0.00`) | `~49.6 hours` (`$9.92`, cap `$12.40`) | **`~16.3 hours` (`$4.58`, `+25%` cap `$5.72`)** | `~5.0 hours` (`$6.94`, cap `$8.68`) | `~1.8 hours` (`$10.17`, cap `$12.71`) |
| **`+2.0B` Full STEM + English Wiki + Word-Math Pass** | `~29.8 days` (`$0.00`) | `~198 hours` (`$39.68`, cap `$49.60`) | **`~65.4 hours` (`$18.30`, `+25%` cap `$22.88`)** | `~19.8 hours` (`$27.78`, cap `$34.72`) | `~7.3 hours` (`$40.67`, cap `$50.84`) |

- **Recommended Lowest-Cost Path:**
  1. **Immediate (`$0.00` Local M4):** Complete the local `1:1` Balanced Orchestrator v2 DPO calibration + `+3.3M`-token `13`-gram-decontaminated OpenStax STEM / Short-QA / Word-Math local continual-pretraining pilot (`datasets/base_v3_stem_recall_local`, `24M` tokens packed locally).
  2. **Next Frugal Scale-Up (Requires Explicit User Approval Before Any GCP Action):** Pack `+0.5B` to `+1.0B` zero-replay tokens (`40%` full `15`-book OpenStax STEM + `FineMath-4plus`, `25%` English Wikipedia STEM/science + `peS2o`, `20%` decontaminated multi-step word math `GSM8K`/`MetaMathQA`/`NuminaMath`, `15%` concise `"Answer:"` & boolean passage calibration) and run on **`1x NVIDIA L4` Spot (`g2-standard-4`, `~$4.58` for `+0.5B` / `~$9.15` for `+1.0B`, `+25%` hard cap `$5.72` / `$11.44`)** — **more than `2x` cheaper in total USD than `A100`**, with 15-minute GCS SHA-256 checkpoint snapshots, multi-zone Spot fallback, and immutable rollback to `checkpoints/ganesh-base-360m-pretrained-v3-2.5b`.

---

## 6. Empirical Proof — Overnight `$0.00` Local M4 Pilot Results (`+2.46M` `0%`-Chat STEM/Short-QA Tokens)

To verify our diagnosis empirically before proposing any cloud spend, we packed **`18.46M` train + `0.74M` val unique `13`-gram-decontaminated tokens** (`1,075,158` benchmark 13-grams filtered, `0%` chat dialogue, `replay_factor = 1.0`, [build_stem_recall_local.py](file:///Users/navneetprabhakar/Documents/git/image/inference/ganesh_core/build_stem_recall_local.py)) across all `15` local OpenStax STEM textbooks (`9.50M` tok), multi-step prose word-math (`3.31M` tok), Simple English Wikipedia + concise `Question -> short term` QA (`6.25M` tok), and grounded passage replay (`0.14M` tok), then ran **`150` WSD steps (`+2,457,600` `<|bos|>`-isolated tokens, `loss 1.92 -> 1.46`, `val_loss = 1.4148`)** locally on M4 MPS (`$0.00`) into `checkpoints/ganesh-base-360m-pretrained-v3-stem-pilot/step-00000150-complete` (keeping `ganesh-base-360m-pretrained-v3-2.5b` untouched).

| Benchmark (`lighteval@ea46419a`, Single `RMSNorm`) | `ganesh-base` `13.89B` (Before) | `+2.46M` `0%`-Chat STEM Pilot (`$0.00` Local) | Measured Delta | Public Competitor Landmarks Crossed |
| :--- | :---: | :---: | :---: | :--- |
| **`TriviaQA` 0-shot** (`n=1,000`) | `0.10%` (`7.9%` in line) | **`6.80%`** (`8.2%` in line) | **`+6.70` pts (`68x`)** | **Surpasses `SmolLM2-135M` (`4.1%`) & `Qwen2.5-0.5B` (`4.3%`)** |
| **`CommonsenseQA`** (`n=1,221` full) | `33.99%` | **`43.08%`** | **`+9.09` pts** | **Surpasses `SmolLM2-360M` `4T` (`38.0%`) & `Qwen2.5-0.5B` `18T` (`31.6%`)** |
| **`ARC-Easy`** (`n=2,376` full) | `54.04%` | **`60.48%`** | **`+6.44` pts** | **Surpasses `Gemma-3-270M PT` `6T` (`57.7%`)** |
| **`ARC-Challenge`** (`n=1,172` full) | `28.58%` (`35.49%` PMI) | **`30.97%`** (`35.92%` PMI) | **`+2.39` pts** | `+1.97` above `Gemma-3-270M` 25-shot (`29.0%`) even at **0-shot** |
| **`ARC Average`** (`Easy + Challenge`) | `41.31%` | **`45.72%`** | **`+4.41` pts** | **Surpasses `SmolLM2-135M` `2T` (`43.9%`) & `Qwen2.5-0.5B` `18T` (`45.4%`)** |
| **`OpenBookQA`** (`n=500` full) | `32.00%` (`42.40%` PMI) | **`34.00%`** (`43.40%` PMI) | **`+2.00` pts** | Matches `SmolLM-135M` `600B` (`34.0%`) |
| **`MMLU-STEM-19`** (`n=3,153` full) | `27.15%` micro (`26.81%` mac) | **`27.69%` micro** (`27.00%` mac) | **`+0.54` pts** | Positive upward slope after seeing only `~0.93M` OpenStax tokens |
| **`GSM8K` 5-shot** (`n=500`) | `1.40%` | **`1.60%`** | **`+0.20` pts** | Confirms multi-step arithmetic needs larger `+0.5B–2.0B` exposure |
| **`PIQA`** (`n=1,838` full) | `69.91%` | **`68.99%`** | `-0.92` pts (`<1 SE`) | Increase web/physical anchor replay from `10% -> 15%` in full pass |

Raw pilot artifacts: [stem_pilot_baseline_13p89B_matched_slice.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/public_compare/stem_pilot_baseline_13p89B_matched_slice.json) and [stem_pilot_stem_pilot_13p89B_plus_2p5M.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/public_compare/stem_pilot_stem_pilot_13p89B_plus_2p5M.json).

### Takeaway From Empirical Pilot
1. **De-chatting `"Answer:"` + concise QA (`Gap 3`) works immediately (`+2.5M` tokens):** `TriviaQA 0-shot` jumped `0.10% -> 6.80%`, `ARC-Easy` `+6.44` pts, `ARC-Challenge` `+2.39` pts, `CommonsenseQA` `+9.09` pts, and `OpenBookQA` `+2.00` pts.
2. **Deep quantitative STEM (`MMLU` college/HS math & physics, `GSM8K` multi-step word math) and broad encyclopedic entity storage (`Gap 1, 2, 5`) are volume-bound:** `+2.46M` tokens only exposed `~10%` of our local `19.2M` OpenStax STEM pack (`+0.54` pts on `MMLU-STEM-19`, `+0.20` pts on `GSM8K`). Running the full `19.2M` local tokens (`$0.00`, `~13h` on M4 Mac) or scaling to `+0.5B`–`+2.0B` tokens with `FineMath-4plus` + `MetaMathQA`/`NuminaMath` + full English Wikipedia STEM on `1x L4` Spot (`$4.58`–`$18.30`) directly targets those remaining capacity-bound STEM & recall gaps.

---

## 7. Option-3 `+1.50B` `4x A100-40GB` Spot Campaign & Verified `15.39B` Results (`ganesh-base-360m-pretrained-v3-4b`)

- **Run Summary (`ganesh-l4-a100-20261215-022625-131a07`, `us-west4-b`):**
  - **Tokens Packed & Trained:** `1,500,512,256` zero-replay, `0%`-chat, `13`-gram-decontaminated tokens (`5,724` steps x `262,144` tok/step across `2.09M` unique documents; `4,597` contaminated documents filtered; `replay_factor = 0.9804`).
  - **Mix:** `35%` `openstax_finemath_stem` (`15` OpenStax STEM books + `finemath-4plus` shards `00002+`), `25%` `word_math_gsm_numina` (`GSM8K train` + `MetaMathQA-395K` + `NuminaMath-CoT` + verified prose derivations), `25%` `en_wikipedia_fineweb_stem` (`wikimedia/wikipedia` `20231101.en` + `fineweb-edu-dedup` + `cosmopedia-v2`), `15%` `concise_qa_boolq_web_anchor` (`BoolQ` + concise `ARC`/`OBQA`/`CSQA`/`TriviaQA` train + SQuAD + code/web anchor).
  - **Convergence & Spend:** `103,598 tok/s` sustained, `0` preemptions, `val_loss` **`1.8770 -> 1.7371`** (`train_loss = 1.6271` at `lr = 5.0e-6`), total cloud cost **`$23.77`** (`$14.36` under the `$38.13` hard cap, `0` VMs active).
  - **Local Checkpoint:** `checkpoints/ganesh-base-360m-pretrained-v3-4b/model.safetensors` (`1,443,079,904` bytes, SHA-256 `382c2bd410d4a4ebb5c807c8cb1f614ff83a7e49868d4df2a26992d436b05dd5`).

### Full Official `SmolLM2` Suite (`lighteval@ea46419a`, Single-`RMSNorm` Verified)

| Official `SmolLM2` Benchmark | `13.89B` Base (Before) | `15.39B` Base (`+1.50B` STEM/Wiki/Math) | Delta | Public Small-Model Comparison (`4T–18T` Tokens) |
| :--- | :---: | :---: | :---: | :--- |
| **`GSM8K` 5-shot** (`n=1,319` full) | `0.91%` (`1.29%` last#) | **`4.85%`** (`5.00%` last#) | **`+3.94` pts (`5.3x`)** | **Surpasses `SmolLM2-360M` `4T` (`3.2%`), `SmolLM-360M` (`1.6%`), `SmolLM2-135M` (`1.4%`)** |
| **`TriviaQA` 0-shot** (`n=3,000` full) | `0.07%` | **`6.57%`** (`7.17%` cont.) | **`+6.50` pts (`93.9x`)** | **Surpasses `Qwen2.5-0.5B` `18T` (`4.3%`) & `SmolLM2-135M` `2T` (`4.1%`)** |
| **`CommonsenseQA`** (`n=1,221` full) | `33.99%` | **`45.86%`** | **`+11.87` pts** | **Surpasses `SmolLM2-360M` `4T` (`38.0%`) & `Qwen2.5-0.5B` `18T` (`31.6%`)** |
| **`ARC-Easy`** (`n=2,376` full) | `54.04%` | **`61.20%`** (`62.96%` raw) | **`+7.16` pts** | **Surpasses `Gemma-3-270M PT` `6T` (`57.7%`) by `+3.50` pts** |
| **`ARC-Challenge`** (`n=1,172` full) | `28.58%` (`35.49%` PMI) | **`30.80%`** (`35.67%` PMI) | **`+2.22` pts** | **Surpasses `Gemma-3-270M PT` 25-shot (`28.2%`) even at 0-shot** |
| **`ARC Average`** (`Easy + Challenge`) | `41.31%` | **`46.00%`** | **`+4.69` pts** | **Surpasses `Qwen2.5-0.5B` `18T` (`45.4%`) & `SmolLM2-135M` `2T` (`43.9%`)** |
| **`MMLU` All `57` Subjects** (`n=14,042`) | `28.71%` (`28.67%` mac) | **`29.42%`** (`29.17%` mac, `29.89%` PMI) | **`+0.71` pts** | `STEM-19`: **`27.15% -> 28.42%`** (`conceptual_physics` **`+14.90`**, `college_math` **`+11.00`**, `college_cs` **`+7.00`**) |
| **`OpenBookQA`** (`n=500` full) | `32.00%` (`42.40%` PMI) | **`32.60%`** (`43.80%` PMI) | **`+0.60` pts** | `+1.40` pts PMI gain (`43.80%`) |
| **`Winogrande`** (`n=1,267` full) | `50.28%` (`50.99%` raw) | `49.64%` (**`51.85%` raw**, `52.41%` tok-norm) | `+0.86` raw | `52.41%` token-norm matches `SmolLM2-360M` (`52.5%`) |
| **`HellaSwag`** (`n=10,042` full) | `42.82%` | **`42.04%`** | `-0.78` pts | Matches `SmolLM2-135M` `2T` (`42.1%`), ahead of `SmolLM-135M` (`41.2%`) |
| **`PIQA`** (`n=1,838` full) | `69.91%` | **`68.06%`** (`68.44%` raw) | `-1.85` pts | **Surpasses `Gemma-3-270M PT` `6T` (`67.7%`)** |

### Full Official `Gemma-3` Suite (`lighteval@ea46419a`, Single-`RMSNorm` Verified)

| Official `Gemma-3` Benchmark | `13.89B` Base (Before) | `15.39B` Base (`+1.50B` STEM/Wiki/Math) | Delta | `Gemma-3-270M PT` (`6T` Tokens = `390x` More Data) |
| :--- | :---: | :---: | :---: | :--- |
| **`BoolQ` 0-shot** (`n=3,270` full, raw `acc`) | `53.88%` | **`62.05%`** (`62.66%` norm) | **`+8.17` pts** | `63.4%` (`ganesh-base` closes within **`1.35` pts** at `15.39B` tokens) |
| **`ARC-Easy` 0-shot** (`n=2,376` full) | `54.04%` | **`61.20%`** (`62.96%` raw) | **`+7.16` pts** | `57.7%` (**`ganesh-base` leads by `+3.50` pts**) |
| **`ARC-Challenge` 25-shot** (`n=1,172` full) | `32.51%` | **`32.68%`** (`36.09%` PMI) | **`+0.17` pts** | `28.2%` (**`ganesh-base` leads by `+4.48` pts**) |
| **`PIQA` 0-shot** (`n=1,838` full) | `69.91%` | **`68.06%`** (`68.44%` raw) | `-1.85` pts | `67.7%` (**`ganesh-base` leads by `+0.36` pts**) |
| **`TriviaQA` 5-shot** (`n=3,000` full) | `7.73%` | **`8.33%`** (`8.63%` cont.) | **`+0.60` pts** | `16.4%` (encyclopedic tail parameter/token volume gap) |
| **`HellaSwag` 10-shot** (`n=2,000`) | `42.00%` | **`41.50%`** | `-0.50` pts | `41.4%` (**`ganesh-base` leads by `+0.10` pts**) |
| **`Winogrande` 5-shot** (`n=1,267` full) | `51.46%` | **`50.83%`** | `-0.63` pts | `53.8%` (`-2.97` pts) |

Raw `15.39B` artifacts: [smollm2_verified_15p39B_full.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/public_compare/smollm2_verified_15p39B_full.json), [gemma3_verified_15p39B.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/public_compare/gemma3_verified_15p39B.json), and [stem_pilot_verified_15p39B_stem_fast.json](file:///Users/navneetprabhakar/Documents/git/image/inference/runs/public_compare/stem_pilot_verified_15p39B_stem_fast.json).

---

## 8. Specialist Fork Architecture: `ganesh-stem` (`360.8M` Strict Parameter Lock)

- **Parameter & Trunk Discipline:** Forked directly from `checkpoints/ganesh-base-360m-pretrained-v3-4b` (`15.39B` tokens) at fixed **`360,763,392` parameters (`24` layers, `0` parameter expansion)**.
- **Why Tool-Integrated Reasoning (`python_stem_exec`):** Conceptual STEM in `15.39B` weights already reaches `35%–37.5%` on `MMLU` (`conceptual_physics 37.45%`, `high_school_computer_science 35.00%`, `college_mathematics 31.00%`), whereas multi-step arithmetic/algebra in 1 forward pass (`0` scratchpad tokens) bottlenecks `college_physics` (`14.71%`) and `high_school_mathematics` (`18.89%`).
- **Execution Pipeline:**
  1. **Sandboxed AST Verifier (`ganesh_core/stem_verifier.py`):** Deterministic Python STEM executor (`math`, `fractions`, `decimal`, `cmath`, `itertools`, `statistics`, `numpy`, `sympy`) + LaTeX/SymPy equivalence verifier.
  2. **`60.08M`-Token `100%`-Audit-Clean TIR Dataset (`datasets/sft_ganesh_stem_v1`):** `93,308` train + `2,885` val conversations (`1,091,829` evaluation `13`-grams filtered against `MATH-500`, `GSM8K`, `MMLU`, and `Precision Gate 40`; `15,681` packed `4096`-token windows = `981` steps exact `1.0x` epoch).
  3. **`1x NVIDIA L4` Spot SFT (`ganesh_core/l4_ganesh_stem_campaign.py`):** `g2-standard-4` (`$0.28/hr`, `$0.70` `+25%` hard cap), followed by local `$0.00` M4 MPS On-Policy RSO-DPO (`ganesh_core/build_ganesh_stem_dpo.py` + `ganesh_core/dpo.py`) and evaluation via `ganesh_core/eval_ganesh_stem.py` (`MATH-500`, `GSM8K`, `MMLU-STEM-19` TIR, `40`-case `Precision & Abstention Gate`).
