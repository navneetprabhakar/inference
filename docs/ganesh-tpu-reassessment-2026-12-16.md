# TPU campaign reassessment · 16 December 2026

**Keep automatic retries disabled.** The competitive STEM campaign hit several independent infrastructure failures. Its watchdog also lost an allocated worker. Nothing in the available records establishes a model-level failure or a sustained TPU training rate.

## Reconstructed timeline

Evidence comes from read-only Cloud Audit Logs and TPU runtime monitor entries from 15 December 21:45 to 16 December 00:20 UTC, the local gcloud records and the [campaign ledger](../runs/tpu_comp_stem_ledger.json). The table uses 16 December IST. Times denote provider events, not optimizer steps.

| VM suffix | Accelerator | What the records establish |
|---|---|---|
| c00aec | v6e-1 | Create completed 03:23:32. Terminated 03:28:00. Repeated PREEMPTED observations until deletion was requested at 03:48. |
| 33e78e | v6e-1 | Create completed 03:55:20. Update at 04:02. Delete requested 04:09:14. No confirmed Spot termination in that interval. |
| 672247 | v6e-1 | Create completed 04:18:08. Terminated 04:19:17. PREEMPTED confirmed. |
| 8e55d5 | v6e-1 | Creation failed at 04:32:52 with no capacity in europe-west4-a. |
| cb1668 | v6e-1 | Create completed 04:41:30. Delete requested 04:50:02. Available host memory fell to 33.7 GiB before recovering. This cannot establish accelerator OOM or successful compilation. |
| f4f040 | v5litepod-4 | Queue creation completed 05:23:10. Cloud runtime monitor recorded 26 worker samples from 05:29:21 to 05:42:41. Queue deletion completed 05:43:20. Ledger records zero READY seconds and marks the run closed. |

Additional provider errors included zero v6e Spot quota in us-east5-c, insufficient capacity, and unsupported v5litepod-4 queueing in asia-northeast1-b. Repeated error entries may represent retries of one request. The later deletion errors for missing resources do not establish why provisioning failed.

**Cost implication.** The ledger cannot substantiate $0.8874 as actual spend or prove that a hard cap was enforced. Worker existence alone does not establish exact billable time. Reconcile against billing separately.

## Reproduced controller defects

Both reproductions used an isolated temporary ledger, mocked commands and mocked sleeps. No live create or delete was attempted.

1. Returning PROVISIONING on queue lookup followed by an empty node listing caused a second create request. The [watchdog](../tpus/launch_comp_stem_tpu.py#L400) treats CREATING or PROVISIONING as provisioned, then [closes the run](../tpus/launch_comp_stem_tpu.py#L493) when the node is missing. API failure can also look like an empty list. [Google's queue lifecycle](https://docs.cloud.google.com/tpu/docs/queued-resources) distinguishes pending allocation from ACTIVE. Follow the queue ID until terminal or ACTIVE, then wait for the owned node. Persist ownership before submission. Reconcile both resources on restart. Treat API errors as unknown.
2. Returning an unrelated PREEMPTED node caused the [cleanup loop](../tpus/launch_comp_stem_tpu.py#L425) to issue a mock delete for it. Completion and budget cleanup also iterate over the project-wide list. Scope every action to an exact project, zone and campaign-owned ID. Require confirmed cleanup before retrying.

## Other failure modes found by inspection

- The [startup handler](../tpus/launch_comp_stem_tpu.py#L104) sends PREEMPTED_FLUSHED then exits through an EXIT trap that sends FAILED_OR_PREEMPTED. Stop the background uploader first and publish one final status per attempt. The current campaign-wide startup log and status keys allow later workers to overwrite earlier evidence.
- [Snapshot publication](../tpus/launch_comp_stem_tpu.py#L76) overwrites multiple files in place and suppresses copy failures. Interrupted transfers can mix steps. Upload to a new step path and publish a completion pointer only after every file is durable. Each full FP32 snapshot with Adam moments is about 4.33 GB. Even an uninterrupted 30-second transfer needs about 144 MB/s before local serialization. Recover from a previously published snapshot.
- [Staging](../tpus/launch_comp_stem_tpu.py#L265) expects two externally staged runtime archives and skips equal-size data objects. Verify archive presence and dataset identity before allocation.
- The modified trainer uses scanned layers and a fused backward kernel. The CPU interpreter uses different block settings. The [multi-chip test](../tpus/test_tpus.py#L254) on a single CPU only checks that the wrapper is callable. Neither that test nor loss parity establishes hardware throughput.

## Local checks and remaining uncertainty

- Generated two-stage Bash script passed syntax validation. At batch 2 and accumulation 32, the pretraining plan needs 169,920 of 169,933 windows and SFT needs 41,408 of 41,461. Both read-only preflights passed. The existing base was used for SFT layout validation only.
- The full 24-layer single-chip step exported offline for TPU at the modified batch shape. Four-device abstract tracing passed. A separate export experiment wrapping pmap in jit hit JAX's four-replica serialization limitation. The live trainer calls pmap directly, so this does not establish the cause of any cloud failure.
- The retrieved worker logs contained host memory and OS audit events. I did not retrieve the separate GCS startup log. No conclusion about the first successful optimizer step, accelerator memory, compilation duration or sustained throughput is justified. Preserve attempt-specific startup stderr, package versions, device discovery, compilation start/end and first synchronized step before comparing TPU economics.

No training, resource changes or edits to the launcher or trainer were made during this reassessment.
