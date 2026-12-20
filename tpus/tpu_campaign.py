"""Single-host TPU Spot campaign planner and watchdog. Live operations require approval."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.parse
from . import worker

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROJECT = os.environ.get("GANESH_GCP_PROJECT", "executespecv1")
DEFAULT_BUCKET = os.environ.get("GANESH_GCP_BUCKET", "gs://forge-ownbase-a100-20261110")
DEFAULT_SERVICE_ACCOUNT = os.environ.get("GANESH_GCP_SA", "forge-ownbase-bench@executespecv1.iam.gserviceaccount.com")

# Spot USD/hour rates (buffered conservative Spot ceilings for ledger enforcement)
TPU_SPOT_SPECS: dict[str, dict] = {
    "v5litepod-1": {"chips": 1, "spot_usd_hr": 0.48, "runtime_version": "v2-alpha-tpuv5-lite"},
    "v5litepod-4": {"chips": 4, "spot_usd_hr": 1.92, "runtime_version": "v2-alpha-tpuv5-lite"},
    "v5litepod-8": {"chips": 8, "spot_usd_hr": 3.84, "runtime_version": "v2-alpha-tpuv5-lite"},
    "v6e-1": {"chips": 1, "spot_usd_hr": 1.08, "runtime_version": "v2-alpha-tpuv6e"},
    "v6e-4": {"chips": 4, "spot_usd_hr": 4.32, "runtime_version": "v2-alpha-tpuv6e"},
    "v6e-8": {"chips": 8, "spot_usd_hr": 8.64, "runtime_version": "v2-alpha-tpuv6e"},
    "v4-8": {"chips": 4, "spot_usd_hr": 3.86, "runtime_version": "tpu-ubuntu2204-base"},
}

DEFAULT_TPU_ZONES: dict[str, tuple[str, ...]] = {
    "v5litepod": ("us-west1-c", "us-west4-a", "us-central1-a", "us-east1-c"),
    "v6e": ("us-east5-b", "us-central1-b", "us-east1-d", "europe-west4-a"),
    "v4": ("us-central2-b",),
}


class TPUSafetyError(RuntimeError):
    """Raised when a cost, disk, or cloud safety invariant would be violated."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def resolve_zones(accelerator_type: str, explicit_zones: str | None = None) -> list[str]:
    if explicit_zones:
        return [z.strip() for z in explicit_zones.split(",") if z.strip()]
    prefix = accelerator_type.split("-")[0]
    return list(DEFAULT_TPU_ZONES.get(prefix, ("us-central1-a",)))


def new_ledger(accelerator_type: str, hard_cap_usd: float, campaign_gcs: str) -> dict:
    spec = TPU_SPOT_SPECS[accelerator_type]
    return {
        "created_at": utc_now(),
        "accelerator_type": accelerator_type,
        "chips": spec["chips"],
        "hourly_rate_usd": spec["spot_usd_hr"],
        "hard_cap_usd": round(hard_cap_usd, 4),
        "campaign_gcs": campaign_gcs,
        "accrued_seconds": 0.0,
        "accrued_usd": 0.0,
        "completed": False,
        "runs": [],
    }


def load_or_init_ledger(path: Path, accelerator_type: str, hard_cap_usd: float, campaign_gcs: str) -> dict:
    if not path.is_file():
        return new_ledger(accelerator_type, hard_cap_usd, campaign_gcs)
    ledger = json.loads(path.read_text(encoding="utf-8"))
    if ledger.get("campaign_gcs") != campaign_gcs:
        raise TPUSafetyError("Campaign ledger path mismatch")
    if ledger.get("accelerator_type") != accelerator_type:
        raise TPUSafetyError(f"Ledger accelerator {ledger.get('accelerator_type')} != {accelerator_type}")
    return ledger


def save_ledger(path: Path, ledger: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def remaining_budget_seconds(ledger: dict) -> int:
    rem_usd = float(ledger["hard_cap_usd"]) - float(ledger["accrued_usd"])
    if rem_usd <= 0.02:
        raise TPUSafetyError(
            f"TPU USD hard cap exhausted: accrued ${ledger['accrued_usd']:.4f} / ${ledger['hard_cap_usd']:.2f}"
        )
    return int(rem_usd * 3600 / float(ledger["hourly_rate_usd"]))


def resolve_service_account(project: str, service_account: str | None = None) -> str | None:
    explicit = service_account or os.environ.get("GANESH_GCP_SA")
    if explicit:
        return explicit
    if project == "executespecv1":
        return DEFAULT_SERVICE_ACCOUNT
    return None


def build_tpu_create_argv(
    vm_name: str,
    *,
    project: str,
    zone: str,
    accelerator_type: str,
    startup_script: Path,
    service_account: str | None = None,
) -> list[str]:
    spec = TPU_SPOT_SPECS[accelerator_type]
    sa = resolve_service_account(project, service_account)
    argv = [
        "gcloud",
        "compute",
        "tpus",
        "tpu-vm",
        "create",
        vm_name,
        f"--project={project}",
        f"--zone={zone}",
        f"--accelerator-type={accelerator_type}",
        f"--version={spec['runtime_version']}",
        "--async",
        "--spot",
        "--internal-ips",
        "--scopes=https://www.googleapis.com/auth/cloud-platform",
        f"--metadata-from-file=startup-script={startup_script}",
    ]
    if sa:
        argv.insert(-2, f"--service-account={sa}")
    return argv


def build_tpu_queued_create_argv(
    qr_id: str,
    vm_name: str,
    *,
    project: str,
    zone: str,
    accelerator_type: str,
    startup_script: Path,
    valid_until: str = "180s",
    service_account: str | None = None,
) -> list[str]:
    spec = TPU_SPOT_SPECS[accelerator_type]
    sa = resolve_service_account(project, service_account)
    argv = [
        "gcloud",
        "compute",
        "tpus",
        "queued-resources",
        "create",
        qr_id,
        f"--node-id={vm_name}",
        f"--project={project}",
        f"--zone={zone}",
        f"--accelerator-type={accelerator_type}",
        f"--runtime-version={spec['runtime_version']}",
        "--spot",
        "--internal-ips",
        "--scopes=https://www.googleapis.com/auth/cloud-platform",
        f"--valid-until-duration={valid_until}",
        f"--metadata-from-file=startup-script={startup_script}",
    ]
    if sa:
        argv.insert(-3, f"--service-account={sa}")
    return argv


def build_tpu_queued_delete_argv(qr_id: str, *, project: str, zone: str) -> list[str]:
    return [
        "gcloud",
        "compute",
        "tpus",
        "queued-resources",
        "delete",
        qr_id,
        f"--project={project}",
        f"--zone={zone}",
        "--force",
        "--quiet",
    ]


def build_tpu_delete_argv(vm_name: str, *, project: str, zone: str) -> list[str]:
    return [
        "gcloud",
        "compute",
        "tpus",
        "tpu-vm",
        "delete",
        vm_name,
        f"--project={project}",
        f"--zone={zone}",
        "--quiet",
    ]


def phase_spec(mode, schedule, steps, seq_len, batch_size, accum, lr, save_every, eval_every,
               allow_sft_epochs=False, data="shards", weight_decay=0.1, *,
               phase_name=None, train_only_layers=None, warmup=None, decay=None, window_offset=0,
               init_from_phase=None, export_bf16=False):
    if min(steps, seq_len, batch_size, accum, save_every, eval_every) < 1 or not 0 < lr < 1 or not 0 <= weight_decay <= 1:
        raise TPUSafetyError("Invalid training configuration")
    if seq_len % 128 or seq_len > 4096 or (allow_sft_epochs and mode != "sft") or window_offset < 0 or (window_offset and mode != "pretrain"):
        raise TPUSafetyError("Invalid sequence length or replay settings")
    flags = ["--mode", mode, "--schedule", schedule, "--steps", steps, "--seq-len", seq_len,
             "--batch-size", batch_size, "--accum", accum, "--lr", lr,
             "--save-every", save_every, "--eval-every", eval_every]
    if warmup is not None:
        flags.extend(["--warmup", warmup])
    if decay is not None:
        flags.extend(["--decay", decay])
    if window_offset:
        flags.extend(["--window-offset", window_offset])
    if weight_decay != 0.1:
        flags.extend(["--weight-decay", weight_decay])
    if allow_sft_epochs:
        flags.append("--allow-sft-epochs")
    if train_only_layers:
        flags.extend(["--train-only-layers", train_only_layers])
    spec = dict(name=(phase_name or mode), data=data, flags=list(map(str, flags)))
    if init_from_phase:
        spec["init_from_phase"] = str(init_from_phase)
    if export_bf16:
        spec["export_bf16"] = True
    return spec


def render_vm_startup_script(*, campaign_gcs, chips, vm_name="preview", run_id="preview",
                             deadline=0, **settings):
    return worker.render(campaign_gcs, vm_name, [phase_spec(**settings)], chips, run_id, deadline)


def run_cmd(argv: list[str], *, timeout: int = 300, check: bool = True) -> subprocess.CompletedProcess:
    res = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if check and res.returncode != 0:
        raise TPUSafetyError(f"Command failed ({' '.join(argv[:5])}): {res.stderr or res.stdout}")
    return res


def require_paid_approval(args) -> None:
    if not getattr(args, "approve_paid_gcp", False):
        raise TPUSafetyError("Refusing live GCP TPU operation without explicit --approve-paid-gcp")


def package_tpus_code(dest_tar: Path) -> str:
    with tarfile.open(dest_tar, "w:gz") as tf:
        for f in sorted((ROOT / "tpus").glob("*.py")):
            tf.add(f, arcname=f"tpus/{f.name}")
        tf.add(ROOT / "tpus/requirements.txt", arcname="tpus/requirements.txt")
    return sha256_file(dest_tar)


def download_bf16_ipv4(campaign_gcs: str, target_dir: Path, hashes: dict) -> Path:
    if shutil.disk_usage(ROOT).free < (22 << 30):
        raise TPUSafetyError("Local free disk < 22 GiB floor")
    tok = run_cmd(["gcloud", "auth", "print-access-token"], timeout=30).stdout.strip()
    without_scheme = campaign_gcs.replace("gs://", "").strip("/")
    bucket, prefix = without_scheme.split("/", 1)
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".tpu-dl-", dir=target_dir.parent))
    try:
        for fname in ("config.json", "metadata.json", "model.safetensors"):
            obj = urllib.parse.quote(f"{prefix}/{fname}", safe="")
            url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{obj}?alt=media"
            run_cmd(["curl", "-4", "--http1.1", "-sS", "--fail", "-H", f"Authorization: Bearer {tok}", "-o", str(tmp / fname), url], timeout=1800)
            if sha256_file(tmp / fname) != hashes[fname]:
                raise TPUSafetyError("Downloaded model checksum mismatch")
        if target_dir.exists():
            raise FileExistsError(target_dir)
        tmp.rename(target_dir)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)
    return target_dir


def cmd_plan(args) -> int:
    spec = TPU_SPOT_SPECS[args.accelerator_type]
    campaign_gcs = f"{args.bucket.rstrip('/')}/{args.campaign_name}"
    ledger = load_or_init_ledger(args.ledger, args.accelerator_type, args.hard_cap_usd, campaign_gcs)
    rem_sec = remaining_budget_seconds(ledger)
    zones = resolve_zones(args.accelerator_type, args.zones)
    script_preview = render_vm_startup_script(
        campaign_gcs=campaign_gcs,
        mode=args.mode,
        schedule=args.schedule,
        chips=spec["chips"],
        steps=args.steps,
        seq_len=args.seq_len,
        batch_size=args.batch_size,
        accum=args.accum,
        lr=args.lr,
        weight_decay=args.weight_decay,
        save_every=args.save_every,
        eval_every=args.eval_every,
        allow_sft_epochs=args.allow_sft_epochs,
    )
    print(
        json.dumps(
            {
                "dry_run": True,
                "accelerator_type": args.accelerator_type,
                "chips": spec["chips"],
                "spot_usd_per_hour": spec["spot_usd_hr"],
                "hard_cap_usd": ledger["hard_cap_usd"],
                "accrued_usd": ledger["accrued_usd"],
                "remaining_budget_hours": round(rem_sec / 3600.0, 2),
                "zones": zones,
                "mode": args.mode,
                "schedule": args.schedule,
                "steps": args.steps,
                "tokens_per_step": args.batch_size * args.accum * args.seq_len,
                "total_input_positions": args.steps * args.batch_size * args.accum * args.seq_len,
                "startup_script_lines": len(script_preview.splitlines()),
            },
            indent=2,
        ),
        flush=True,
    )
    return 0


def cmd_watchdog(args) -> int:
    if args.dry_run:
        return cmd_plan(args)
    require_paid_approval(args)
    from .watchdog import watch
    phases = [phase_spec(args.mode, args.schedule, args.steps, args.seq_len,
                         args.batch_size, args.accum, args.lr, args.save_every,
                         args.eval_every, args.allow_sft_epochs, weight_decay=args.weight_decay)]
    candidates = [(args.accelerator_type, resolve_zones(args.accelerator_type, args.zones))]
    return watch(args, args.project, f"{args.bucket.rstrip('/')}/{args.campaign_name}",
                 args.ledger, candidates, phases, args.download_to)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    ap.add_argument("action", choices=("plan", "watchdog"))
    ap.add_argument("--accelerator-type", choices=tuple(TPU_SPOT_SPECS.keys()), default="v5litepod-4")
    ap.add_argument("--project", default=DEFAULT_PROJECT)
    ap.add_argument("--bucket", default=DEFAULT_BUCKET)
    ap.add_argument("--campaign-name", default="ganesh-tpu-spot-v1")
    ap.add_argument("--zones", help="Optional comma-separated zone override")
    ap.add_argument("--ledger", type=Path, default=ROOT / "runs/tpu_spot_ledger.json")
    ap.add_argument("--hard-cap-usd", type=float, default=5.00)
    ap.add_argument("--mode", choices=("pretrain", "sft"), default="pretrain")
    ap.add_argument("--schedule", choices=("wsd", "cosine"), default="wsd")
    ap.add_argument("--steps", type=int, default=1000)
    ap.add_argument("--seq-len", type=int, default=4096)
    ap.add_argument("--batch-size", type=int, default=1)
    ap.add_argument("--accum", type=int, default=64)
    ap.add_argument("--lr", type=float, default=2e-5)
    ap.add_argument("--weight-decay", type=float, default=0.1)
    ap.add_argument("--save-every", type=int, default=150)
    ap.add_argument("--eval-every", type=int, default=300)
    ap.add_argument("--allow-sft-epochs", action="store_true")
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--download-to", type=Path)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--approve-paid-gcp", action="store_true")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.action == "plan":
        return cmd_plan(args)
    return cmd_watchdog(args)


if __name__ == "__main__":
    raise SystemExit(main())
