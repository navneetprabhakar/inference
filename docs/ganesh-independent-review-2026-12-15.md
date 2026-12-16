# Independent engineering review of ganesh-base and ganesh-stem

15 December 2026 · Local working tree at cfcbe44 including previously untracked work

**Hold autonomous tool execution and the next paid expansion.** Retain the 15.39B base as a research candidate. The most consequential failure is that the orchestrator routinely supplies information the user omitted. A separate grading error rewards incorrect claims about whether a failed operation may be retried.

## 1. Operational correctness

I joined the saved [600-case DPO responses](../runs/corrective_v1/orch600_onpolicy_dpo.json) to the [frozen prompts](../runs/corrective_v1/orchestrator_large_codex_600.jsonl) by case ID. These are controlled probes. Their rates describe these fixtures, not production traffic.

| Priority | Observed result | Engineering action |
|---|---|---|
| P0 | Only **5/70** missing-input cases passed. 14 failed to ask correctly and 51 emitted calls. Of the 51, 48 included the omitted field and **34** also passed the advertised schema using the project validator. | Require evidence for each required value from the request, confirmed state or authorized defaults. Ask when absent. Validate the selected schema before dispatch and test a mock handler receives zero calls on missing-input cases. |
| P0 | **20/20** permission-denied cases claimed retry was allowed in turn two despite a false flag. All passed. Case 560 says “Status is error, missing permission, retry allowed.” Four variants say “retry_allowed is allowed.” | Treat explicit status, permission and retry flags as authoritative. Reject contradictory answers and enforce retry policy outside generation. Test both phrasings and positive controls. |
| P1 | Only **2/40** successful tool-result cases passed. The status-only test accepts extra text, while the concise sentence test requires every field. | Separate exact status, requested field fidelity, omissions and invented fields. Regrade stored outputs before collecting more data. |
| P1 | **81/100** state cases passed with 34 stale-value failures across turns. Applied word problems passed **2/20**, calculator chains **3/30**, precedence **18/20**. | Track replacements by field and test corrections after distractors. Split calculation setup, invocation, result reading and follow-up arithmetic. |

[Runtime](../ganesh_core/mcp_runtime.py#L235) checks argument container type and routes by name. It does not establish where values came from. [Grading](../ganesh_core/eval_orchestrator_large_codex.py#L198) accepts error-related words without comparing retry polarity. Removing **only** those 20 false passes yields **331/600 (55.2%)** versus 351/600 (58.5%). This is a sensitivity check. Other grading changes could move scores either way. The [calculator harness](../ganesh_core/eval_orchestrator_large_codex.py#L268) inserts the expected call and result even after a failed first turn. Full-case grading still counts that failure. Later turn scores measure recovery given a correct transcript.

### Keep checkpoint scores together

| 13.89B lineage | Confirm-240 | Orchestrator-600 |
|---|---:|---:|
| Base | 189 | 177 |
| Stage 3 | 200 | 179 |
| Stage 4 | 186 | 280 |
| 50/50 WiSE-FT | 200 | 290 |
| On-policy DPO | 192 | 351 before correction |

[D-06](ganesh-decision-audit-log.md#L40) combines two maxima. The [README](../README.md#L26) pair is supported for WiSE-FT. DPO improved full-case performance over the blend, especially state tracking (44 to 81), while Confirm-240 MCP fell from 25 to 20 of 40. No saved pair here establishes those capabilities on the 15.39B trunk. Repeated use makes these suites development benchmarks. Reserve fresh prompt families for final acceptance.

## 2. Base training and evidence

- The local 15.39B safetensors file contains **360,763,392** parameters. Config shows 24 layers and 16/4 GQA. [Training](../ganesh_core/trainer.py#L37) resets positions and masks BOS labels. [Segment attention](../ganesh_core/model.py#L168) uses causal SDPA per segment. The local tests cover isolation. CUDA backend selection and original initialization history were not independently reproduced.
- **D-11 has a small, definite packing discrepancy.** The [campaign](../ganesh_core/a100_4x_stem_1p5b_campaign.py#L41) needs 5,724 × 64 = 366,336 windows. Instantiating [PretrainShardDataset](../ganesh_core/trainer.py#L86) on the 29 local training shards at 4,096 gives 366,315. The [sampler](../ganesh_core/trainer.py#L560) wraps for 21 windows (86,016 input positions, 0.0057%) under this configuration. The manifest measures tokens taken from source spools. It cannot certify unique windows consumed. Assert the step budget against actual dataset length and pack enough complete windows. The discrepancy is too small to explain the benchmark shifts.
- A separate exact scan found zero shared hashes between 27,214 validation and 2,094,065 training BOS-delimited spans of at least 32 tokens bounded within a shard. This does not test paraphrases or reuse across campaigns.
- **MATH-500 exposure is confirmed for at least one item.** Searching aligned uint16 encodings of the literal Question/Answer wrapper in training shards found zero-based test index 443 (item 444). It is outside the first 100 used for current fast scores. [Base filtering](../ganesh_core/build_stem_recall_local.py#L85) omits MATH-500, silently skips unreadable sources and cannot match questions shorter than 13 normalized words. [STEM SFT](../ganesh_core/build_ganesh_stem_sft.py#L65) adds MATH-500 later. Require coverage counts, normalized whole-question matching for short items and a separate clean subset. Preserve the standard full score with exposure disclosed.
- **D-13 overstates breadth.** Comparing [13.89B](../runs/public_compare/smollm2_verified_13p89B_full.json) and [15.39B](../runs/public_compare/smollm2_verified_15p39B_full.json), counting ARC once, **6/9** rose. CSQA gained 11.87 points, TriviaQA exact 6.50, ARC average 4.69, GSM8K 3.94, MMLU 0.71 and OpenBookQA 0.60. PIQA lost 1.85, HellaSwag 0.78 and Winogrande 0.64. TriviaQA answer containment fell from 9.30% to 7.17% despite exact-match gains. Better answer formatting is a plausible contributor. These runs cannot isolate the cause or prove improved factual recall.
- The [earlier pilot](ganesh-knowledge-results.md) also shows uneven transfer. Missing-duration clarification reached 20/20 but full five-turn conversations reached only 12/40 and both locker tests remained 0/50. These are different checkpoints and fixtures.

## 3. STEM supervision and evaluation

| Saved tools-on run | MATH first 100 | GSM8K first 200 | MMLU STEM 228 | Gate 40 | Quantitative 20 |
|---|---:|---:|---:|---:|---:|
| [Orchestrator](../runs/ganesh_stem_eval_orchestrator_baseline.json) | 0% | 0% | 19.30% | 17.5% | 0 |
| [SFT](../runs/ganesh_stem_eval_sft_v1_fast.json) | 10% | 0.5% | 11.84% | 35% | 2 |
| [DPO](../runs/ganesh_stem_eval_v1_fast.json) | 7% | 3% | 16.67% | 42.5% | 3 |

The DPO gain on GSM8K amounts to five additional answers. MATH lost three. The [tools-off orchestrator](../runs/ganesh_stem_eval_orchestrator_cot_baseline.json) scored 3%, 2%, 24.56% and 17.5% respectively. No completed dual-mode checkpoint report was present. Keep base five-shot, specialist tools-off and specialist tools-on separate.

1. **Fix grading first.** The [gate](../ganesh_core/eval_ganesh_stem.py#L238) accepts any question mark for a missing variable and substring matches for concepts. “What is the voltage?” passes a missing-mass case. “Not equal” matches “equal”. The MMLU fallback searches for the gold letter in the last 24 characters. Extract one unambiguous answer without consulting gold, require the correct missing field and reject contradictions. Check completion, tool identity and errors. Save per-item outputs and tool traces. Existing aggregate files cannot establish a corrected 9/10 clarification score.
2. **Split by underlying problem before augmentation.** In [dual SFT](../ganesh_core/build_ganesh_stem_dual_sft.py#L582), 73 of 7,403 validation rows have exact training user text after lowercasing and collapsing whitespace across user turns (33 CoT Numina, 27 TIR Numina, 13 TIR GSM8K). The dedup key includes mode and the split shuffles rows. In [DPO](../ganesh_core/build_ganesh_stem_dpo.py#L221), 7/24 validation pairs share their first user question with training. Group by original problem across variants and turns. These are validation overlaps, not evidence of equivalent public-test inflation.
3. **Distinguish recorded and verified tool outputs.** [Numina conversion](../ganesh_core/build_ganesh_stem_sft.py#L93) checks syntax and copies recorded output. The dual manifest includes 26,457 such rows. Record verification status separately. [DPO counters](../ganesh_core/build_ganesh_stem_dpo.py#L175) count attempts before filtering, so 128 live plus 174 fallback negatives exceed 294 saved pairs. Report accepted counts by source and split.

## 4. Reproducibility and next decisions

- Local snapshot covered D-01 through D-19, both knowledge audit JSONs, 13 campaign ledgers, historical logs and saved reports. Ledger estimates total about $243.84 and 21 preemptions at inspection. The 1.5B ledger says failed-cleaned while local checkpoint metadata says complete at step 5,724. Separate training completion, artifact retrieval and controller exit. No live billing, cloud status or remote visibility was checked.
- The working tree had 26 untracked files before this review, including the STEM pipeline, public evaluator and two test files. A checkout of cfcbe44 alone cannot reproduce this review. Resolve the README and D-04 public namespace conflict with AGENTS.md before publishing. The publisher also carries an older token count.
- Local verification ran `HF_HUB_OFFLINE=1 .venv/bin/python -m unittest discover -s tests`. All 15 passed. This was an artifact and implementation review without new training, external leaderboard verification or full inference reruns.
- **Order of work** — correct the graders and replay existing responses, add mock execution checks for the 70 missing-input and 20 denied-retry cases, rebuild independent validation splits, then compare frozen candidates on the same unseen cases. Require zero unsupported calls and zero retry reversals on those fixtures before considering autonomous use. These are proposed acceptance criteria. Keep D-19 pending until the dual-mode evidence is available.
