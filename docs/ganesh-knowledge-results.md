# Local maths and knowledge pilot

12 December 2026, Bengaluru. Private research by Navneet Prabhakar.

**Decision. Keep the pretrained parent.** The candidate missed the [pilot criteria](ganesh-data-plan.md) for algebra, knowledge consistency, reading evidence and arithmetic retention. It improved equal sharing, recall after a distraction and handling of missing tool arguments in these specific tests. No model was published or promoted.

## What changed

- **Maths.** The pilot passed 16 of 50 word problems, up from 3. Equal sharing accounted for 11 of 12 successes possible on that form. It passed 4/13 breakage problems, 1/12 tray problems and 0/13 taxi capacity problems. On 50 composite arithmetic expressions it scored zero, including when checking just the final number. This result does not measure all arithmetic.
- **Algebra.** The number of solutions with checked transformations rose from 1 to 4. Correct final answers alone fell from 8 to 6. For 8x + 28 = 132, the candidate correctly obtained 8x = 104, then gave x = 14. The next dataset should contrast exact division with tempting near answers and require a substitution check.
- **Knowledge.** Across 150 presentations of 50 facts the pilot matched 87 keys versus the parent’s 96. It answered both the first and last calendar month with January. On the 41 facts without an exact direct-question match in the scanned older data, consistent recall improved from 11 to 14. This small change is inconclusive.
- **Evidence.** In all 100 locker prompts the candidate included the other visitor’s HK code, whether the requested visitor’s assignment was given or absent. The task repeats one template and puts the distractor last. Reverse the order and swap entity roles in a fresh test to isolate recency bias.
- **Tools.** The candidate asked for the missing duration on all 20 cases and emitted no unwanted calls in 40 cases. These probes share one new lamp schema. They only test the first response. No real operation was executed.
- **Next decision.** Do not expand this mixture. First isolate arithmetic, factual recall and evidence reading. Use a different test family for confirmation. Keep this exam for regression testing only.

## Paired comparison

| Metric | Parent | Surgical | Pilot | Wins / losses vs parent | Change in points, 95% interval |
|---|---:|---:|---:|---:|---:|
| Arithmetic | 6/50 | 6/50 | 0/50 | 0 / 6 | -12.0 [-22.0, -4.0] |
| Algebra with checked steps | 1/50 | 0/50 | 4/50 | 3 / 0 | +6.0 [+0.0, +14.0] |
| Applied maths | 3/50 | 7/50 | 16/50 | 14 / 1 | +26.0 [+14.0, +40.0] |
| Fractions and percentages | 0/50 | 2/50 | 0/50 | 0 / 0 | +0.0 [+0.0, +0.0] |
| Direct fact | 42/50 | 40/50 | 35/50 | 2 / 9 | -14.0 [-26.0, -2.0] |
| Reworded fact | 18/50 | 22/50 | 21/50 | 7 / 4 | +6.0 [-6.0, +18.0] |
| Fact after distraction | 36/50 | 35/50 | 31/50 | 3 / 8 | -10.0 [-22.0, +2.0] |
| Correct in all three | 17/50 | 21/50 | 20/50 | 7 / 4 | +6.0 [-6.0, +18.0] |
| All three, previous exact match | 6/9 | 8/9 | 6/9 | 2 / 2 | +0.0 [-44.4, +44.4] |
| All three, no previous match found | 11/41 | 13/41 | 14/41 | 5 / 2 | +7.3 [-4.9, +19.5] |
| Supported locker assignment | 0/50 | 0/50 | 0/50 | 0 / 0 | +0.0 [+0.0, +0.0] |
| Unknown locker assignment | 0/50 | 0/50 | 0/50 | 0 / 0 | +0.0 [+0.0, +0.0] |
| Complete five-turn conversation | 11/40 | 8/40 | 12/40 | 8 / 7 | +2.5 [-15.0, +20.0] |
| Recall after distraction | 43/80 | 52/80 | 57/80 | 16 / 4 | +17.5 [+6.2, +28.8] |
| Complete tool arguments | 20/20 | 20/20 | 20/20 | 0 / 0 | +0.0 [+0.0, +0.0] |
| Clarifies missing duration | 0/20 | 0/20 | 20/20 | 20 / 0 | +100.0 [+100.0, +100.0] |
| Answers without a call | 1/20 | 4/20 | 17/20 | 16 / 0 | +80.0 [+60.0, +95.0] |
| Unwanted or malformed calls (lower is better) | 39/40 | 33/40 | 0/40 | 39 / 0 | -97.5 [-100.0, -92.5] |
| Supplies missing days (lower is better) | 20/20 | 20/20 | 0/20 | 20 / 0 | -100.0 [-100.0, -100.0] |

Each checkpoint received the same 550 cases, totalling 710 generated turns. The parent was ganesh-base-360m-pretrained-v3-2b. The surgical comparator was track1_surgical_sft_v2 at step 80. The pilot used step 119, selected solely by validation loss. Greedy batched BF16 decoding used the project tokenizer, a 256-token generation limit and no extra system message. Tool schemas were supplied only on tool cases.

Wins and losses compare matched cases. Recall uses the mean of the two recall turns per conversation. Intervals use 5,000 paired bootstrap samples of the rows, grouped by conversation or fact where applicable. They describe the sampled fixtures only. An interval with identical endpoints reflects zero observed variation across repeated fixtures. It does not establish certainty on other tasks.

Marks are automated screens. Numeric answers use the project verifier. The stricter algebra score requires at least two parseable equalities with equivalent solution sets and a final isolated root. Some valid explanations may be missed. Fact checks use word boundaries and aliases and may credit mentions without understanding. Sample responses were spot-checked, without an independent blinded human grader. The first draft repeated percentage questions. The fraction section was corrected and rerun for both baselines before the pilot data was built.

## Training record

| Step | Validation loss | Outcome |
|---:|---:|---|
| 119 | 1.1580 | Selected at 246,726 tokens |
| 238 | 1.2834 | Midpoint retained |
| 357 | 1.4412 | No improvement |
| 476 | 1.5008 | Full epoch retained |

The first attempt stalled after four updates under memory pressure. The successful restart used the unchanged parent, gradient checkpointing, MPS BF16 autocast, FP32 parameters, 2,560-token isolated packs, one pack per update and a cosine schedule with 15 warmup steps and 0.000015 peak learning rate. Training took 4,814 seconds at 207.7 non-padding tokens per second, including validation. The earlier 776 tokens/s planning reference overestimated sustained speed. Cloud spend was $0.

The run used 1,833 training conversations with 999,994 input tokens and 418,703 supervised tokens. Validation contained 224 conversations and 124,984 input tokens. The longest training conversation was 2,228 tokens. The short, medium and long counts were 1,032, 633 and 168. Many longer rows are revision exercises bundled by task. They do not test full 4,096-token retention.

## Source scope and limitations

- The [dated Simple English Wikipedia dump](https://dumps.wikimedia.org/simplewiki/20261201/) matched the published SHA-1. The inventory contains 500 leads split into 400 training, 50 development and 50 reserve articles. Topic counts were 106 science, 93 geography, 83 time and measurement, 79 objects, 75 life science and 64 society. Shortfalls were filled with eligible topics. The reserved articles are separate from the 550-case test.
- [Wikidata](https://www.wikidata.org/wiki/Wikidata:Licensing) supplied 13 checked capital pairs in training. Only a small query was cached. It does not contain full rank, qualifier and reference histories. Local OpenStax books supplied extractive completion examples. The training set uses a small number of original causal examples, so it does not establish broad scientific understanding. English Wikipedia expansion was deferred.
- Keep source revisions, author histories, licence and modification records with extracted passages. See [Wikimedia reuse terms](https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use). The pilot is private. No redistribution review has been performed.
- The audit found no shared full user conversations, no cross-split five-word shingle Jaccard matches at 0.8 or above, and no exact exam prompt in pilot training. Similar templates and repeated individual follow-ups remain. Nine direct fact prompts matched older local SFT files. Earlier pretraining exposure is unknown. This was a supervised pilot, with no new continual pretraining or DPO.

## Local reproduction

The scripts run from the repository root using the project virtual environment. Use a fresh output workspace for a new experiment. Generated data, predictions and weights are local and ignored by Git. The extraction script requires mwparserfromhell 0.7.3, installed for this run under runs/knowledge/lib.

1. Use raw_data/knowledge/simple.xml.bz2 and capitals.json plus the pinned local OpenStax folders. Run ganesh_core.knowledge_sources with arguments books wiki and PYTHONPATH=runs/knowledge/lib:.
2. Run ganesh_core.knowledge_eval with freeze and then baseline, followed by ganesh_core.knowledge_data and ganesh_core.knowledge_audit. Review the sample and source splits before training.
3. Run ganesh_core.knowledge_pilot with --check. The same module without arguments trains and generates the selected checkpoint’s predictions. Use --resume only for a matching interrupted run.
4. To reproduce this report’s table without training, run the following from the repository root.

```sh
.venv/bin/python -m ganesh_core.knowledge_score base surgical candidate
.venv/bin/python -m ganesh_core.knowledge_report
```

[Data audit](../runs/knowledge/audit.json), [overlap check](../runs/knowledge/leakage.json), [exam](../runs/knowledge/exam.jsonl), [graded responses](../runs/knowledge/candidate_graded.jsonl), [selected checkpoint](../checkpoints/knowledge_pilot/step-00000119-best) and [training configuration](../runs/knowledge/config.json).
