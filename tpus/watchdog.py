"""One durable in-flight request per campaign. Never enumerate project-wide nodes."""
from __future__ import annotations

import fcntl
import json
import math
from pathlib import Path
import signal
import subprocess
import tarfile
import tempfile
import time
import uuid

from . import tpu_campaign as api, worker
from .tpu_campaign import TPUSafetyError

QUEUE = "queued-resources"
NODE = "tpu-vm"
CLEANUP_RESERVE = 120
UNBILLED_QUEUE_STATES = {"CREATING", "WAITING_FOR_RESOURCES", "ACCEPTED"}
UNALLOCATED_TERMINAL_STATES = {"SUSPENDED", "EXPIRED", "FAILED"}
MAX_QUEUE_WAIT_SECONDS = 300


def describe(run, kind):
    key = run["qr_id" if kind == QUEUE else "vm_name"]
    result = api.run_cmd(["gcloud", "compute", "tpus", kind, "describe", key,
                          "--project=" + run["project"], "--zone=" + run["zone"],
                          "--format=json"], timeout=60, check=False)
    if result.returncode:
        if "NOT_FOUND:" in result.stderr and key in result.stderr:
            return None
        raise RuntimeError(f"Cannot confirm {kind} {key}: {result.stderr[-500:]}")
    obj = json.loads(result.stdout)
    if obj.get("name", "").split("/")[-1] != key:
        raise TPUSafetyError(f"Unexpected {kind} identity")
    if kind == QUEUE and isinstance(obj.get("state"), dict):
        failed_data = obj["state"].get("failedData")
        if failed_data:
            run["failed_reason"] = json.dumps(failed_data)[-500:]
    state = obj["state"]["state"] if kind == QUEUE else obj["state"]
    if not isinstance(state, str) or not state:
        raise TPUSafetyError(f"Invalid {kind} state")
    return state


def current_state(run):
    if run["qr_id"]:
        queue = describe(run, QUEUE)
        if queue is None:
            return describe(run, NODE) or "UNCONFIRMED"
        if queue != "ACTIVE":
            return queue
    return describe(run, NODE) or "UNCONFIRMED"


def cleanup(run):
    """Delete the queue first. A forced queue deletion can also remove its node."""
    kwargs = dict(project=run["project"], zone=run["zone"])
    for kind, key, delete in ((QUEUE, run["qr_id"], api.build_tpu_queued_delete_argv),
                              (NODE, run["vm_name"], api.build_tpu_delete_argv)):
        if not key:
            continue
        # Also request deletion when describe failed. Only target our recorded ID.
        result = api.run_cmd(delete(key, **kwargs), timeout=180, check=False)
        if result.returncode and "NOT_FOUND:" not in result.stderr:
            raise TPUSafetyError(f"Cleanup failed for {key}: {result.stderr[-500:]}")
        if describe(run, kind) is not None:
            raise TPUSafetyError(f"Cleanup not confirmed for {key}, retaining open ledger entry")


def account(ledger, run, now):
    # Queue wait (WAITING_FOR_RESOURCES) has zero allocated VM and $0.00 GCP charge;
    # billing accrues conservatively once provisioning/node allocation begins (or on direct unqueued create / API uncertainty).
    b_start = run.get("billable_started_at")
    if b_start is None:
        run["queued_seconds"] = max(0., now - run["started_at"])
        return
    elapsed = max(run.get("reserved_seconds", 0.), now - b_start)
    delta = elapsed - run.get("reserved_seconds", 0.)
    run["reserved_seconds"] = elapsed
    ledger["accrued_seconds"] += delta
    ledger["accrued_usd"] += delta * run["hourly_rate_usd"] / 3600


def submit(run, uri, phases, run_id):
    queued = bool(run["qr_id"])
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "startup.sh"
        path.write_text(worker.render(uri, run["vm_name"], phases, run["chips"], run_id,
                                      run["deadline"]))
        opts = dict(project=run["project"], zone=run["zone"],
                    accelerator_type=run["accelerator_type"], startup_script=path)
        argv = (api.build_tpu_queued_create_argv(run["qr_id"], run["vm_name"], **opts)
                if queued else api.build_tpu_create_argv(run["vm_name"], **opts))
        return api.run_cmd(argv, timeout=90, check=False)


def preflight(uri, phases):
    with tempfile.TemporaryDirectory() as td:
        code = Path(td) / "tpus_code.tar.gz"
        api.run_cmd(["gcloud", "storage", "cp", uri + "/inputs/tpus_code.tar.gz", str(code)], timeout=60)
        with tarfile.open(code, "r:gz") as bundle:
            for module in ("trainer", "worker", "model", "data", "checkpoint"):
                name = f"tpus/{module}.py"
                if name not in bundle.getnames() or bundle.extractfile(name).read() != (api.ROOT / name).read_bytes():
                    raise TPUSafetyError(f"Stale TPU bundle, restage {name} before allocating")
    for name in (*worker.ARCHIVES[:2], "base_model/model.safetensors", "base_model/config.json",
                 *(p["data"] + "/manifest.json" for p in phases)):
        size = api.run_cmd(["gcloud", "storage", "objects", "describe",
                            f"{uri}/inputs/{name}", "--format=value(size)"], timeout=30)
        if int(size.stdout.strip()) <= 0:
            raise TPUSafetyError(f"Missing or empty input {name}")


def attempt_status(base, run):
    uri = f"{base}/attempts/{run['vm_name']}/status.json"
    raw = worker.storage("cat", uri, optional=True, timeout=60)
    if raw is None:
        return {}
    status = json.loads(raw)
    if status.get("vm_name") != run["vm_name"]:
        raise TPUSafetyError("Status belongs to a different worker")
    return status


def monitor(ledger, path, run, base, interval, *, resumed_open=False):
    outcome = "ERROR"
    errors = 0
    if not run.get("qr_id"):
        run.setdefault("billable_started_at", run["started_at"])
    try:
        while True:
            now = time.time()
            account(ledger, run, now)
            api.save_ledger(path, ledger)
            remaining = min(run["deadline"] - now, (ledger["hard_cap_usd"] -
                            ledger["accrued_usd"]) * 3600 / run["hourly_rate_usd"] - CLEANUP_RESERVE)
            if remaining <= 0:
                raise TPUSafetyError("TPU spending limit reached, cleanup required")
            try:
                state = current_state(run)
                if state != "UNCONFIRMED":
                    run.pop("unconfirmed_since", None)
                if state not in (UNBILLED_QUEUE_STATES | UNALLOCATED_TERMINAL_STATES | {"UNCONFIRMED"}):
                    run.setdefault("billable_started_at", run["started_at"] if resumed_open else now)
                    account(ledger, run, now)
                    api.save_ledger(path, ledger)
                    remaining = min(run["deadline"] - now, (ledger["hard_cap_usd"] -
                                    ledger["accrued_usd"]) * 3600 / run["hourly_rate_usd"] - CLEANUP_RESERVE)
                    if remaining <= 0:
                        raise TPUSafetyError("TPU spending limit reached, cleanup required")
                if run.get("last_state") != state:
                    msg = dict(attempt=run["vm_name"], zone=run["zone"],
                               state=state, reserved_usd=ledger["accrued_usd"])
                    if run.get("failed_reason"):
                        msg["failed_reason"] = run["failed_reason"]
                    print(json.dumps(msg), flush=True)
                run["last_state"] = state
                if state in {"FAILED", "SUSPENDED", "EXPIRED", "TERMINATED",
                             "PREEMPTED", "STOPPED", "UNHEALTHY"}:
                    outcome = "RETRY"
                    break
                if state == "UNCONFIRMED" and run.get("billable_started_at") is None:
                    since = run.setdefault("unconfirmed_since", now)
                    if now - since >= 45:
                        outcome = "RETRY"
                        break
                if state in UNBILLED_QUEUE_STATES and now - run["started_at"] > MAX_QUEUE_WAIT_SECONDS:
                    outcome = "RETRY"
                    break
                if state == "READY":
                    run.setdefault("ready_at", now)
                    status = attempt_status(base, run)
                    value = status.get("vm_state")
                    if value == "COMPLETED":
                        outcome = "COMPLETED"
                        break
                    if value == "PREEMPTED":
                        outcome = "RETRY"
                        break
                    if value in {"FAILED", "FAILED_OR_PREEMPTED"}:
                        raise TPUSafetyError(f"Worker failed, inspect {base}/attempts/{run['vm_name']}/startup.log")
                    last = status.get("updated_at", run["ready_at"])
                    if now - last > 900:
                        raise TPUSafetyError("Worker telemetry stalled")
                elif now - run["started_at"] > 1200:
                    raise TPUSafetyError(f"Unresolved resource state {state}")
                errors = 0
            except (subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError) as exc:
                if isinstance(exc, TPUSafetyError):
                    raise
                # On API uncertainty before node confirmation, latch billing conservatively.
                if run.get("billable_started_at") is None and run.get("last_state") not in UNBILLED_QUEUE_STATES:
                    run["billable_started_at"] = now
                run["last_error"] = str(exc)[-500:]
                errors += 1
                max_err = 24 if run.get("last_state") == "READY" else 4
                if errors >= max_err:
                    raise TPUSafetyError("Repeated API or telemetry errors") from exc
            time.sleep(max(0., min(interval, remaining - (time.time() - now))))
    finally:
        run["outcome"] = outcome
        api.save_ledger(path, ledger)
        try:
            cleanup(run)
            run["closed"] = True
        finally:
            run["ended_at"] = time.time()
            account(ledger, run, run["ended_at"])
            api.save_ledger(path, ledger)
    return outcome


def _watch(args, project, uri, path, candidates, phases, download):
    cap = args.hard_cap_usd
    if not math.isfinite(cap) or cap <= 0 or args.interval <= 0:
        raise TPUSafetyError("Invalid budget or interval")
    ledger = (json.loads(path.read_text()) if path.exists()
              else api.new_ledger(candidates[0][0], cap, uri))
    if ledger.get("campaign_gcs") != uri or ledger.get("project", project) != project:
        raise TPUSafetyError("Campaign or project mismatch")
    if ledger.get("phases", phases) != phases:
        raise TPUSafetyError("Campaign configuration changed")
    ledger.update(project=project, phases=phases, hard_cap_usd=cap)
    run_id = ledger.setdefault("run_id", uuid.uuid4().hex)
    base = f"{uri}/runs/{run_id}"
    pending = [r for r in ledger["runs"] if not r["closed"]]
    if len(pending) > 1:
        raise TPUSafetyError("Multiple unresolved requests, refusing automatic launch")
    if pending:
        run = pending[0]
        if run.get("project") != project or run.get("run_id") != run_id:
            raise TPUSafetyError("Unverified legacy request ownership")
        if "outcome" in run:
            cleanup(run)
            account(ledger, run, time.time())
            run["closed"] = True
            api.save_ledger(path, ledger)
            if run["outcome"] == "ERROR":
                raise TPUSafetyError("Previous cleanup confirmed. Review failed worker before retry")
        else:
            monitor(ledger, path, run, base, args.interval, resumed_open=True)
    if ledger["runs"] and ledger["runs"][-1].get("outcome") == "COMPLETED":
        ledger["completed"] = True
    if not ledger["completed"]:
        api.remaining_budget_seconds(ledger)
        preflight(uri, phases)
        options = [(accel, zone, True) for accel, zones in candidates for zone in zones]
        # Try other zones first after a recorded preemption, including on restart.
        cooling = {r["zone"] for r in ledger["runs"] if r.get("outcome") == "RETRY"
                   and time.time() - r.get("ended_at", 0.) < 1200}
        options.sort(key=lambda item: item[1] in cooling)
        while options:
            accel, zone, queued = options.pop(0)
            spec = api.TPU_SPOT_SPECS[accel]
            rate = spec["spot_usd_hr"]
            if any(int(p["flags"][p["flags"].index("--accum")+1]) % spec["chips"] for p in phases):
                raise TPUSafetyError("Accumulation must be divisible by chip count")
            seconds = (cap - ledger["accrued_usd"]) * 3600 / rate - CLEANUP_RESERVE
            if seconds <= args.interval:
                continue
            tag = uuid.uuid4().hex
            now = time.time()
            run = dict(run_id=run_id, project=project, zone=zone, vm_name="ganesh-tpu-" + tag,
                       qr_id="qr-" + tag if queued else None, chips=spec["chips"],
                       accelerator_type=accel, started_at=now, deadline=now + seconds,
                       hourly_rate_usd=rate, closed=False)
            ledger.update(accelerator_type=accel, chips=spec["chips"], hourly_rate_usd=rate)
            ledger["runs"].append(run)
            api.save_ledger(path, ledger)
            try:
                result = submit(run, uri, phases, run_id)
            except BaseException:
                # A timed-out submission can still be accepted. Retain ownership on uncertainty.
                run["outcome"] = "ERROR"
                api.save_ledger(path, ledger)
                cleanup(run)
                run["closed"] = True
                account(ledger, run, time.time())
                api.save_ledger(path, ledger)
                raise
            if result.returncode:
                error = result.stderr or result.stdout
                if "ALREADY_EXISTS" in error:
                    run.update(closed=True, error="Resource ID collision")
                    api.save_ledger(path, ledger)
                    raise TPUSafetyError("ID collision, refusing cleanup of an existing resource")
                run["error"] = error[-500:]
                unsupported = queued and "Queueing is not supported" in error
                rejected = unsupported or any(msg in error.lower() for msg in
                    ("quota limit", "insufficient capacity", "no more capacity", "does not have permission to submit requests"))
                if not rejected:
                    run["outcome"] = "ERROR"
                    api.save_ledger(path, ledger)
                    cleanup(run)
                    account(ledger, run, time.time())
                run["closed"] = True
                api.save_ledger(path, ledger)
                if not rejected:
                    raise TPUSafetyError(error[-500:])
                if unsupported:
                    options.insert(0, (accel, zone, False))
                if "quota limit" in error.lower():
                    options = [o for o in options if o[1] != zone or o[0].split("-")[0] != accel.split("-")[0]]
                continue
            if monitor(ledger, path, run, base, args.interval) == "COMPLETED":
                ledger["completed"] = True
                break
            options.sort(key=lambda item: item[1] == zone)
        if not ledger["completed"]:
            raise TPUSafetyError("No eligible TPU capacity within the remaining budget")
    api.save_ledger(path, ledger)
    if download and not ledger.get("downloaded"):
        slot = f"{base}/finished/{phases[-1]['name']}"
        record = json.loads(worker.storage("cat", slot + "/latest.json"))
        if not record["prefix"].startswith(slot + "/"):
            raise TPUSafetyError("Model outside this campaign")
        api.download_bf16_ipv4(record["prefix"], download, record["hashes"])
        ledger["downloaded"] = str(download)
        api.save_ledger(path, ledger)
    return 0


def watch(args, project, uri, path, candidates, phases, download):
    api.require_paid_approval(args)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def terminate(*_):
            raise KeyboardInterrupt("Stopping TPU controller")

        previous = signal.signal(signal.SIGTERM, terminate)
        try:
            return _watch(args, project, uri, path, candidates, phases, download)
        finally:
            signal.signal(signal.SIGTERM, previous)
