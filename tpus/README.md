# ganesh-base TPU execution

The trainer supports continual pretraining and packed SFT on one host. The
generic and competitive STEM launchers share [watchdog.py](watchdog.py) and
[worker.py](worker.py). Nothing below launches a VM or runs an optimizer update.

## Local verification on macOS

Use the repository Python 3.12 environment and the local JAX dependencies.
If needed, install them with `uv pip install --target tpus/.venv/lib -r tpus/requirements.txt`.

```sh
export PYTHONPATH="tpus/.venv/lib:."
export JAX_PLATFORMS=cpu
JAX_NUM_CPU_DEVICES=1 .venv/bin/python -m unittest -v tpus.test_tpus tpus.test_watchdog
JAX_NUM_CPU_DEVICES=4 .venv/bin/python -m unittest -v tpus.test_tpus tpus.test_watchdog
.venv/bin/python -m tpus.tpu_campaign watchdog --dry-run
.venv/bin/python -m tpus.launch_comp_stem_tpu watchdog --dry-run
.venv/bin/python -m tpus.launch_comp_stem_tpu watchdog --smoke-test --dry-run
```

The tests use synthetic statistics for token-weighted reduction. They export
both the full 24-layer TPU training step (`make_step`) and multi-chip `shard_map`
validation step (`make_eval_step`) offline, including the 32 × 2 × 4096 campaign
input shape. Export does not validate TPU compilation, HBM fit or training speed.
The trainer defaults to preflight. The CLI requires an explicit `--train`
and output path for updates. It checks the backend and chip count.

## Runtime and data

- The single-device path uses JIT. Multiple devices use JAX shard_map, with
  replicated parameters and optimizer state. The global accumulation dimension
  is split across chips. Loss, valid target counts and gradients are summed
  across devices before normalization and clipping. Accumulation must be
  divisible by chip count. Keep the global batch unchanged on resume.
- Causal Splash Attention uses dynamic segment IDs, BOS position resets
  and masked labels. Pretraining forbids window reuse within a run. SFT
  supports explicitly enabled epochs. Pack SFT with `tpus.pack_sft`.
- Both launchers use offline inputs under the campaign's `inputs/` prefix.
  They require `cpython-3.12-linux.tar.gz` and `tpus_site_py312.tar.gz` with
  `python/bin/python3` and `site/` respectively, plus `tpus_code.tar.gz`,
  `base_model/{config.json,model.safetensors}` and dataset manifests and shards.
  Generic campaigns use `shards/`. Competitive STEM uses `pretrain/` and `sft/`.
  The two runtime archives must already be staged. The generic launcher no
  longer installs dependencies over the public internet on an internal VM.
- The STEM staging command compares GCS MD5 values, including equal-size files.
  The watchdog checks the staged Python sources against this checkout and
  checks required object sizes before allocation. Restage changed code before
  a future approved launch. The worker validates shard digests against the
  local manifests when present. Keep inputs immutable during a campaign.

## Ownership, budget and recovery

- Live staging and watchdog commands require explicit paid approval. Plan
  and dry-run paths are local. Keep one controller and one durable ledger per
  campaign. The lock is local to the ledger filesystem. It cannot coordinate
  independent controllers using different ledger copies.
- Each request is recorded before submission. The controller describes only
  recorded IDs in their project and zone. It tracks provisioning until the
  node is ready. An unknown API result never authorizes another request.
  Cleanup must be confirmed before replacing an attempt. If cleanup fails,
  the open entry is retried first on restart. Legacy open entries without
  ownership metadata require manual reconciliation.
- The budget reserves wall time at the configured per-attempt rate once VM
  provisioning or node allocation begins (unallocated `WAITING_FOR_RESOURCES`
  queue wait accrues `$0.00`), with 120 seconds set aside for shutdown.
  Historical ledger entries are preserved. These figures are estimates.
  Actual billing depends on provider rates and resource lifetime. Keep the
  controller running. A worker deadline can stop its child but cannot delete
  a VM if the controller is offline. An API outage may delay deletion.
- Under `runs/<run_id>/attempts/<vm_name>/`, inspect `startup.log` and
  `status.json` for bootstrap, device discovery, compilation, synchronized
  step timing, failure and completion. A single supervisor writes terminal
  status. Its child inherits stdout and stderr. A hard eviction may still
  prevent the final log upload.
- Intermediate FP32 snapshots and optimizer state are uploaded synchronously
  to distinct paths under `runs/<run_id>/snapshots/<phase>/`. The worker
  publishes `latest.json` last. Resume checks SHA-256, configuration, optimizer
  counters and shard identity. Incomplete uploads are ignored. Previous
  generations remain in storage for rollback and need a retention policy.
  Completed phase models use `finished/<phase>/`. The intermediate model is
  FP32 and the final export is BF16. A restart with the same ledger skips
  committed stages. Existing local download directories are never overwritten.
- The new namespace intentionally ignores legacy mutable snapshot slots. A
  historical snapshot must be independently checked before migration.
