# ganesh-base (360.8M Clean-Slate Foundational Model)

- **Model Name:** `ganesh-base`
- **Creator:** Navneet Prabhakar
- **Origin:** 100% from-scratch random initialization (zero open weights)
- **Parameters:** `360,763,392` (`90.7%` active Transformer block weights, `9.3%` tied 32,768-token BPE embeddings)
- **Geometry:** 24 layers, `d_model=1024`, 16 query heads / 4 KV heads (GQA), QK-RMSNorm, SwiGLU (`ffn_dim=3584`), RoPE (`theta=100,000`), full `4,096`-token causal context across all layers.

## Core Capabilities Targeted
1. **Multi-turn English conversation & identity:** Natural assistant dialogue as `ganesh-base` (created by `Navneet Prabhakar`), with strict user vs. assistant persona separation.
2. **Context retention & user corrections:** Multi-turn entity tracking and mid-conversation fact updates.
3. **BODMAS & math routing:** Exact step-by-step `<|thought|>` mental BODMAS for small/medium expressions; automatic calculator tool delegation for large-digit or high-precision expressions.
4. **Internal & MCP tool calling:** Unified JSON Schema tool calling across internal Python functions and standard Model Context Protocol (MCP) JSON-RPC 2.0 servers (`stdio` and HTTP), with strict no-call abstention when tools are unnecessary.
5. **Basic general knowledge & grounded RAG abstention:** Encyclopedic and textbook grounding (ClimbMix, OpenStax, SQuAD) with explicit abstention on unstated facts.
6. **Multi-turn sentiment & tone analysis:** Polarity, mixed aspect breakdown, sarcasm/irony, double negation/litotes, dark-subject vs positive-review separation, mood-shift tracking, and constructive tone rewriting.

## Repository Layout
- `ganesh_core/tokenizer.py` — 32,768 BPE tokenizer (`climbmix_32k.tiktoken`, binary-compatible with GCS 10.03B ClimbMix `.u16` shards) + chat/thought/tool encoder.
- `ganesh_core/model.py` — `GaneshLM` 360.8M Transformer, KV-cached generation, and `safetensors` checkpoint IO.
- `ganesh_core/bodmas.py` — Exact AST/Fraction BODMAS step-by-step solver, curriculum generator, and mental-vs-tool boundary router.
- `ganesh_core/mcp_runtime.py` — `InternalToolRegistry`, `MCPStdioClient`, `MCPHttpClient`, `ToolHub`, and multi-turn `ChatSession`.
- `ganesh_core/builtin_mcp_server.py` — Reference MCP JSON-RPC 2.0 `stdio` server (`calculate`, `unit_convert`, `notes_store`, `stats_summary`).
- `ganesh_core/data_pipeline.py` & `ganesh_core/stage2_midtrain_data.py` — Local pretrain/midtrain `.u16` shard builders.
- `ganesh_core/codex_bulk_generator.py` & `ganesh_core/build_v2_2_datasets.py` — 209-category multi-turn dialogue generator and audited SFT/DPO v2.2 corpus builders.
- `ganesh_core/trainer.py` & `ganesh_core/dpo.py` — Unified `mps` / `cuda` / `cpu` BF16 pretrain, DDP unpacked SFT, and Anchored DPO trainers with 20 GiB disk-floor guard and `safetensors` resume.
- `ganesh_core/evaluator.py`, `ganesh_core/eval_ood.py`, `ganesh_core/eval_sentiment.py`, `ganesh_core/eval_strict_7pillar.py` — 6-Pillar macro, 240-case held-out OOD, 40-case multi-turn sentiment, and 70-case strict unseen 7-category evaluation suites.
- `ganesh_core/hf_publish.py` — Private-by-default Hugging Face Hub checkpoint publisher (`model.safetensors`, tokenizer bundle, and model card).
- `tests/test_foundation.py` — End-to-end verification tests.
