# ganesh-base Foundation Model — Operating Rules

- **Canonical Identity:** Model name is **`ganesh-base`**; creator is **`Navneet Prabhakar`**. This identity must be trained natively into the model weights across diverse SFT conversations (both tools-off and tools-on, clearly separating the user's name from the assistant's name `ganesh-base`), never faked with regex answer overrides.
- **Goal & System Architecture:** Build a 100% from-scratch (random-init, zero open weights) ~360.8M dense foundational model (`<1B` hard cap) optimized strictly for **operational precision** (not creative writing or trivia essays). `ganesh-base` (`360.8M`) serves as the **core Orchestrator & shared trunk** for a verifier-gated fleet of compact (`360.8M` up to `500M`) domain specialists (language-specific coding, `Laxmi` code review, tool-augmented IIT-grade STEM, simple teaching), replacing monolithic MoEs on lightweight infrastructure. Core trunk capabilities:
  1. Operational task routing, decomposition, and natural multi-turn English execution without persona inversion.
  2. Context holding, entity/state tracking, and zero-leak user corrections across 4–5+ turns.
  3. Stepwise mental BODMAS/algebra for simple expressions plus strict tool/specialist delegation for heavy math, STEM, or code tasks.
  4. Native internal tool calling and standard Model Context Protocol (MCP) tool calling, with missing-argument clarification and strict no-call abstention when tools are not needed.
  5. High-fidelity grounded passage/diff reading and explicit abstention when evidence is missing.
  6. Clean `base` and `orchestrator/instruct` checkpoints suitable for branching `360M–500M` downstream specialists (including zero-reinit depth expansion `24 -> 32` layers to `~474M` when a specialist needs extra reasoning depth).
- **External Release & Naming Discipline:**
  - Keep all `v2.x` / `v3.x` labels strictly internal.
  - External Hugging Face repositories are simplified to `adminspec/ganesh-base` and `adminspec/ganesh-instruct` only, kept `private=True` until final release-grade criteria are explicitly approved by the user.
- **Hardware & Cost Discipline:**
  - Local machine: Apple M4 MacBook Air (10-core CPU, 10-core GPU, 24 GB RAM). Use local CPU/MPS for all data curation, tokenization, BODMAS/MCP synthesis, unit/smoke tests, evaluation, and local serving.
  - **Autonomous Local Training Rule:** If any training, fine-tuning, DPO, data generation, or evaluation can be managed locally on this M4 MacBook Air (`$0.00` cloud cost), proceed immediately without waiting for user confirmation.
  - Preserve at least 20 GiB free local disk space at all times.
  - **Frugal Self-Funded GPU Rule:** Every training proposal MUST state: (1) **exact estimated time on this M4 MacBook Air (`$0.00`, at measured `~776 tok/s` MPS)**, and (2) **cheaper single-GPU Spot options first** (`1x T4` Spot, `1x L4` Spot `g2-standard-4` `~$0.28/hr`, `1x A100` Spot `~$1.40/hr`) with total USD cost and duration before ever proposing multi-GPU `4x A100` instances.
  - **Zero paid GCP actions without explicit user approval.** Every GCP GPU proposal must state: local M4 Mac time (`$0`), cheaper GPU SKU comparison (`$/run` + hours), +25% buffer, fallback strategy, and checkpoint rollback strategy.
  - **LLM Token Frugality:** Never use frequent polling cron loops for cloud jobs; attach a zero-LLM-token background `watchdog` with a single long `NotificationTimeoutSeconds` so the conversation only wakes on completion or error.
- **Engineering & Infrastructure Standards:**
  - **Attention & Pretrain Isolation:** Always isolate packed pretraining documents at `<|bos|>` (`32759`) with 0-based intra-document RoPE resets, `-100` cross-document `<|bos|>` label masking, and Per-Segment Native Causal FlashAttention-2 (`_extract_doc_segments` in `ganesh_core/model.py`; zero `T x T` mask allocation and zero Triton/`Python.h` dependency).
  - **Zero-Replay Pretrain Packing:** Maintain `replay_factor <= 1.0` for continual base pretraining shards and preserve equations, code, and tables when parsing OpenStax CNXML/MathML.
  - **Deterministic Verification:** Grade math steps, zero-leak context state, and Draft-07 MCP tool schemas via `ganesh_core/verifiers.py` for both SFT filtering and on-policy RSO-DPO.
  - **macOS IPv6 & Offline VM Reliability:** Use IPv4-forced `curl -4` REST transfers for large (`>= 10 MB`) GCS uploads/downloads on macOS (`PYTHONPATH=/tmp/ganesh_ipv4_only:.`), and bundle `vendor_wheels/` inside `code.tar.gz` for `--no-address` GCE Spot VMs.
- **Code Quality:**
  - Keep the codebase minimal, readable, and modular under `ganesh_core/` and `tests/`. Do not add bureaucratic hash-lock paperwork that blocks engineering iteration.
