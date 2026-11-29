# Why v0.1 rambled and the conversation stopped

## Reproduction

The local v0.1 checkpoint reproduced the six earlier inputs using its native chat format, tools disabled, greedy generation, a repetition penalty of 1.3 and a 128-token reply limit. The four first-turn inputs were 99–109 tokens, well within the 2,048-token window. The two later dog questions were sent to the same session. Their recorded prompt-token count is zero because the runtime blocked them before inference.

## Findings

1. **Answer selection failed before the cutoff.** The dog reply opened with “You and your dog have the same name.” The addition reply defined 17 and 8, and the apple reply claimed 12 remained. All three continued into irrelevant lists. Even the properly terminated neighbour reply invented “Iris.” Giving the decoder room to finish cannot undo those first tokens.
2. **The learned stopping behavior and the reply allowance interact.** All three rejected replies used exactly 128 generated tokens without a valid ending. With the dog reply allowance raised to 256, the first 128 token IDs were identical and the model emitted a proper ending at token 179. It continued giving naming advice. Separately, after supplying the concise replies “Pip.”, “25.” and “7.” as diagnostic prefixes, the end-of-reply token ranked 564th, 25,559th and 8,194th respectively. These are next-token ranks at three supplied boundaries, not free-generation accuracy scores.
3. **The runtime causes the block.** The native parser requires an assistant-end token on text replies. The broker marks a rejected frame as an error requiring reset. The next call sees the blocked flag and returns before generation. The two missing follow-ups provide no evidence about whether the model remembered the colour. See [native parser](../../cloud_training/nano_chat_format.py) and [broker](../../cloud_training/nano_serve.py).
4. **The historical curriculum plausibly contributes to verbosity.** The v0.1 training audit found 80 natural-dialogue sessions accounted for 32,288 of 43,183 supervised targets. Natural replies had median length 152.5 tokens and 121/190 exceeded 128. This supports a style mismatch. No controlled ablation isolates the share of the failure attributable to that mixture, pretraining, or the optimizer. See the [training-data audit](../ganesh-base-review-v1/REVIEW.md).

The 256-token and supplied-boundary experiments were diagnostic only. Before and after use the same 128-token budget and the same parser. Arithmetic is an observational check on an English-only pilot.
