# ganesh-base data and context plan

Private research by Navneet Prabhakar, 12 December 2026

**Decision.** Start with a small, controlled experiment on elementary maths, everyday knowledge and use of evidence. Keep the 360.8M architecture and tokenizer fixed. Find out whether the model can apply the same idea when the wording, numbers or position in a conversation change. Defer a full encyclopedia run until this experiment shows transfer.

## 1. What the first experiment must resolve

The independent local test used 62 generated turns per checkpoint. The surgical checkpoint answered 5 of 5 direct arithmetic questions, 0 of 3 equations and 2 of 6 applied problems correctly. It recalled 8 of 8 orders after a distraction, yet answered the same calendar question incorrectly in all four conversations. These are small diagnostic samples. They do not establish general accuracy.

| Observed weakness | Change to test | Evidence of improvement |
|---|---|---|
| Algebra fails on the first turn | Vary equation form and dialogue position independently. | Correct steps on new forms and values. |
| Confident invented answers | Pair answerable questions with versions missing evidence. | More justified refusals without losing correct answers. |
| Facts fail in conversation | Ask matched questions alone, after dialogue and with evidence. | Identify whether recall, distraction or reading causes the error. |

## Why breadth matters

In datasets/sft_v3/train.jsonl, 6,964 world_knowledge rows have 740 distinct opening questions. A pattern scan found 7,941 two-sided linear equations on user turn three and 56 one-sided equations on turn one. These counts describe different subsets. They suggest a bias worth testing, without proving its cause.

**First deliverable.** Build the held-out questions and answer rubrics in section 7 before generating training variants. Keep the previous 186 responses in runs/weight_review/independent/assessment.md as diagnostic history. Do not use those prompts as the final exam.

---

## 2. Sources and acquisition order

**Start with Simple English Wikipedia.** Use the [official dump index](https://dumps.wikimedia.org/simplewiki/latest/) to select a completed dated snapshot of pages-articles.xml.bz2. The December 2026 index lists roughly 362 MB compressed. Stream the XML, select article namespace 0, skip redirects and disambiguation pages, then extract the lead and coherent sections. Save article ID, revision, heading and permanent URL.

**Add structured facts selectively.** Use the [Wikidata Query Service](https://www.wikidata.org/wiki/Wikidata:SPARQL_query_service) for small cached queries covering named entities in the selected articles. Store entity and property IDs, labels, values, units, qualifiers, rank, references and extraction date. Exclude deprecated claims. Route disagreements and multiple valid values to review. Avoid downloading the [full entity dump](https://www.wikidata.org/wiki/Wikidata:Database_download) for this pilot.

**Use local textbooks for explanations.** Start with the existing contemporary mathematics, physics, biology and astronomy folders under raw_data/openstax. Extract definitions, worked examples and causal explanations. Keep equations, units, tables and their captions together. Reject passages whose meaning depends on an unavailable diagram. Check prior use before adding any passage to continual pretraining.

**Fill documented gaps.** Consult the [English Wikipedia dumps](https://dumps.wikimedia.org/enwiki/latest/) only for concepts still missing a clear explanation. Prefer short relevant sections. Defer Wikibooks, Wikiversity and other overlapping sources until the coverage report identifies a need.

## Rights and provenance

- Follow [Wikimedia reuse terms](https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use) for article text. Retain links to authorship history, licence, revision and changes. Exclude media and third-party quotations from this pilot.
- [Wikidata structured data](https://www.wikidata.org/wiki/Wikidata:Licensing) uses CC0. Treat linked prose and third-party websites separately.
- Check each textbook edition and third-party credit. The local contemporary mathematics LICENSE at commit 2319ce2 specifies [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/). Keep restricted material identifiable. Private use alone does not clear every source. Review terms again before distributing data or weights.

---

## 3. World knowledge and evidence

Build a concept inventory before collecting more text. Give each entry a stable ID, a plain-language definition, a supporting source span, accepted answers, typical confusions and a date if the claim can change. Start with 500 concepts. This is a proposed coverage target, not a count of verified material.

| Topic | Concepts | What to teach |
|---|---:|---|
| Everyday time and measurement | 80 | Calendars, elapsed time, units, order and direction |
| Physical and Earth science | 120 | Heat, motion, light, weather and the water cycle |
| Life science and environment | 80 | Organ functions, habitats and food chains |
| Geography and India | 100 | Maps, rivers, regions, states and neighbouring countries |
| Society and history | 60 | Timelines, institutions and stable historical facts |
| Everyday objects and processes | 60 | Materials, transport, tools and household processes |

## Worked example for evaporation

- **Recall.** Ask what evaporation means. Require liquid changing to vapour at the surface. Accept ordinary wording.
- **Transfer.** Ask why a wet shirt dries indoors. Require an explanation of water entering the air. Reject explanations requiring boiling.
- **Contrast.** Compare a drying shirt with droplets forming on a cold bottle. Require opposite phase changes and identify the source of the droplets.
- **With evidence.** Give a short observation of two trays under different conditions. Ask which dried first. Require the observed result even if the model expects a different outcome.
- **Missing evidence.** Remove the result and ask for the exact drying time. Require an explicit statement that the time cannot be determined.

Use these as authoring examples. Reserve unrelated concepts for the final test. Keep current officeholders, live prices and recent records in dated retrieval material. Track answers from memory separately from answers supported by a supplied passage.

---

## 4. Maths curriculum and verification

Start with problems that isolate one skill. Keep a structured representation of the quantities, operation, equation, exact answer and unit. Render the question from this record. Independently solve the rendered problem before admitting it.

| Share of maths tokens | Skill | Variation required |
|---|---|---|
| 20% | Arithmetic | Carrying, borrowing, signs, brackets, order of operations |
| 30% | Linear equations | One or both sides, reversed sides, missing coefficients, negative roots |
| 30% | Word problems | Change, comparison, groups, remainders, rates, time and units |
| 10% | Fractions and ratios | Equivalent fractions, proportions and percentages |
| 10% | Calculator decisions | Mental tasks, explicit requests, high precision and chained results |

## Teach distinctions that alter the answer

**Algebra.** For 4x + 7 = 31, require 4x = 24 and x = 6. Check by substitution. Pair with 31 = 4x + 7 and 4x − 7 = 31. Include no-solution and infinitely-many-solution examples with explicit labels. Put standalone equations on at least half of algebra examples. Vary the remaining positions across turns two to five.

**Applied maths.** With 23 pupils and six seats per car, four cars are required. With 23 pencils and six per full box, three boxes can be filled and five pencils remain. Grade the decision to round, the unit and the arithmetic separately.

## Admission checks

Extend ganesh_core/verifiers.py. The existing verify_step_equations can skip unparseable expressions. For generated algebra, compare the solution set after every transformation using exact rational arithmetic and check the final root in the original equation. Reject division by zero. Mark unsupported syntax as unverified and quarantine it.

Use ganesh_core/bodmas.py for arithmetic fixtures. Test invalid signs, correct answers with false steps, wrong units and made-up tool arguments. Grade the visible explanation when requested. Keep short answers for direct questions and worked solutions for teaching prompts.

---

## 5. How to vary the context

Allocate the pilot by actual non-padding input tokens after tokenization. Count supervised assistant tokens separately. Each record has one primary category, even if it exercises multiple skills.

| Primary category | Tokens | Composition |
|---|---:|---|
| Maths | 400,000 | Apply the skill shares in section 4. |
| World knowledge | 300,000 | Definitions, why questions, comparisons and misconceptions |
| Evidence and abstention | 150,000 | Matched supported, insufficient and conflicting evidence |
| Conversation and tools | 150,000 | Corrections, identity, no-call and missing arguments |

## A five-turn context test

1. Establish that Tara has a red folder and Omar has a blue folder. Ask for Tara’s colour.
2. Correct only Tara’s folder to green. Require confirmation without changing Omar’s state.
3. Ask an unrelated science question. Score its factual accuracy independently.
4. Ask for Omar’s current colour. Require blue.
5. Ask for Tara’s original and current colours. Require red and green in the correct order.

Rotate names, values, order, correction target and distractor topic. Include transfers between people and reversals of earlier corrections. Store a state snapshot after every turn for grading. Exclude snapshots and answer keys from the model input.

## Length and tool handling

Target 60% of conversations below 512 tokens, 30% from 512 to 1,535 and 10% from 1,536 to 4,096, counting the full chat including schemas and answers. Use relevant passages and plausible distractions. Never truncate the correction or answer. Move evidence between the beginning, middle and end.

Pair tools-on and tools-off prompts. When a required value is missing, ask for that value. A valid JSON call with an invented value fails. Use local mocks and score selection, arguments, result use and abstention separately. Include identity probes with a distinct user name in both modes.

---

## 6. Local pipeline and leakage controls

Keep the source records, extracted passages and training conversations separate. A passage may support several variants. Assign the parent to a split before generating any of them.

| Stage | Proposed local output | Acceptance rule |
|---|---|---|
| Acquire | raw_data/knowledge/ | Dated files, size, origin and rights recorded |
| Extract | datasets/knowledge/passages.jsonl | Coherent passages with intact units and source spans |
| Group | datasets/knowledge/groups.jsonl | No parent or near-duplicate family crosses splits |
| Generate | datasets/knowledge/sft/ | Chat messages, optional tools and separate grading keys |
| Review | runs/knowledge/audit.json | Coverage, rejects and token counts by source, skill and turn |

## Splits and deduplication

- Reserve 80% of families for training, 10% for development and 10% for final evaluation. Group article revisions, translations, linked topic duplicates and paraphrases. Group maths by operation structure and wording family before sampling numbers.
- For known concepts, separately test new wording on trained facts. For wholly held-out concepts, test reading with supplied evidence. Report each set independently. A fact withheld from this pilot may already exist in earlier weights.
- Normalize whitespace and punctuation for comparison while preserving signs and units. Remove exact matches. Flag near matches with five-word shingle Jaccard similarity of 0.8 or more. Inspect short questions and algebra structures separately. Check previous SFT and pretraining inventories where available.

## Packing and quality review

Use ganesh_core/tokenizer.py and the existing chat format. Supervise assistant turns only. For any later continual pretraining, isolate every document at BOS 32759, reset RoPE positions, mask cross-document labels with −100 and use the existing per-segment causal attention. Require replay_factor ≤ 1.0.

Review 25 random records per primary category plus all disputed facts. Fix and resample any family with a wrong key. Keep 20 GiB free throughout. Stream compressed inputs, check disk before each write and retain quarantined record IDs with reasons.

---

## 7. Evaluation and promotion criteria

Freeze the prompts, answer keys and grading rules before training. Run identical decoding on the chosen parent, the existing surgical checkpoint and each candidate. Use greedy decoding, the same tokenizer, fixed tool schemas and a 256-token response limit. Record truncation separately and count it as failure.

| Held-out set | Cases | Primary measure |
|---|---:|---|
| Maths | 200 | 50 each for arithmetic, algebra, word problems and fractions. Grade answer and step validity. |
| Knowledge | 150 | 50 facts asked directly, paraphrased and after a distraction. Require consistent answers. |
| Passage use | 100 | 50 supported and 50 missing-evidence cases. Track accuracy and false assertions separately. |
| Conversation | 40 | Five turns each. Score current state, original state, distractor and complete success. |
| Tool behaviour | 60 | 20 complete calls, 20 missing arguments and 20 unnecessary calls. |

## Decision rules for this pilot

- **Maths.** Seek at least five additional correct answers out of 50 in both algebra and applied maths versus the parent. Reject gains driven by invalid worked steps.
- **Knowledge.** Seek five additional facts out of 50 correct in all three contexts. Preserve supported-answer accuracy and reduce invented answers on missing evidence.
- **Retention.** Investigate any fall greater than five percentage points in arithmetic, conversation recall or tool selection. Block autonomous execution if any required argument is invented.
- **Uncertainty.** Report counts, paired wins and losses, and intervals grouped by fact or conversation. Treat these targets as proposed screening thresholds. Confirm borderline results on fresh families before scaling.

Use deterministic checks for exact quantities, state and schemas. Review causal explanations blind to checkpoint name. A response must answer the actual question without contradiction. Regrade a random 10% and all disputes. If tests influence revisions, move them to development and replace them before the next final comparison.

---

## 8. Execution sequence and budget

**First, establish the baseline.** Freeze the evaluation families and run the parent and surgical checkpoints locally. Audit 100 candidate examples. If the parent succeeds with a passage but fails without one, prioritize retrieval for that topic. If it fails with the passage, improve comprehension and evidence selection first.

**Then run one controlled pilot.** Start from ganesh-base-360m-pretrained-v3-2b. Keep the original immutable. Use the existing packed SFT trainer for one pass over 1,000,000 input tokens. Hold model shape, optimizer settings and chat formatting fixed. Log the effective learning rate and batch size. Save at 250k, 500k and 1M tokens. Choose on development results only.

| Device | Assumed tokens/s | Run time | Cost per run | Time and cost with 25% buffer |
|---|---:|---:|---:|---|
| M4 MPS | 776 | 21m 29s | $0.00 | 26m 51s, $0.00 |
| 1× T4 Spot | 1,000 | 16m 40s | $0.056 | 20m 50s, $0.070 |
| 1× L4 Spot | 3,000 | 5m 33s | $0.026 | 6m 57s, $0.032 |
| 1× A100 Spot | 10,000 | 1m 40s | $0.039 | 2m 05s, $0.049 |

The M4 estimate uses the project’s reference speed. At 351 tokens/s, closer to an earlier local SFT run, allow 47m 29s before buffering. Reforecast after 50 steps. GPU figures are illustrative compute-only assumptions at $0.20, $0.28 and $1.40 per hour respectively. Verify pricing and measured speed before use. Exclude startup, data preparation, evaluation, storage and transfers. The L4 assumption uses g2-standard-4.

**Default to local execution.** No paid GCP action without explicit approval. Resume an interrupted run from the last complete optimizer and model checkpoint. On regression, restore the parent and retain the failed run for diagnosis. Keep all weights private.

**Scale only after confirmation.** If one skill improves and the other stalls, isolate the weak category in a follow-up experiment. If neither improves, inspect errors and source coverage before increasing tokens or model size.
