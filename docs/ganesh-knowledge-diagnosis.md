# What changed in the ganesh-base pilot

12 December 2026. Local diagnostic follow-up to the [first pilot report](ganesh-knowledge-results.md). No additional training.

**Keep the pretrained parent as the general baseline. Preserve step 476 for maths research.** The lowest validation loss picked step 119. That choice missed later improvements on some algebra and word-problem families. No checkpoint solved the combination of arithmetic, context and factual recall reliably.

## 1. Rechecking the original test across training

The same 550 cases were scored on all four checkpoints. Parent and step 119 predictions came from the original run. Steps 238 and 476 were newly generated. These are regression tests, since their results have already informed the investigation.

| Measure | Parent | 119 | 238 | 476 |
|---|---:|---:|---:|---:|
| Overall validation loss, lower is better | 1.372 | 1.158 | 1.284 | 1.501 |
| Composite arithmetic / 50 | 6 | 0 | 0 | 2 |
| Algebra, answer alone / 50 | 8 | 6 | 10 | 17 |
| Algebra, equivalent steps / 50 | 1 | 4 | 8 | 14 |
| Applied maths / 50 | 3 | 16 | 18 | 21 |
| Fractions and percentages / 50 | 0 | 0 | 2 | 2 |
| Direct fact / 50 | 42 | 35 | 34 | 32 |
| Same fact correct in three contexts / 50 | 17 | 20 | 21 | 19 |
| Complete five-turn conversations / 40 | 11 | 12 | 12 | 5 |
| Recall after distraction / 80 | 43 | 57 | 49 | 43 |
| Exact lamp calls / 20 | 20 | 20 | 15 | 16 |
| Asks for missing lamp duration / 20 | 0 | 20 | 20 | 20 |

The final checkpoint’s 21 applied successes comprised 11 equal-sharing, 9 subtraction, 1 multi-operation tray problem and 0 taxi-capacity problems. On the original knowledge test, the direct prompts lost more than the reworded prompts gained. The single score obscured these differences.

## 2. What the data actually taught

I reconstructed the trainer’s shuffle, pack order and first 119 updates. The reconstructed token count was 246,726, matching the saved checkpoint. There are three problems with the pilot I built.

- **The loss budget differed from the input budget.** Knowledge occupied 299,965 of 999,994 input tokens but 210,459 of 418,703 supervised tokens (50.3%). Evidence received 149,923 input tokens and 11,334 supervised tokens (2.7%). The trainer averages supervised tokens within each update, so these shares describe exposure, not exact gradient contributions.
- **The bundling step defeated the first-turn target.** Only 54 of 2,582 user turns containing an x equation in the algebra rows started a conversation (2.1%). Another 2,092 came after at least five prior turns. Step 119 had seen just 10 such first-turn cases. The plan called for at least half. In validation, only 4 of 301 started a conversation.
- **Diversity was overstated.** There were 5,518 knowledge responses but only 1,213 distinct answer strings. Each of four phase-change definitions appeared nine times. Just 11 bundled training rows carried an original causal explanation reference. An incomplete Karnataka sentence survived text cleanup and was repeated six times. Source disjointness alone cannot establish quality.

## 3. Can it execute the same maths when the question changes?

Each column below uses the same 20 sets of operands. Fresh diagnostics use the last numeric answer in a completed response. This is a permissive check, so answers with invalid steps can pass. The three division prompts have the same numeric result. Sharing and grouping ask different questions.

| Matched task / 20 | Parent | 119 | 238 | 476 |
|---|---:|---:|---:|---:|
| Addition | 20 | 11 | 20 | 18 |
| Subtraction | 20 | 16 | 20 | 20 |
| Multiplication | 16 | 11 | 15 | 18 |
| Division | 17 | 12 | 17 | 18 |
| Equal sharing in words | 0 | 16 | 17 | 19 |
| Groups of fixed size in words | 1 | 17 | 8 | 10 |
| All three division forms correct | 0 | 8 | 5 | 8 |
| b + a × (n − 7) | 3 | 0 | 0 | 0 |
| a × (n − 7) + b | 17 | 1 | 0 | 0 |
| b + a × x, with x already evaluated | 5 | 1 | 3 | 1 |

A second set changed the constant from 7 to 3 and the instruction from “Compute” to “Evaluate”. The parent again scored 19/20 with multiplication first and 3/20 with addition first. Step 119 scored zero both ways. The original 0/50 arithmetic result covered one composite form. It cannot describe single-operation skill.

For 20 fresh equations of the form ax + b = c, step 476 returned 10 correct final numbers. Only six also passed the strict transformation and divisor check. For 7x + 22 = 43 it wrote 7x = 27 and concluded x = 3. The answer happened to be correct.

**Position is only part of the problem.** On 20 sampled training equations with distinct positive roots, step 476 gave four right final numbers standalone and seven after the original three preceding exchanges. On 20 validation equations the corresponding counts were one and one. At step 119 the model used the expected wording on all 40 presentations of those validation equations, with zero right final numbers. The validation questions include a different algebra form. These probes do not isolate position as the sole cause.

## 4. Fact retention and using evidence

- In the training answers, the statement that Patna is the capital of Bihar appeared seven times. The parent answered the direct question correctly. Steps 119 and 476 returned “Bihar”. A statement about atmospheric nitrogen appeared eight times. Both checkpoints answered “Helium”.
- At step 476, the model could define condensation but labelled “gas to liquid” as evaporation. It defined melting correctly and called a solid becoming liquid “Solidification”. Supplying the relevant definition in the question recovered all four phase-change names. This small test was deliberately source-linked and includes familiar wording.
- On another 20 facts, direct answer matches were 13, 13, 14 and 15. With the answer supplied in a reference sentence, they were 20, 19, 19 and 20. This tests extraction. It does not demonstrate that a retrieval system can find the right sentence.
- The original locker prompt did not explicitly connect the visitor and the assigned locker. I corrected that ambiguity. Both the parent and step 119 got **0/20 when the requested visitor came first, 20/20 when last**. In all 40 missing cases per model, they returned the other visitor’s locker. On simpler badge prompts, the parent correctly resolved 38/40 targets in both orders, step 119 resolved 20/40, and later checkpoints resolved zero. The behaviour depends on the wording and entity representation.
- All pilot checkpoints asked for the missing duration on the original lamp schema. None correctly requested missing weeks or destination city across 20 fresh cases per checkpoint. Each attempted a call or emitted malformed call syntax. No tool was executed.

## 5. Why validation loss misled us

Recomputed assistant-token loss on the same development rows in BF16, scoring each conversation independently with right padding. The total matched trainer values within 0.001. Lower is better.

| Validation category | Parent | 119 | 238 | 476 |
|---|---:|---:|---:|---:|
| Algebra | 0.391 | 0.227 | 0.210 | 0.208 |
| Fractions | 0.620 | 0.376 | 0.285 | 0.255 |
| Applied maths | 0.406 | 0.310 | 0.350 | 0.495 |
| Arithmetic | 1.036 | 0.968 | 1.150 | 1.281 |
| Knowledge | 2.092 | 1.962 | 2.190 | 2.574 |
| Evidence | 0.924 | 0.075 | 0.010 | 0.007 |
| Conversation | 1.120 | 0.004 | 0.004 | 0.004 |

Validation supplies the correct previous tokens. Repeated answer scaffolding can become easy to predict even while numerical answers fail. The rise in overall loss is heavily affected by knowledge, which accounted for 25,168 prose-target tokens alone out of 51,775 supervised validation tokens. Evidence loss near zero coexisted with failure on the differently worded locker test. These are associations. The mixed training run cannot assign causation to a single data source or establish a model capacity limit.

## 6. Decision before the next run

1. Keep this suite for diagnosis. Freeze different wording families, entities and numbers for future decisions. Require equivalence after operand swaps, evidence reordering and direct versus inverse questions.
2. Fix data checks at the final serialized conversation level. Count first-turn tasks, repeated targets, unique relationships, answer-token share and malformed source text after bundling. Keep algebra exercises independent until first-turn coverage is met.
3. Separate the ability to choose an operation, compute its result and verify each step. For facts, test both directions and contrast easily confused concepts. For missing information, vary the argument type and entity order.
4. Keep the parent, step 119 and step 476 as separate comparators. Before any larger run, isolate a single change and judge it on generated answers plus retention checks. No checkpoint in this comparison qualifies as a general replacement.

## Evidence

The follow-up generated 3,940 additional test cases across saved checkpoints, including reruns of two 550-case exams. Repeated variants are correlated. Counts are diagnostic and cannot support population accuracy estimates. Some factual graders match aliases and can accept contradictions or miss synonyms. The phase-change examples above were read directly.

[Checkpoint scores](../runs/knowledge/deep/original.txt), [matched prompts](../runs/knowledge/deep/exam.jsonl), [matched results](../runs/knowledge/deep/results.txt), [position controls](../runs/knowledge/deep/context_counts.txt), [algebra controls](../runs/knowledge/deep/strict.txt), [training mix](../runs/knowledge/deep/mix.json), [validation loss](../runs/knowledge/deep/loss.json), [phase-change responses](../runs/knowledge/deep/facts/476.jsonl) and [local scripts and predictions](../runs/knowledge/deep/).
