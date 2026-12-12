# ganesh-base

- **Model Name:** `ganesh-base`
- **Creator:** Navneet Prabhakar
- **Hugging Face Weights (Public Base):** [Executespec/ganesh-base](https://huggingface.co/Executespec/ganesh-base)
- **Origin:** 100% from-scratch random initialization (zero inherited open weights)
- **Parameters:** `360,763,392` (`90.7%` active Transformer block weights, `9.3%` tied 32,768-token BPE embeddings)
- **Geometry:** 24 layers, `d_model=1024`, 16 query heads / 4 KV heads (GQA), QK-RMSNorm, SwiGLU (`ffn_dim=3584`), RoPE (`theta=100,000`), full `4,096`-token causal context across all layers.
- **Attention & Document Isolation:** Per-segment native causal FlashAttention-2 (`F.scaled_dot_product_attention(..., is_causal=True, enable_gqa=True)`) with intra-document `<|bos|>` isolation, 0-based RoPE position resets per document, and cross-document `<|bos|>` loss masking (`-100`).

## Core Capabilities Targeted
1. **Multi-Turn English Conversation & Identity:** Natural assistant dialogue as `ganesh-base` (created by `Navneet Prabhakar`), with strict user vs. assistant persona separation and instructional clarity suitable for downstream teaching and tutor fine-tunes.
2. **Context Holding & User Corrections:** Multi-turn entity tracking, constraint retention, mid-conversation fact updates, and zero-leak state tracking across 4–5+ turns.
3. **Basic Maths, Algebra & BODMAS Routing:** Step-by-step mental BODMAS and algebra for small/medium expressions; automatic calculator tool delegation for large-digit or high-precision expressions.
4. **Native Internal & MCP Tool Calling:** Unified Draft-07 JSON Schema tool calling across internal Python functions and standard Model Context Protocol (MCP) JSON-RPC 2.0 servers (`stdio` and HTTP), with strict no-call abstention when tools are unnecessary.
5. **General Knowledge & Sentiment Analysis:** Textbook/encyclopedic grounding (ClimbMix, equation/table/code-preserving OpenStax CNXML/MathML, SQuAD) plus multi-turn sentiment and tone analysis.

## Current Progress & Honest Status
- **Pretrained Base (`Executespec/ganesh-base`):** Trained from random initialization across `13.55B` tokens (`val_loss = 1.7238`). Raw base scores `73.7%` turns (`140/190`, `11/40` full 4–5 turn dialogues) on our strict unseen 4-pillar suite with zero SFT steps.
- **Local Surgical Fine-Tuning (`$0.00` M4 MacBook Air):** Lifted unseen multi-turn turn accuracy to **`76.8%`–`81.9%`** across internal unseen suites (`146/190` Set C, `118/144` / `15/32` full cases Set D) and **`63.9%`** (`92/144`) on an independently authored Codex evaluation suite.
- **Work in Progress:** Standalone algebra phrasing, applied word problems, everyday factual recall under distraction, and brand-new tool schema reliability are actively being improved without increasing the `360.8M` parameter count.

## Repository Layout
- `ganesh_core/tokenizer.py` — 32,768 BPE tokenizer (`climbmix_32k.tiktoken`, binary-compatible with `.u16` shards) + chat/thought/tool encoder.
- `ganesh_core/model.py` — `GaneshLM` 360.8M Transformer with Per-Segment Native Causal FlashAttention-2, KV-cached generation, and `safetensors` checkpoint IO.
- `ganesh_core/trainer.py` & `ganesh_core/dpo.py` — Unified `mps` / `cuda` / `cpu` BF16 pretrain (with intra-document `<|bos|>` isolation), packed/unpacked SFT, and Calibrated Anchored DPO trainers with 20 GiB disk-floor guard and `safetensors` resume.
- `ganesh_core/bodmas.py` — Exact AST/Fraction BODMAS step-by-step solver, curriculum generator, and mental-vs-tool boundary router.
- `ganesh_core/verifiers.py` & `ganesh_core/onpolicy_worker.py` — Deterministic Python AST math/step verifier, zero-leak state snapshot verifier, Draft-07 JSON Schema MCP verifier, and on-policy RSO-DPO rollout collector.
- `ganesh_core/mcp_runtime.py` & `ganesh_core/builtin_mcp_server.py` — `InternalToolRegistry`, `MCPStdioClient`, `MCPHttpClient`, `ToolHub`, multi-turn `ChatSession`, and reference MCP JSON-RPC 2.0 `stdio` server.
- `ganesh_core/data_pipeline.py`, `ganesh_core/stage2_midtrain_data.py`, `ganesh_core/base_v3_packer.py`, `ganesh_core/stream_v3_2b_shards.py` — Equation/code/table-preserving OpenStax CNXML/MathML parser and zero-replay 4-stream `.u16` shard packers.
- `ganesh_core/build_track1_surgical_data.py` — Disjoint local surgical SFT data builder targeting multi-tool MCP, chained calculator escalation, and 5-turn state snapshots.
- `ganesh_core/evaluator.py`, `ganesh_core/eval_ood.py`, `ganesh_core/eval_sentiment.py`, `ganesh_core/eval_strict_7pillar.py`, `ganesh_core/eval_strict_4pillar_iit_teach_ready.py`, `ganesh_core/eval_unseen_set_d.py`, `ganesh_core/eval_unseen_set_e_codex.py` — Multi-tier evaluation suites including independently authored Codex Blind Set E.
- `ganesh_core/hf_publish.py` — Hugging Face Hub publisher for `Executespec/ganesh-base` and staging repos.
- `tests/test_foundation.py` — End-to-end verification tests.
