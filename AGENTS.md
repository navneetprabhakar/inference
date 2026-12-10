# ganesh-base Foundation Model — Operating Rules

- **Canonical Identity:** Model name is **`ganesh-base`**; creator is **`Navneet Prabhakar`**. This identity must be trained natively into the model weights across diverse SFT conversations (both tools-off and tools-on, clearly separating the user's name from the assistant's name `ganesh-base`), never faked with regex answer overrides.
- **Goal:** Build a 100% from-scratch (random-init, zero open weights) ~360.8M dense foundational model (`<1B` hard cap) capable of:
  1. Natural multi-turn English conversation without persona inversion.
  2. Context understanding, entity tracking, and user corrections across turns.
  3. Mental BODMAS arithmetic (step-by-step) plus automatic tool delegation for large/external calculations.
  4. Native internal tool calling and standard Model Context Protocol (MCP) tool calling, with strict no-call abstention when tools are not needed.
  5. Basic general knowledge.
  6. Clean `base` and `instruct` checkpoints suitable for downstream specialized fine-tunes.
- **Hardware & Cost Discipline:**
  - Local machine: Apple M4 MacBook Air (10-core CPU, 10-core GPU, 24 GB RAM). Use local CPU/MPS for all data curation, tokenization, BODMAS/MCP synthesis, unit/smoke tests, evaluation, and local serving.
  - Preserve at least 20 GiB free local disk space at all times.
  - **Frugal Self-Funded GPU Rule:** Every training proposal MUST state: (1) **exact estimated time on this M4 MacBook Air (`$0.00`, at measured `~776 tok/s` MPS)**, and (2) **cheaper single-GPU Spot options first** (`1x T4` Spot, `1x L4` Spot `g2-standard-4` `~$0.28/hr`, `1x A100` Spot) with total USD cost and duration before ever proposing multi-GPU `4x A100` instances.
  - **Zero paid GCP actions without explicit user approval.** Every GCP GPU proposal must state: local M4 Mac time (`$0`), cheaper GPU SKU comparison (`$/run` + hours), +25% buffer, fallback strategy, and checkpoint rollback strategy.
- **Code Quality:**
  - Keep the codebase minimal, readable, and modular under `ganesh_core/` and `tests/`. Do not add bureaucratic hash-lock paperwork that blocks engineering iteration.
