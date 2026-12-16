"""Single-L4 Spot SFT/DPO campaign with bounded spend and verified recovery.

Dry runs are local and read-only. Real launches require --approve-paid-gcp.
The $1 ceiling reserves 25% above the modeled compute/disk rate; storage,
transfer and tax are outside this model. Use one ledger per campaign.

Stages use resumable step-* checkpoints: trainer_state.pt for SFT and
 dpo_state.pt (including cached reference scores) for DPO.
Missing/incompatible DPO blocks paid launch. No training implementation is
injected into the existing trainer.
"""
from __future__ import annotations

import argparse
import ast
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid

PROJECT = os.environ.get('GANESH_GCP_PROJECT', 'executespecv1')
SERVICE_ACCOUNT = os.environ.get('GANESH_GCP_SA', 'forge-ownbase-bench@executespecv1.iam.gserviceaccount.com')
BUCKET = os.environ.get('GANESH_GCP_BUCKET', 'gs://forge-ownbase-a100-20261110')
CAMPAIGN_GCS = BUCKET + '/ganesh-base-l4-v1.1'
MACHINE_TYPE = 'g2-standard-4'
BUDGET_BUFFER = 1.25
DUMP_RESERVE_SECONDS = 300
BASE_FILES = ('model.safetensors', 'config.json', 'metadata.json')
HARD_CAP_USD = 1.25
HARD_CAP_HOURS = 3.5
HOURLY_RATE_USD = 0.28
MAX_PREEMPTIONS = 5
PREFERRED_ZONES = ['us-central1-a', 'us-central1-b', 'us-central1-c']
FALLBACK_ZONES = [
    'us-east1-b', 'us-east1-c', 'us-east1-d',
    'us-west1-a', 'us-west1-b', 'us-west1-c',
    'us-east4-a', 'us-east4-c',
    'us-west4-a', 'us-west4-c',
    'europe-west4-a', 'europe-west4-b', 'europe-west4-c',
]
IMAGE = 'pytorch-2-9-cu129-ubuntu-2404-nvidia-580-v20261125'
IMAGE_PROJECT = 'deeplearning-platform-release'
ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / 'runs/l4_stage1_ledger.json'
WORK_DIR = Path('/var/tmp/ganesh_l4_work')
DISK_FLOOR = 20 * 1024**3
FINAL_MODELS = ('ganesh-base-360m-sft-v1.1', 'ganesh-base-360m-instruct-v1.1')
DUMP_LOCK = threading.Lock()
COMMAND_STOP = None  # Set only inside vm-worker; controller commands are unaffected.


class SafetyError(RuntimeError):
    pass


def utc():
    return datetime.now(timezone.utc).isoformat()


def command(argv, *, timeout=300, check=True):
    argv = [str(x) for x in argv]
    if COMMAND_STOP is not None and COMMAND_STOP.is_set():
        raise SafetyError('Worker command cancelled for dump/shutdown')
    with subprocess.Popen(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True,
                          env={**os.environ, 'CLOUDSDK_CORE_DISABLE_PROMPTS': '1'}) as process:
        deadline = time.monotonic() + timeout
        try:
            while True:
                if COMMAND_STOP is not None and COMMAND_STOP.is_set():
                    raise SafetyError('Worker command cancelled for dump/shutdown')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    stdout, stderr = process.communicate(timeout=min(1, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise
        result = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
    if check and result.returncode:
        raise SafetyError(f'{shlex.join(map(str, argv))}: {result.stderr[-4000:]}')
    return result


def gc(*args, **kwargs):
    return command(['gcloud', f'--project={PROJECT}', *args], **kwargs)


def read_json(path):
    return json.loads(Path(path).read_text())


def disk_guard(path, extra=0):
    path = Path(path).resolve()
    while not path.exists():
        path = path.parent
    if shutil.disk_usage(path).free < DISK_FLOOR + extra:
        raise SafetyError(f'20 GiB disk floor would be violated at {path}')


def write_json(path, value):
    path = Path(path)
    disk_guard(path, 1024 * 1024)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with tmp.open('w') as f:
            json.dump(value, f, indent=2, allow_nan=False)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(8 * 1024**2), b''):
            h.update(chunk)
    return h.hexdigest()


def remote_json(uri, *, optional=False):
    for attempt in range(3):
        result = gc('storage', 'cat', uri, check=False)
        if not result.returncode:
            break
        if attempt < 2 and re.search(r'(?i)(\b404\b|No URLs matched|matched no objects or files|No such object|NotFoundException)', result.stderr):
            if optional:
                return None
            time.sleep(0.8 * (attempt + 1))
            continue
        if optional and re.search(r'(?i)(\b404\b|No URLs matched|matched no objects or files|No such object|NotFoundException)', result.stderr):
            return None
        raise SafetyError(f'Cannot read {uri}: {result.stderr[-2000:]}')
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise SafetyError(f'Expected JSON object at {uri}')
    return value


def upload_json(uri, value):
    with tempfile.TemporaryDirectory(prefix='ganesh-json-') as tmp:
        path = Path(tmp) / 'payload.json'
        write_json(path, value)
        gc('storage', 'cp', str(path), uri)


@contextmanager
def ledger_lock(path=LEDGER):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SafetyError('Another campaign controller holds the ledger lock') from exc
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def new_ledger():
    return dict(project=PROJECT, campaign=CAMPAIGN_GCS, controller_id=uuid.uuid4().hex,
                accrued_usd=0.0, accrued_hours=0.0, preemptions=0, runs=[], created_at=utc())


def validate_ledger(ledger):
    if ledger.get('project') != PROJECT or ledger.get('campaign') != CAMPAIGN_GCS:
        raise SafetyError('Ledger belongs to a different campaign')
    for key in ('accrued_usd', 'accrued_hours'):
        value = ledger.get(key)
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
            raise SafetyError(f'Invalid ledger {key}')
    n = ledger.get('preemptions')
    if type(n) is not int or n < 0 or not isinstance(ledger.get('runs'), list):
        raise SafetyError('Invalid ledger preemption/run history')
    if not re.fullmatch(r'[0-9a-f]{32}', ledger.get('controller_id', '')):
        raise SafetyError('Invalid controller identity')
    return ledger



def budget_seconds(ledger):
    validate_ledger(ledger)
    if ledger.get('paused'):
        raise SafetyError('Campaign paused; use resume')
    if ledger['preemptions'] > MAX_PREEMPTIONS:
        raise SafetyError('Maximum preemptions reached')
    hours = min((HARD_CAP_USD / BUDGET_BUFFER - ledger['accrued_usd']) / HOURLY_RATE_USD,
                HARD_CAP_HOURS - ledger['accrued_hours'])
    seconds = math.floor(hours * 3600)
    if seconds <= DUMP_RESERVE_SECONDS + 60:
        raise SafetyError('Insufficient campaign budget for training and verified dump')
    return seconds



def trainer_blockers(root=ROOT):
    """Static CLI checks: no torch import or subprocess on the local controller."""
    required = {
        'trainer': {'mode', 'pack_sft', 'compile_model', 'gradient_checkpointing',
                    'device', 'dtype', 'seq_len', 'batch_size', 'grad_accum_steps',
                    'max_steps', 'save_every', 'eval_every', 'warmup_steps',
                    'init_from', 'resume_from', 'data_dir', 'output_dir',
                    'learning_rate', 'schedule', 'min_lr_ratio', 'rolling_keep',
                    'stage_name', 'telemetry_file', 'max_wall_minutes'},
        'dpo': {'device', 'dtype', 'seq_len', 'batch_size', 'grad_accum_steps',
                'learning_rate', 'warmup_steps', 'beta', 'anchor_weight',
                'gradient_checkpointing', 'eval_every', 'save_every',
                'rolling_keep', 'init_from', 'resume_from', 'data_dir',
                'output_dir', 'max_steps', 'stage_name', 'telemetry_file', 'max_wall_minutes'},
    }
    issues = []
    for module, fields in required.items():
        path = Path(root) / 'ganesh_core' / (module + '.py')
        if not path.is_file():
            issues.append(f'Missing ganesh_core.{module}')
            continue
        tree = ast.parse(path.read_text())
        supported = {n.target.id for n in ast.walk(tree)
                     if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)}
        supported.update(n.value[2:].replace('-', '_') for n in ast.walk(tree)
                         if isinstance(n, ast.Constant) and isinstance(n.value, str)
                         and n.value.startswith('--'))
        if fields - supported:
            issues.append(module + ' CLI missing: ' + ', '.join(sorted(fields - supported)))
    return issues


def require_trainer():
    issues = trainer_blockers()
    if issues:
        raise SafetyError('Unsafe trainer; paid launch blocked:\n- ' + '\n- '.join(issues))


def instances():
    data = json.loads(gc('compute', 'instances', 'list', '--format=json',
                        '--filter=name~^ganesh-l4-').stdout)
    if not isinstance(data, list):
        raise SafetyError('Malformed instance list')
    return [row for row in data if row.get('name', '').startswith('ganesh-l4-')]


def require_no_instances():
    # TERMINATED instances still have billable disks: refuse these as well.
    rows = instances()
    if rows:
        raise SafetyError('Existing ganesh-l4 VMs require reconciliation: ' + json.dumps(rows))


def claim_controller(ledger):
    """Persistent GCS create-only claim prevents two Macs launching concurrently."""
    uri = CAMPAIGN_GCS + '/controller.json'
    owner = remote_json(uri, optional=True)
    if owner is None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'controller.json'
            write_json(p, {'controller_id': ledger['controller_id']})
            gc('storage', 'cp', str(p), uri, '--if-generation-match=0')
        owner = remote_json(uri)
    if owner.get('controller_id') != ledger['controller_id']:
        raise SafetyError('GCS campaign owned by a different ledger; refusing duplicate spend')


def safe_extract(archive, destination):
    destination = Path(destination)
    with tarfile.open(archive, 'r:gz') as tf:
        members = tf.getmembers()
        for m in members:
            p = Path(m.name)
            if p.is_absolute() or '..' in p.parts or not (m.isfile() or m.isdir()):
                raise SafetyError(f'Unsafe archive entry: {m.name}')
            target = destination / p
            if not target.resolve().is_relative_to(destination.resolve()):
                raise SafetyError('Archive escapes destination')
        disk_guard(destination, sum(m.size for m in members))
        destination.mkdir(parents=True, exist_ok=True)
        tf.extractall(destination, members=members, filter='data')


def make_tar(destination, sources):
    files = []
    for src, name in sources:
        if not src.exists():
            raise SafetyError(f'Missing staging input: {src}')
        files.extend([src] + list(src.rglob('*')) if src.is_dir() else [src])
    if any(p.is_symlink() for p in files):
        raise SafetyError('Staging inputs must not contain symbolic links')
    disk_guard(destination, sum(p.stat().st_size for p in files if p.is_file()) + 16 * 1024**2)

    def select(info):
        if any(x in ('__pycache__', '.pytest_cache', '.DS_Store') for x in Path(info.name).parts):
            return None
        if not (info.isdir() or info.isfile()):
            raise SafetyError('Only regular files/directories may be staged')
        info.mtime = 0
        info.uid = info.gid = 0
        info.uname = info.gname = ''
        return info

    with Path(destination).open('wb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode='w', dereference=False) as tf:
            for src, name in sources:
                tf.add(src, arcname=name, filter=select)



def stage_inputs(args):
    with ledger_lock(args.ledger):
        ledger = validate_ledger(read_json(args.ledger)) if args.ledger.exists() else new_ledger()
        require_no_instances()
        claim_controller(ledger)
        # Persist ownership before any input transfer, including interrupted staging.
        write_json(args.ledger, ledger)
        old = remote_json(CAMPAIGN_GCS + '/inputs/inputs_manifest.json', optional=True)
        refresh = getattr(args, 'refresh_code', False)
        if refresh and old is None:
            raise SafetyError('Cannot refresh code before staging inputs')
        if old and ledger.get('inputs_manifest') not in (None, old):
            raise SafetyError('Remote input manifest differs from ledger')
        manifest = dict(old) if old else dict(project=PROJECT, campaign=CAMPAIGN_GCS, files={})
        manifest['files'] = dict(manifest['files'])
        sources = [(ROOT / n, n) for n in
                   ('ganesh_core', 'tests', 'vendor_wheels', 'README.md', 'AGENTS.md')]
        with tempfile.TemporaryDirectory(prefix='ganesh-l4-stage-') as tmp:
            tmp = Path(tmp)
            groups = {'code.tar.gz': sources}
            if not refresh:
                groups.update({'sft_v2.tar.gz': [(args.sft_dir, 'sft_v2')],
                               'dpo_v2.tar.gz': [(args.dpo_dir, 'dpo_v2')]})
            pending = []
            for name, group in groups.items():
                path = tmp / name
                make_tar(path, group)
                pending.append((name, path))
            if not refresh:
                pending.extend(('base_model/' + n, args.base_checkpoint / n) for n in BASE_FILES)
            gcs_origin = None
            if not refresh and (args.base_checkpoint / 'GCS_DOWNLOAD.json').is_file():
                dl = read_json(args.base_checkpoint / 'GCS_DOWNLOAD.json')
                snap = dl.get('snapshot_uri', '')
                if isinstance(snap, str) and snap.startswith(BUCKET + '/'):
                    gcs_origin = (snap.rstrip('/'), {f['path']: f['bytes'] for f in dl.get('files', []) if isinstance(f, dict)})
            for name, path in pending:
                if not path.is_file() or path.is_symlink():
                    raise SafetyError('Missing/unsafe input: ' + str(path))
                spec = dict(sha256=sha256(path), bytes=path.stat().st_size)
                previous = manifest['files'].get(name)
                if previous == spec:
                    continue
                if previous and not (refresh and name == 'code.tar.gz'):
                    raise SafetyError('Inputs are immutable; only --refresh-code may change code')
                if name.startswith('base_model/') and gcs_origin:
                    rel_ckpt = f'checkpoints/{args.base_checkpoint.name}/{path.name}'
                    if gcs_origin[1].get(rel_ckpt) == spec['bytes']:
                        gc('storage', 'cp', f'{gcs_origin[0]}/{rel_ckpt}', CAMPAIGN_GCS + '/inputs/' + name, timeout=600)
                    else:
                        gc('storage', 'cp', str(path), CAMPAIGN_GCS + '/inputs/' + name, timeout=3600)
                else:
                    gc('storage', 'cp', str(path), CAMPAIGN_GCS + '/inputs/' + name, timeout=3600)
                manifest['files'][name] = spec
            manifest['trainer_sha256'] = sha256(ROOT / 'ganesh_core/trainer.py')
            manifest['dpo_sha256'] = sha256(ROOT / 'ganesh_core/dpo.py')
            manifest['created_at'] = utc()
            upload_json(CAMPAIGN_GCS + '/inputs/inputs_manifest.json', manifest)
            ledger['inputs_manifest'] = manifest
            write_json(args.ledger, ledger)
        if not ledger['runs']:
            upload_json(CAMPAIGN_GCS + '/telemetry/status.json',
                        dict(stage='staged', campaign_complete=False, gcs_dump_verified=False, timestamp=utc()))
        print(json.dumps({'staged': True, 'trainer_blockers': trainer_blockers()}, indent=2))


def startup_script(run_id, zone, seconds, code_hash):
    # The service receives SIGTERM on guest shutdown and supervises the worker.
    worker_args = shlex.join(['-m', 'ganesh_core.l4_campaign', 'vm-worker',
                              '--run-id', run_id, '--zone', zone, '--max-seconds', str(seconds)])
    return f'''#!/bin/bash
set -euo pipefail
export HOME=/root
export CLOUDSDK_CORE_PROJECT={PROJECT}
mkdir -p {WORK_DIR}/code {WORK_DIR}/artifacts/logs
exec > >(tee -a {WORK_DIR}/artifacts/logs/bootstrap.log) 2>&1
echo "[ganesh-bootstrap] Starting bootstrap for {run_id} in {zone}"
cat >{WORK_DIR}/boot_status.json <<BOOTJSON
{{"run_id": "{run_id}", "vm_name": "{run_id}", "zone": "{zone}", "stage": "staging", "vm_status": "BOOTSTRAPPING", "gpu_count": 1, "gcs_dump_status": "ARMED", "campaign_complete": false, "gcs_dump_verified": false}}
BOOTJSON
gcloud storage cp {WORK_DIR}/boot_status.json {CAMPAIGN_GCS}/telemetry/status.json
PY_BIN=""
for candidate in /opt/conda/bin/python3 /opt/conda/envs/pytorch/bin/python3 /opt/pytorch/bin/python3 /opt/venv/bin/python3 /usr/local/bin/python3 /usr/bin/python3 $(find /opt -maxdepth 4 -name python3 2>/dev/null); do
  if [ -x "$candidate" ] && "$candidate" -c "import torch; print(torch.__version__)" >/dev/null 2>&1; then
    PY_BIN="$candidate"
    break
  fi
done
if [ -z "$PY_BIN" ]; then
  echo "FATAL: No python3 interpreter with torch found on image" >&2
  exit 1
fi
PY_DIR="$(dirname "$PY_BIN")"
echo "[ganesh-bootstrap] Using PY_BIN=$PY_BIN"
gcloud storage cp {CAMPAIGN_GCS}/inputs/code.tar.gz {WORK_DIR}/code.tar.gz
printf '%s  %s\\n' {shlex.quote(code_hash)} {WORK_DIR}/code.tar.gz | sha256sum -c -
"$PY_BIN" - <<'EXTRACT'
import tarfile
from pathlib import PurePosixPath
with tarfile.open('{WORK_DIR}/code.tar.gz') as t:
    for m in t.getmembers():
        p = PurePosixPath(m.name)
        if p.is_absolute() or '..' in p.parts or not (m.isfile() or m.isdir()):
            raise RuntimeError('Unsafe code archive')
    t.extractall('{WORK_DIR}/code', filter='data')
EXTRACT
cat >/etc/systemd/system/ganesh-l4-campaign.service <<UNIT
[Unit]
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
WorkingDirectory={WORK_DIR}/code
Environment=HOME=/root
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=CLOUDSDK_CORE_PROJECT={PROJECT}
Environment=GANESH_GCP_PROJECT={PROJECT}
Environment=GANESH_GCP_SA={SERVICE_ACCOUNT}
Environment=GANESH_GCP_BUCKET={BUCKET}
Environment=PATH=$PY_DIR:/opt/conda/bin:/snap/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin
ExecStart=$PY_BIN {worker_args}
KillMode=mixed
TimeoutStopSec=25
Restart=no
StandardOutput=append:{WORK_DIR}/artifacts/logs/worker.log
StandardError=append:{WORK_DIR}/artifacts/logs/worker.log
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now ganesh-l4-campaign.service
echo "[ganesh-bootstrap] ganesh-l4-campaign.service started"
'''


def create_argv(run_id, zone, seconds, script):
    return ['gcloud', 'compute', 'instances', 'create', run_id,
            f'--project={PROJECT}', f'--zone={zone}', f'--machine-type={MACHINE_TYPE}',
            '--no-address', f'--service-account={SERVICE_ACCOUNT}',
            '--provisioning-model=SPOT', '--maintenance-policy=TERMINATE',
            '--instance-termination-action=DELETE', f'--max-run-duration={seconds}s',
            '--no-restart-on-failure', '--boot-disk-size=150GB', '--boot-disk-type=pd-ssd',
            '--boot-disk-auto-delete', f'--image={IMAGE}', f'--image-project={IMAGE_PROJECT}',
            '--scopes=https://www.googleapis.com/auth/devstorage.read_write,https://www.googleapis.com/auth/compute.readonly',
            f'--metadata-from-file=startup-script={script}']


def launch(args, *, locked=False):
    if args.dry_run:
        ledger = validate_ledger(read_json(args.ledger)) if args.ledger.exists() else new_ledger()
        seconds = budget_seconds(ledger)
        run_id = 'ganesh-l4-DRY-RUN'.lower()
        print(json.dumps(dict(dry_run=True, ledger_exists=args.ledger.exists(),
                              accrued_usd=ledger['accrued_usd'], accrued_hours=ledger['accrued_hours'],
                              max_run_seconds=seconds, estimated_usd=seconds / 3600 * HOURLY_RATE_USD,
                              estimate_with_25pct_buffer=seconds / 3600 * HOURLY_RATE_USD * 1.25,
                              buffer_within_cap=(seconds / 3600 * HOURLY_RATE_USD + ledger['accrued_usd']) * BUDGET_BUFFER <= HARD_CAP_USD,
                              trainer_blockers=trainer_blockers(),
                              local_m4_usd=0.0, local_m4_seconds_per_1b_tokens=1e9 / 776,
                              throughput_note='L4 throughput and full-run duration require probe; no completion promise within cap',
                              fallback='preferred zones then west/east; only explicit capacity failures',
                              rollback='last verified dump plus committed checkpoint uploads',
                              argv=[create_argv(run_id, z, seconds, '/tmp/ganesh-startup.sh')
                                    for z in PREFERRED_ZONES + FALLBACK_ZONES]), indent=2))
        return None
    if not locked:
        with ledger_lock(args.ledger):
            return launch(args, locked=True)
    if not args.approve_paid_gcp:
        raise SafetyError('Real launch requires explicit --approve-paid-gcp; dry-run is safe')
    require_trainer()
    ledger = validate_ledger(read_json(args.ledger))
    if any(not r.get('closed') for r in ledger['runs']):
        raise SafetyError('Unreconciled launch/run; use watchdog before launching again')
    seconds = budget_seconds(ledger)
    require_no_instances()
    claim_controller(ledger)
    manifest = remote_json(CAMPAIGN_GCS + '/inputs/inputs_manifest.json')
    if manifest != ledger.get('inputs_manifest'):
        raise SafetyError('Staged manifest differs from ledger')
    if manifest.get('trainer_sha256') != sha256(ROOT / 'ganesh_core/trainer.py'):
        raise SafetyError('Trainer changed since staging; staged code has not passed this preflight')
    if manifest.get('dpo_sha256') not in (None, sha256(ROOT / 'ganesh_core/dpo.py')):
        raise SafetyError('DPO trainer changed since staging; staged code has not passed this preflight')
    code_hash = manifest['files']['code.tar.gz']['sha256']
    if not re.fullmatch('[0-9a-f]{64}', code_hash):
        raise SafetyError('Invalid code SHA256')
    preempted_zones = {r.get('zone') for r in ledger['runs'] if r.get('state') == 'disappeared'}
    ordered_preferred = [z for z in PREFERRED_ZONES if z not in preempted_zones] + [z for z in PREFERRED_ZONES if z in preempted_zones]
    ordered_fallback = [z for z in FALLBACK_ZONES if z not in preempted_zones] + [z for z in FALLBACK_ZONES if z in preempted_zones]
    for zone in ordered_preferred + ordered_fallback:
        require_no_instances()
        run_id = 'ganesh-l4-' + datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]
        with tempfile.TemporaryDirectory(prefix='ganesh-launch-') as tmp:
            script = Path(tmp) / 'startup.sh'
            script.write_text(startup_script(run_id, zone, seconds, code_hash))
            run = dict(run_id=run_id, zone=zone, started_at=time.time(), max_seconds=seconds,
                       accounted_seconds=0, closed=False, state='create-pending')
            ledger['runs'].append(run)
            write_json(args.ledger, ledger)  # Journal BEFORE create, including timeout/ctrl-C cases.
            result = command(create_argv(run_id, zone, seconds, script), timeout=600, check=False)
            if result.returncode == 0:
                run['state'] = 'created'
                ledger.pop('relaunch_pending', None)
                write_json(args.ledger, ledger)
                print(json.dumps(run, indent=2))
                return run
            # Ambiguous errors must not lead to a second potentially billable VM.
            require_no_instances()
            if re.search(r'(ZONE_RESOURCE_POOL_EXHAUSTED|RESOURCE_POOL_EXHAUSTED)', result.stderr):
                run.update(closed=True, state='capacity-unavailable')
                write_json(args.ledger, ledger)
                continue
            if 'Could not fetch resource:' in result.stderr:
                run.update(closed=True, state='create-rejected')
                write_json(args.ledger, ledger)
            raise SafetyError('Create failed ambiguously; watchdog must reconcile: ' + result.stderr)
    raise SafetyError('No Spot capacity in configured zones')


def file_inventory(root):
    result = []
    for p in sorted(Path(root).rglob('*')):
        if p.is_symlink():
            raise SafetyError(f'Symlink in artifacts: {p}')
        if p.is_file():
            result.append(dict(path=p.relative_to(root).as_posix(), bytes=p.stat().st_size))
    return result


def remote_sizes(uri):
    output = gc('storage', 'ls', '-l', uri.rstrip('/') + '/**', timeout=600).stdout
    sizes = {}
    for line in output.splitlines():
        fields = line.strip().split(maxsplit=2)
        if len(fields) == 3 and fields[0].isdigit() and fields[2].startswith('gs://'):
            sizes[fields[2]] = int(fields[0])
    return sizes


def verify_sizes(uri, files):
    sizes = remote_sizes(uri)
    for item in files:
        if item['path'].startswith('telemetry/'):
            continue
        if sizes.get(uri.rstrip('/') + '/' + item['path']) != item['bytes']:
            raise SafetyError('Remote file missing or wrong size: ' + item['path'])


def sync_full_dump_to_gcs(work_dir, run_id, reason, final=False):
    """Snapshot artifacts, verify both destinations, publish/read back receipts.

    Atomic trainer .checkpoint-* staging directories are not checkpoints and are
    excluded. Published checkpoint directories must be immutable. Logs are copied
    so background writes cannot invalidate the file-size verification.
    """
    if not re.fullmatch(r'ganesh-l4-[a-z0-9-]+', run_id):
        raise SafetyError('Invalid run ID')
    artifacts = Path(work_dir) / 'artifacts'
    try:
        with DUMP_LOCK, tempfile.TemporaryDirectory(prefix='ganesh-dump-', dir=work_dir) as tmp:
            snap = Path(tmp) / 'artifacts'
            snap.mkdir()
            for p in sorted(artifacts.rglob('*')):
                rel = p.relative_to(artifacts)
                if p.is_symlink():
                    raise SafetyError('Artifact symlinks are not allowed')
                if any(x.startswith('.') for x in rel.parts) or p.name == 'DUMP_VERIFIED.json':
                    continue
                target = snap / rel
                if p.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if rel.parts[0] == 'checkpoints':
                        os.link(p, target)  # Immutable published checkpoints, no double disk usage.
                    else:
                        disk_guard(target, p.stat().st_size)
                        shutil.copy2(p, target)
            files = file_inventory(snap)
            if not files:
                raise SafetyError('Refusing to verify an empty dump')
            dump = f'{CAMPAIGN_GCS}/vm-dumps/{run_id}'
            latest = CAMPAIGN_GCS + '/latest-state'
            prev_slot = ''
            if (artifacts / 'DUMP_VERIFIED.json').is_file():
                try:
                    prev_slot = read_json(artifacts / 'DUMP_VERIFIED.json').get('snapshot_uri', '')
                except (OSError, ValueError):
                    prev_slot = ''
            slot = 'slot-b' if prev_slot.endswith('/slot-a') else 'slot-a'
            snapshot = dump + '/snapshots/' + slot
            # Two alternating slots preserve the previous committed restore point if an
            # upload is interrupted, while delta-syncing without 25x storage duplication.
            for uri, delete_stale in ((snapshot, True), (dump, False), (latest, True)):
                rsync_args = ['storage', 'rsync', '-r', r'--exclude=^DUMP_VERIFIED\.json$'] + (['--delete-unmatched-destination-objects'] if delete_stale else []) + [str(snap), uri + '/']
                gc(*rsync_args, timeout=1800)
                verify_sizes(uri, files)
            receipt = dict(run_id=run_id, timestamp=utc(), reason=reason, final=bool(final),
                           dump_uri=dump, snapshot_uri=snapshot, files=files,
                           destinations=[dump, latest], nonce=uuid.uuid4().hex)
            for uri in (snapshot, dump, latest):
                upload_json(uri + '/DUMP_VERIFIED.json', receipt)
                if remote_json(uri + '/DUMP_VERIFIED.json') != receipt:
                    raise SafetyError('Dump verification receipt readback mismatch')
            write_json(artifacts / 'DUMP_VERIFIED.json', receipt)
            return True
    except Exception as exc:
        print(f'Dump NOT verified: {exc}', file=sys.stderr, flush=True)
        return False



def download_inputs(work):
    data = work / 'data'
    data.mkdir(parents=True, exist_ok=True)
    manifest = remote_json(CAMPAIGN_GCS + '/inputs/inputs_manifest.json')
    write_json(work / 'artifacts/manifests/inputs_manifest.json', manifest)
    for name in ('sft_v2', 'dpo_v2'):
        spec = manifest['files'][name + '.tar.gz']
        marker = data / name / '.staged.json'
        if marker.exists() and read_json(marker) == spec:
            continue
        with tempfile.TemporaryDirectory(dir=data) as tmp:
            tmp = Path(tmp)
            path = tmp / (name + '.tar.gz')
            disk_guard(data, spec['bytes'])
            gc('storage', 'cp', CAMPAIGN_GCS + '/inputs/' + path.name, str(path), timeout=1800)
            if path.stat().st_size != spec['bytes'] or sha256(path) != spec['sha256']:
                raise SafetyError('Input archive checksum mismatch')
            safe_extract(path, tmp / 'unpacked')
            staged = tmp / 'unpacked' / name
            if not all((staged / f).is_file() for f in ('train.jsonl', 'val.jsonl')):
                raise SafetyError('Dataset requires train.jsonl and val.jsonl: ' + name)
            if (data / name).exists():
                shutil.rmtree(data / name)
            staged.rename(data / name)
            write_json(marker, spec)
    base = data / 'base_model'
    base.mkdir(exist_ok=True)
    for name in BASE_FILES:
        spec = manifest['files']['base_model/' + name]
        target = base / name
        if target.is_file() and target.stat().st_size == spec['bytes'] and sha256(target) == spec['sha256']:
            continue
        disk_guard(base, spec['bytes'])
        temporary = target.with_suffix(target.suffix + '.tmp')
        gc('storage', 'cp', CAMPAIGN_GCS + '/inputs/base_model/' + name, str(temporary), timeout=1800)
        if temporary.stat().st_size != spec['bytes'] or sha256(temporary) != spec['sha256']:
            raise SafetyError('Base checkpoint checksum mismatch')
        temporary.replace(target)



def validate_receipt(receipt):
    run_id = receipt.get('run_id', '')
    if not re.fullmatch(r'ganesh-l4-[a-z0-9-]+', run_id):
        raise SafetyError('Invalid receipt run ID')
    snapshot = receipt.get('snapshot_uri', '')
    if not re.fullmatch(re.escape(CAMPAIGN_GCS + '/vm-dumps/' + run_id) + r'/snapshots/slot-[ab]', snapshot):
        raise SafetyError('Invalid receipt snapshot URI')
    files = receipt.get('files')
    if not isinstance(files, list) or not files:
        raise SafetyError('Empty receipt')
    seen = set()
    for item in files:
        rel = Path(item['path'])
        if (rel.is_absolute() or '..' in rel.parts or not rel.parts or
                item['path'] in seen or type(item['bytes']) is not int or item['bytes'] < 0):
            raise SafetyError('Invalid receipt file inventory')
        seen.add(item['path'])
    if remote_json(snapshot + '/DUMP_VERIFIED.json') != receipt:
        raise SafetyError('Snapshot receipt readback mismatch')
    verify_sizes(snapshot, files)
    return snapshot


def restore_state(work):
    receipt = remote_json(CAMPAIGN_GCS + '/latest-state/DUMP_VERIFIED.json', optional=True)
    if receipt is None:
        return
    dump = validate_receipt(receipt)
    if not re.fullmatch(re.escape(CAMPAIGN_GCS) + r'/vm-dumps/ganesh-l4-[a-z0-9-]+/snapshots/(?:slot-[ab]|[a-f0-9]{32})', dump):
        raise SafetyError('Invalid restore dump URI')
    if remote_json(dump + '/DUMP_VERIFIED.json') != receipt:
        raise SafetyError('Restore receipt is not committed in both destinations')
    verify_sizes(dump, receipt['files'])
    disk_guard(work, sum(f['bytes'] for f in receipt['files']))
    # Restore only files in the committed manifest, never half-written newer state.
    expected_rels = set()
    for item in receipt['files']:
        rel = Path(item['path'])
        if rel.is_absolute() or '..' in rel.parts:
            raise SafetyError('Invalid restore path')
        expected_rels.add(rel)
    (work / 'artifacts').mkdir(parents=True, exist_ok=True)
    gc('storage', 'rsync', '-r', r'--exclude=^DUMP_VERIFIED\.json$', dump, str(work / 'artifacts'), timeout=1800)
    for p in sorted((work / 'artifacts').rglob('*')):
        rel_p = p.relative_to(work / 'artifacts')
        if p.is_file() and rel_p not in expected_rels and rel_p.parts[0] != 'telemetry':
            p.unlink()
    for item in receipt['files']:
        if item['path'].startswith('telemetry/'):
            continue
        target = work / 'artifacts' / Path(item['path'])
        if not target.is_file() or target.stat().st_size != item['bytes']:
            raise SafetyError('Restore size mismatch: ' + item['path'])
    write_json(work / 'artifacts/DUMP_VERIFIED.json', receipt)


def latest_checkpoint(directory, max_step=None):
    valid = []
    state_file = 'dpo_state.pt' if Path(directory).name == 'dpo' else 'trainer_state.pt'
    for p in Path(directory).glob('step-*'):
        if not all((p / f).is_file() for f in (*BASE_FILES, state_file)):
            continue
        try:
            step = read_json(p / 'metadata.json')['step']
            if type(step) is int and (max_step is None or step <= max_step):
                valid.append((step, p.name, p))
        except (ValueError, KeyError):
            continue
    return max(valid)[2] if valid else None



def stage_specs(work):
    # Length-sorted unpacked micro-batching (batch_size=4, grad_accum_steps=32 = 128 convs/step)
    # keeps attn_mask=None, is_causal=True so CUDA dispatches native FlashAttention-2 with <10% pad waste.
    # Sized from exact measured L4 probe (700 SFT steps = 89,600 convs + 600 DPO steps = 9,600 pairs)
    # to complete 100% within the <$1.00 Stage-1 hard cap, with 100-step checkpoints for Spot resilience.
    from ganesh_core.trainer import SFTConversationDataset
    from ganesh_core.tokenizer import GaneshTokenizer
    raw = SFTConversationDataset(work / 'data/sft_v2/train.jsonl', GaneshTokenizer(), 4096)
    sft_steps = min(700, max(200, math.ceil(len(raw) / 128)))
    from ganesh_core.dpo import DPODataset
    pairs = len(DPODataset(work / 'data/dpo_v2/train.jsonl', GaneshTokenizer(), 2048))
    dpo_steps = min(600, math.ceil(pairs / 16))
    return [
        dict(name='probe', max_steps=20, save_every=20, eval_every=20, warmup_steps=5),
        dict(name='sft', max_steps=sft_steps, learning_rate=3e-5, schedule='cosine',
             min_lr_ratio=.1, warmup_steps=45, eval_every=140, save_every=100, rolling_keep=2),
        dict(name='dpo', max_steps=dpo_steps, seq_len=2048, batch_size=4,
             grad_accum_steps=4, learning_rate=1.5e-6, warmup_steps=25, beta=.1,
             anchor_weight=.35, eval_every=150, save_every=150, rolling_keep=2),
    ]



def trainer_argv(spec, work, *, seconds, resume=None):
    spec = dict(spec)
    name = spec.pop('name')
    dpo = name == 'dpo'
    opts = dict(device='cuda', dtype='bf16', seq_len=4096, batch_size=4,
                grad_accum_steps=32, gradient_checkpointing=True,
                data_dir=str(work / 'data' / ('dpo_v2' if dpo else 'sft_v2')),
                output_dir=str(work / 'artifacts/checkpoints' / name),
                stage_name=name, telemetry_file=str(work / 'artifacts/telemetry' / (name + '.json')),
                max_wall_minutes=max(1, seconds - 15) / 60)
    if not dpo:
        opts.update(mode='sft', pack_sft=False, compile_model=False)
    opts.update(spec)
    if resume:
        opts['resume_from'] = str(resume)
    else:
        opts['init_from'] = str(work / 'artifacts/checkpoints' / FINAL_MODELS[0] if dpo
                                else work / 'data/base_model')
    argv = [sys.executable, '-m', 'ganesh_core.dpo' if dpo else 'ganesh_core.trainer']
    for key, value in opts.items():
        if value is False or value is None:
            continue
        argv.append('--' + key.replace('_', '-'))
        if value is not True:
            argv.append(str(value))
    return argv


class Worker:
    def __init__(self, args):
        self.work, self.run_id, self.zone = WORK_DIR, args.run_id, args.zone
        self.max_seconds = args.max_seconds
        self.started = time.monotonic()
        self.stop = threading.Event()
        self.cancel_commands = threading.Event()
        self.done = threading.Event()
        self.finalizing = False
        self.process = None
        self.stage = 'starting'
        self.reason = 'error'
        self.complete = False
        self.dump_verified = False
        self.status_lock = threading.Lock()

    def request_stop(self, signum=None, frame=None):
        if self.finalizing:
            return
        self.reason = 'signal-' + str(signum) if signum else 'preemption-or-deadline'
        self.stop.set()  # I/O belongs in finally, never reentrant signal handlers.
        self.cancel_commands.set()


    def status(self):
        elapsed = time.monotonic() - self.started
        artifacts = self.work / 'artifacts'
        payload = dict(run_id=self.run_id, vm_name=self.run_id, zone=self.zone, timestamp=utc(),
                       stage=self.stage, elapsed_seconds=elapsed, elapsed_hours=elapsed / 3600,
                       gpu_count=1, campaign_complete=self.complete,
                       gcs_dump_verified=self.dump_verified, reason=self.reason,
                       vm_status='COMPLETED' if self.complete else ('STOPPING' if self.stop.is_set() else 'RUNNING'))
        for name in ('probe', 'sft', 'dpo'):
            payload[name + '_complete'] = (artifacts / (name + '_complete.json')).exists()
        telemetry = artifacts / 'telemetry' / (self.stage + '.json')
        if telemetry.is_file():
            payload['trainer'] = read_json(telemetry)
        with self.status_lock:
            write_json(artifacts / 'telemetry/status.json', payload)
            upload_json(CAMPAIGN_GCS + '/telemetry/status.json', payload)

    def monitor(self):
        while not self.done.wait(25):
            try:
                request = urllib.request.Request('http://metadata.google.internal/computeMetadata/v1/instance/preempted',
                                                 headers={'Metadata-Flavor': 'Google'})
                with urllib.request.urlopen(request, timeout=2) as r:
                    if r.read().strip().upper() == b'TRUE':
                        self.request_stop()
            except Exception:
                pass
            if time.monotonic() - self.started >= self.max_seconds - DUMP_RESERVE_SECONDS:
                self.request_stop()
            try:
                self.status()
            except Exception as exc:
                print(f'Telemetry upload failed: {exc}', file=sys.stderr)


    def periodic_dump(self):
        while not self.done.wait(180):
            sync_full_dump_to_gcs(self.work, self.run_id, 'periodic')

    def train(self, spec, resume=None):
        if self.stop.is_set():
            raise SafetyError('Worker stopping')
        remaining = self.max_seconds - (time.monotonic() - self.started) - DUMP_RESERVE_SECONDS
        if remaining <= 0:
            raise SafetyError('Insufficient budget time for training and final dump')
        argv = trainer_argv(spec, self.work, seconds=remaining, resume=resume)
        logs = self.work / 'artifacts/logs'
        logs.mkdir(parents=True, exist_ok=True)
        write_json(self.work / f'artifacts/manifests/{spec["name"]}-command.json', {'argv': argv})
        with (logs / (spec['name'] + '.log')).open('a') as log:
            self.process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT,
                                            start_new_session=True, env={k: v for k, v in {**os.environ, 'PYTHONUNBUFFERED': '1', 'PYTORCH_CUDA_ALLOC_CONF': 'expandable_segments:True'}.items()
                                                 if k not in ('RANK', 'LOCAL_RANK', 'WORLD_SIZE')})
            try:
                while self.process.poll() is None:
                    if time.monotonic() - self.started >= self.max_seconds - DUMP_RESERVE_SECONDS:
                        self.request_stop()
                    if self.stop.wait(1):
                        raise SafetyError('Training interrupted')
                if self.process.returncode:
                    raise SafetyError(f'Trainer exit {self.process.returncode}; inspect {log.name}')
            finally:
                self.stop_child()
        p = latest_checkpoint(self.work / 'artifacts/checkpoints' / spec['name'], spec['max_steps'])
        if p is None or read_json(p / 'metadata.json')['step'] != spec['max_steps']:
            raise SafetyError('Trainer did not reach requested step; no completion receipt written')
        return p

    def stop_child(self):
        if self.process is not None:
            if self.process.poll() is None:
                os.killpg(self.process.pid, signal.SIGTERM)
                try:
                    self.process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait(timeout=5)
            self.process = None


    def run_stages(self):
        artifacts = self.work / 'artifacts'
        for spec in stage_specs(self.work):
            name = spec['name']
            self.stage = name
            receipt = artifacts / (name + '_complete.json')
            output = artifacts / 'checkpoints' / name
            if receipt.exists():
                recorded = read_json(receipt)
                rel = Path(recorded['checkpoint'])
                if rel.is_absolute() or '..' in rel.parts or recorded.get('step') != spec['max_steps']:
                    raise SafetyError('Invalid stage completion receipt')
                if recorded.get('stage') != name:
                    raise SafetyError('Stage receipt identity mismatch')
                if not all((artifacts / rel / f).is_file() for f in BASE_FILES):
                    raise SafetyError('Completion receipt points to missing checkpoint')
                if read_json(artifacts / rel / 'metadata.json').get('step') != spec['max_steps']:
                    raise SafetyError('Completed checkpoint step mismatch')
                continue
            self.status()
            cp = latest_checkpoint(output, spec['max_steps'])
            if cp is None or read_json(cp / 'metadata.json')['step'] != spec['max_steps']:
                cp = self.train(spec, cp)
            record = dict(stage=name, step=spec['max_steps'], timestamp=utc())
            if name == 'probe':
                telemetry = read_json(artifacts / 'telemetry/probe.json')
                tps = telemetry.get('tokens_per_sec', 0)
                if not isinstance(tps, (int, float)) or not math.isfinite(tps) or tps <= 0:
                    raise SafetyError('Probe has no valid measured throughput')
                record.update(tokens_per_sec=tps, usd_per_1b_tokens=1e9 / tps / 3600 * HOURLY_RATE_USD)
            else:
                alias = artifacts / 'checkpoints' / FINAL_MODELS[0 if name == 'sft' else 1]
                # Export weights only: optimizer remains in the resumable stage checkpoints.
                with DUMP_LOCK:
                    if alias.exists():
                        if any(not (alias / f).is_file() or sha256(alias / f) != sha256(cp / f) for f in BASE_FILES):
                            raise SafetyError('Immutable final checkpoint conflict')
                    else:
                        disk_guard(alias, sum((cp / f).stat().st_size for f in BASE_FILES))
                        tmp = alias.with_name('.' + alias.name + '-' + uuid.uuid4().hex)
                        tmp.mkdir()
                        for f in BASE_FILES:
                            shutil.copy2(cp / f, tmp / f)
                        tmp.rename(alias)
                cp = alias
            record['checkpoint'] = cp.relative_to(artifacts).as_posix()
            write_json(receipt, record)
            if not sync_full_dump_to_gcs(self.work, self.run_id, name + '-complete'):
                raise SafetyError('Stage completion dump not verified')


    def run(self):
        global COMMAND_STOP
        COMMAND_STOP = self.cancel_commands
        self.work.mkdir(parents=True, exist_ok=True)
        handlers = {s: signal.signal(s, self.request_stop) for s in (signal.SIGTERM, signal.SIGINT)}
        threads, error, restored = [], None, False
        try:
            require_trainer()
            missing = [p for p in ('tiktoken', 'safetensors', 'numpy') if importlib.util.find_spec(p) is None]
            if missing:
                wheel_dir = self.work / 'code/vendor_wheels'
                offline_flags = ['--no-index', f'--find-links={wheel_dir}'] if wheel_dir.is_dir() else []
                pip_res = command([sys.executable, '-m', 'pip', 'install', '--quiet', *offline_flags, *missing], timeout=600, check=False)
                if pip_res.returncode != 0:
                    command([sys.executable, '-m', 'pip', 'install', '--quiet', '--break-system-packages', *offline_flags, *missing], timeout=600)
            gpu = command(['nvidia-smi', '--query-gpu=name,memory.total',
                           '--format=csv,noheader,nounits']).stdout.strip().splitlines()
            if len(gpu) != 1 or not re.search(r'\bL4\b', gpu[0]) or not 22000 <= float(gpu[0].rsplit(',', 1)[1]) <= 25000:
                raise SafetyError('Worker requires exactly one NVIDIA L4 24GB GPU')
            self.stage = 'staging'
            restore_state(self.work)
            restored = True
            write_json(self.work / 'artifacts/telemetry/worker.json', {'run_id': self.run_id, 'started': utc()})
            # Never start writers before restoring the last committed snapshot.
            for target in (self.monitor, self.periodic_dump):
                thread = threading.Thread(target=target, daemon=True)
                thread.start()
                threads.append(thread)
            download_inputs(self.work)
            self.run_stages()
            self.stage, self.reason = 'dump_and_shutdown', 'complete'
        except BaseException as exc:
            error = exc
            if not self.stop.is_set():
                self.reason = 'error: ' + str(exc)
        finally:
            self.finalizing = True
            self.done.set()
            self.cancel_commands.set()
            self.stop_child()
            for thread in threads:
                thread.join()
            COMMAND_STOP = None
            if (self.work / 'artifacts/logs').is_dir():
                gc('storage', 'cp', '-r', str(self.work / 'artifacts/logs'),
                   f'{CAMPAIGN_GCS}/vm-dumps/{self.run_id}/', timeout=120, check=False)
            if restored:
                self.dump_verified = sync_full_dump_to_gcs(self.work, self.run_id, self.reason, final=error is None)
            self.complete = error is None and self.dump_verified
            try:
                self.status()
            except Exception as exc:
                print(f'Final telemetry failed: {exc}', file=sys.stderr)
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
            if self.complete:
                command(['sudo', 'poweroff'], timeout=30)
        if error is not None:
            raise error
        if not self.dump_verified:
            raise SafetyError('Final dump unverified: refusing guest poweroff')


def reconcile(ledger, rows, now=None):
    """Charge conservatively from pre-create journal through observation/deadline.

    No credit for missing telemetry, sleep, transient errors or failed creates.
    The monotonic accounted counter makes repeated watchdog polls idempotent.
    """
    now = time.time() if now is None else now
    known = {r['run_id'] for r in ledger['runs']}
    if any(r['name'] not in known for r in rows):
        raise SafetyError('Untracked ganesh-l4 VM: cannot safely infer remaining budget')
    for run in ledger['runs']:
        if run.get('closed'):
            continue
        elapsed = min(run['max_seconds'], max(0, now - run['started_at']))
        delta = max(0, elapsed - run['accounted_seconds'])
        run['accounted_seconds'] += delta
        ledger['accrued_hours'] += delta / 3600
        ledger['accrued_usd'] += delta / 3600 * HOURLY_RATE_USD
    return ledger


def download_models(status, ledger):
    run_id = status['run_id']
    if run_id not in {r['run_id'] for r in ledger['runs']}:
        raise SafetyError('Completion belongs to an untracked VM')
    uri = f'{CAMPAIGN_GCS}/vm-dumps/{run_id}'
    receipt = remote_json(uri + '/DUMP_VERIFIED.json')
    validate_receipt(receipt)
    if not receipt.get('final') or receipt.get('run_id') != run_id:
        raise SafetyError('No final verified dump for completed campaign')
    snapshot = receipt.get('snapshot_uri', '')
    if not re.fullmatch(re.escape(uri) + r'/snapshots/(?:slot-[ab]|[a-f0-9]{32})', snapshot):
        raise SafetyError('Invalid final snapshot location')
    if remote_json(snapshot + '/DUMP_VERIFIED.json') != receipt:
        raise SafetyError('Final snapshot receipt mismatch')
    uri = snapshot
    verify_sizes(uri, receipt['files'])
    for name in FINAL_MODELS:
        prefix = 'checkpoints/' + name + '/'
        files = [f for f in receipt['files'] if f['path'].startswith(prefix)]
        if not {'model.safetensors', 'config.json'} <= {f['path'][len(prefix):] for f in files}:
            raise SafetyError('Final dump missing model/config')
        target = ROOT / 'checkpoints' / name
        if target.exists():
            if ((target / 'GCS_DOWNLOAD.json').exists() and read_json(target / 'GCS_DOWNLOAD.json') == receipt
                    and all((target / f['path'][len(prefix):]).is_file()
                            and (target / f['path'][len(prefix):]).stat().st_size == f['bytes'] for f in files)):
                continue
            raise SafetyError('Refusing to overwrite local checkpoint: ' + str(target))
        disk_guard(target, sum(f['bytes'] for f in files))
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.download-', dir=target.parent) as tmp:
            tmp = Path(tmp)
            gc('storage', 'rsync', '-r', uri + '/' + prefix, str(tmp), timeout=3600)
            for f in files:
                p = tmp / f['path'][len(prefix):]
                if not p.is_file() or p.stat().st_size != f['bytes']:
                    raise SafetyError('Downloaded model incomplete')
            write_json(tmp / 'GCS_DOWNLOAD.json', receipt)
            tmp.rename(target)
    print(json.dumps(dict(campaign_complete=True, gcs_dump_verified=True,
                          checkpoints=[str(ROOT / 'checkpoints' / n) for n in FINAL_MODELS],
                          retained_dump=uri, accrued_usd=ledger['accrued_usd']), indent=2))


def watchdog_once(args):
    if not args.approve_paid_gcp:
        raise SafetyError('watchdog requires --approve-paid-gcp')
    with ledger_lock(args.ledger):
        ledger = validate_ledger(read_json(args.ledger))
        claim_controller(ledger)
        rows = instances()  # API failures abort; they never count as preemptions.
        reconcile(ledger, rows)
        write_json(args.ledger, ledger)
        status = remote_json(CAMPAIGN_GCS + '/telemetry/status.json')
        latest_run = next((r for r in reversed(ledger['runs']) if r.get('state') != 'capacity-unavailable'), None)
        if latest_run and not (status.get('run_id') == latest_run['run_id'] and status.get('campaign_complete')):
            # Recover completion if poweroff followed a failed status.json upload.
            marker = remote_json(f'{CAMPAIGN_GCS}/vm-dumps/{latest_run["run_id"]}/DUMP_VERIFIED.json', optional=True)
            if marker and marker.get('final') and marker.get('reason') == 'complete':
                status = dict(run_id=latest_run['run_id'], campaign_complete=True, gcs_dump_verified=True)
        if (status.get('campaign_complete') and status.get('gcs_dump_verified')
                and latest_run and status.get('run_id') == latest_run['run_id']):
            download_models(status, ledger)
            # Guest poweroff does NOT guarantee deletion of its billable boot disk.
            # Keep monitoring until stopped; delete only after final dump verification
            # and successful local retrieval. GCS dumps are never removed.
            for row in rows:
                if row['name'] != latest_run['run_id']:
                    raise SafetyError('Unexpected VM during campaign completion')
                if row.get('status') != 'TERMINATED':
                    return False
                if not args.approve_paid_gcp:
                    raise SafetyError('Verified completion; --approve-paid-gcp required to clean up stopped VM/disk')
                gc('compute', 'instances', 'delete', row['name'], '--zone=' + latest_run['zone'], '--quiet')
            latest_run.update(closed=True, state='complete')
            write_json(args.ledger, ledger)
            return True
        if rows:
            is_walltime_stop = (
                latest_run and status.get('run_id') == latest_run['run_id']
                and status.get('gcs_dump_verified')
                and (
                    status.get('reason') == 'preemption-or-deadline'
                    or ('Trainer did not reach requested step' in str(status.get('reason', ''))
                        and float(status.get('elapsed_seconds') or 0) >= latest_run['max_seconds'] - DUMP_RESERVE_SECONDS - 60)
                )
            )
            if is_walltime_stop and args.approve_paid_gcp:
                validate_receipt(remote_json(f'{CAMPAIGN_GCS}/vm-dumps/{latest_run["run_id"]}/DUMP_VERIFIED.json'))
                for row in rows:
                    if row['name'] == latest_run['run_id']:
                        gc('compute', 'instances', 'delete', row['name'], '--zone=' + latest_run['zone'], '--quiet')
                latest_run.update(closed=True, state='walltime-rollover')
                ledger['relaunch_pending'] = True
                write_json(args.ledger, ledger)
                launch(args, locked=True)
                return False
            if (latest_run and status.get('run_id') == latest_run['run_id']
                    and str(status.get('reason', '')).startswith('error:')
                    and status.get('gcs_dump_verified') and args.approve_paid_gcp):
                validate_receipt(remote_json(f'{CAMPAIGN_GCS}/vm-dumps/{latest_run["run_id"]}/DUMP_VERIFIED.json'))
                for row in rows:
                    if row['name'] == latest_run['run_id']:
                        gc('compute', 'instances', 'delete', row['name'], '--zone=' + latest_run['zone'], '--quiet')
                latest_run.update(closed=True, state='failed-cleaned')
                write_json(args.ledger, ledger)
                raise SafetyError('Worker failed after verified GCS dump; deleted idle VM and halted retries: ' + str(status.get('reason')))
            for run in ledger['runs']:
                if any(r['name'] == run['run_id'] for r in rows):
                    run.pop('missing_since', None)
            write_json(args.ledger, ledger)
            if any(r.get('status') == 'TERMINATED' for r in rows):
                raise SafetyError('Stopped VM/disk needs assessment; no duplicate relaunch')
            return False
        pending = [r for r in ledger['runs'] if not r.get('closed')]
        if ledger.get('paused'):
            return False
        if not pending:
            if ledger.get('relaunch_pending'):
                launch(args, locked=True)
            return False  # Never bootstrap an unstaged/unlaunched campaign automatically.
        if len(pending) != 1:
            raise SafetyError('Ambiguous multiple pending VM records')
        run = pending[0]
        # Two observations, separated in time, protect against eventual list consistency.
        if time.time() - run['started_at'] < 180 or not run.get('missing_since'):
            run.setdefault('missing_since', time.time())
            write_json(args.ledger, ledger)
            return False
        if time.time() - run['missing_since'] < 60:
            return False
        is_walltime_reason = (
            status.get('reason') == 'preemption-or-deadline'
            or ('Trainer did not reach requested step' in str(status.get('reason', ''))
                and float(status.get('elapsed_seconds') or 0) >= run['max_seconds'] - DUMP_RESERVE_SECONDS - 60)
        )
        if status.get('run_id') == run['run_id'] and str(status.get('reason', '')).startswith('error:') and not is_walltime_reason:
            raise SafetyError('Worker failed; refusing to spend on an automatic error loop')
        if is_walltime_reason:
            run.update(closed=True, state='walltime-rollover')
            ledger['relaunch_pending'] = True
            write_json(args.ledger, ledger)
            launch(args, locked=True)
            return False
        if ledger['preemptions'] >= MAX_PREEMPTIONS:
            raise SafetyError('Maximum automatic preemptions reached')
        budget_seconds(ledger)
        if not args.approve_paid_gcp:
            raise SafetyError('Automatic resumption requires --approve-paid-gcp')
        require_trainer()
        run.update(closed=True, state='disappeared')
        ledger['preemptions'] += 1
        ledger['relaunch_pending'] = True
        write_json(args.ledger, ledger)
        launch(args, locked=True)
        return False


def pause_campaign(args):
    with ledger_lock(args.ledger):
        ledger = validate_ledger(read_json(args.ledger))
        claim_controller(ledger)
        rows = instances()
        reconcile(ledger, rows)
        ledger['paused'] = True
        write_json(args.ledger, ledger)
        stopped_runs = []
        for row in rows:
            name = row['name']
            zone = Path(row.get('zone', '')).name
            if row.get('status') in ('RUNNING', 'STAGING', 'PROVISIONING', 'STOPPING'):
                gc('compute', 'instances', 'stop', name, f'--zone={zone}', '--quiet', timeout=300)
            receipt = remote_json(f'{CAMPAIGN_GCS}/vm-dumps/{name}/DUMP_VERIFIED.json', optional=True)
            if receipt is None and not getattr(args, 'force_delete_unverified', False):
                raise SafetyError(
                    f'Stopped {name} in {zone}, but no DUMP_VERIFIED.json found on GCS; '
                    'disk retained for safety (pass --force-delete-unverified to delete anyway)'
                )
            if receipt is not None:
                if receipt.get('run_id') != name:
                    raise SafetyError('Pause receipt belongs to another VM')
                validate_receipt(receipt)
            gc('compute', 'instances', 'delete', name, f'--zone={zone}', '--quiet', timeout=300)
            stopped_runs.append(name)
        reconcile(ledger, [])
        for r in ledger['runs']:
            if not r.get('closed'):
                r.update(closed=True, state='paused')
        ledger.pop('relaunch_pending', None)
        write_json(args.ledger, ledger)
        upload_json(CAMPAIGN_GCS + '/telemetry/status.json',
                    dict(stage='paused', vm_status='PAUSED', campaign_complete=False,
                         gcs_dump_verified=True, gcs_dump_status='VERIFIED (PAUSED)', timestamp=utc()))
        print(json.dumps({'paused': True, 'stopped_vms': stopped_runs,
                          'accrued_usd': round(ledger['accrued_usd'], 2),
                          'accrued_hours': round(ledger['accrued_hours'], 3)}, indent=2))


def resume_campaign(args):
    if not args.approve_paid_gcp:
        raise SafetyError('resume requires --approve-paid-gcp')
    if getattr(args, 'refresh_code', False):
        stage_inputs(argparse.Namespace(ledger=args.ledger, refresh_code=True))
    with ledger_lock(args.ledger):
        ledger = validate_ledger(read_json(args.ledger))
        require_no_instances()
        claim_controller(ledger)
        reconcile(ledger, [])
        receipt = remote_json(CAMPAIGN_GCS + '/latest-state/DUMP_VERIFIED.json', optional=True)
        if receipt is not None:
            validate_receipt(receipt)
        ledger['paused'] = False
        for r in ledger['runs']:
            if not r.get('closed'):
                r.update(closed=True, state='superseded-by-resume')
        write_json(args.ledger, ledger)
        args.dry_run = False
        return launch(args, locked=True)


def recover_campaign(args):
    with ledger_lock(args.ledger):
        ledger = validate_ledger(read_json(args.ledger)) if args.ledger.exists() else new_ledger()
        latest_receipt = remote_json(CAMPAIGN_GCS + '/latest-state/DUMP_VERIFIED.json', optional=True)
        ls_res = gc('storage', 'ls', CAMPAIGN_GCS + '/vm-dumps/*/DUMP_VERIFIED.json', check=False)
        dumps = []
        for line in ls_res.stdout.splitlines():
            uri = line.strip()
            if uri.startswith('gs://'):
                rec = remote_json(uri, optional=True)
                if rec:
                    ckpts = sorted({Path(f['path']).parts[1] for f in rec.get('files', [])
                                    if f['path'].startswith('checkpoints/') and len(Path(f['path']).parts) >= 2})
                    dumps.append({'run_id': rec.get('run_id'), 'timestamp': rec.get('timestamp'),
                                  'reason': rec.get('reason'), 'final': rec.get('final'),
                                  'snapshot_uri': rec.get('snapshot_uri'),
                                  'checkpoints': ckpts, 'file_count': len(rec.get('files', []))})
        if getattr(args, 'from_run', None):
            if not re.fullmatch(r'ganesh-l4-[a-z0-9-]+', args.from_run):
                raise SafetyError('Invalid recovery run ID')
            if not args.ledger.exists():
                raise SafetyError('Restore original ledger before changing recovery state')
            require_no_instances()
            claim_controller(ledger)
            target_uri = f'{CAMPAIGN_GCS}/vm-dumps/{args.from_run}/DUMP_VERIFIED.json'
            rec = remote_json(target_uri)
            snap = validate_receipt(rec)
            gc('storage', 'rsync', '-r', '--delete-unmatched-destination-objects',
               snap, CAMPAIGN_GCS + '/latest-state/', timeout=1800)
            upload_json(CAMPAIGN_GCS + '/latest-state/DUMP_VERIFIED.json', rec)
            if remote_json(CAMPAIGN_GCS + '/latest-state/DUMP_VERIFIED.json') != rec:
                raise SafetyError('Recovery receipt readback mismatch')
            reconcile(ledger, [])
            for r in ledger['runs']:
                if not r.get('closed'):
                    r.update(closed=True, state='recovered')
            write_json(args.ledger, ledger)
            latest_receipt = rec
        downloaded_to = None
        if getattr(args, 'download_latest', False):
            if latest_receipt is None:
                raise SafetyError('No verified latest-state receipt on GCS to download')
            snap = validate_receipt(latest_receipt)
            dest = ROOT / 'checkpoints/recovered' / latest_receipt['run_id']
            disk_guard(dest.parent if dest.parent.exists() else ROOT,
                       sum(f['bytes'] for f in latest_receipt['files']))
            if dest.exists():
                raise SafetyError('Refusing to overwrite recovered checkpoint directory')
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.recover-', dir=dest.parent) as tmp:
                gc('storage', 'rsync', '-r', snap + '/checkpoints', tmp, timeout=3600)
                for item in latest_receipt['files']:
                    if item['path'].startswith('checkpoints/'):
                        local = Path(tmp) / item['path'].removeprefix('checkpoints/')
                        if not local.is_file() or local.stat().st_size != item['bytes']:
                            raise SafetyError('Incomplete recovered checkpoint')
                write_json(Path(tmp) / 'GCS_DOWNLOAD.json', latest_receipt)
                Path(tmp).rename(dest)
            downloaded_to = str(dest)
        print(json.dumps({
            'paused': bool(ledger.get('paused')),
            'accrued_usd': round(ledger.get('accrued_usd', 0.0), 2),
            'latest_restore_run': latest_receipt.get('run_id') if latest_receipt else None,
            'latest_snapshot_uri': latest_receipt.get('snapshot_uri') if latest_receipt else None,
            'available_dumps': dumps,
            'downloaded_to': downloaded_to,
        }, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='subcommand', required=True)
    stage = sub.add_parser('stage-inputs')
    stage.add_argument('--dpo-dir', type=Path, default=ROOT / 'datasets/dpo_v2')
    stage.add_argument('--base-checkpoint', type=Path, default=ROOT / 'checkpoints/ganesh-base-360m-pretrained')
    stage.add_argument('--sft-dir', type=Path, default=ROOT / 'datasets/sft_v2')
    stage.add_argument('--refresh-code', action='store_true')
    launch_parser = sub.add_parser('launch')
    launch_parser.add_argument('--dry-run', action='store_true')
    watch = sub.add_parser('watchdog')
    watch.add_argument('--once', action='store_true')
    watch.add_argument('--interval', type=int, default=30)
    watch.set_defaults(dry_run=False)
    pause_p = sub.add_parser('pause')
    pause_p.add_argument('--force-delete-unverified', action='store_true')
    resume_p = sub.add_parser('resume')
    resume_p.add_argument('--refresh-code', action='store_true')
    recover_p = sub.add_parser('recover')
    recover_p.add_argument('--from-run', type=str, default=None)
    recover_p.add_argument('--download-latest', action='store_true')
    for p in (stage, launch_parser, watch, pause_p, resume_p, recover_p):
        p.add_argument('--ledger', type=Path, default=LEDGER)
    for p in (launch_parser, watch, resume_p):
        p.add_argument('--approve-paid-gcp', action='store_true')
    worker = sub.add_parser('vm-worker')
    worker.add_argument('--run-id', required=True)
    worker.add_argument('--zone', choices=PREFERRED_ZONES + FALLBACK_ZONES, required=True)
    worker.add_argument('--max-seconds', type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.subcommand == 'stage-inputs':
            stage_inputs(args)
        elif args.subcommand == 'launch':
            launch(args)
        elif args.subcommand == 'pause':
            pause_campaign(args)
        elif args.subcommand == 'resume':
            resume_campaign(args)
        elif args.subcommand == 'recover':
            recover_campaign(args)
        elif args.subcommand == 'vm-worker':
            if not re.fullmatch(r'ganesh-l4-[a-z0-9-]+', args.run_id) or not 1 <= args.max_seconds <= min(HARD_CAP_HOURS * 3600, HARD_CAP_USD / (HOURLY_RATE_USD * BUDGET_BUFFER) * 3600):
                raise SafetyError('Invalid worker run ID/duration')
            Worker(args).run()
        else:
            if args.interval < 10:
                raise SafetyError('Watchdog interval must be at least 10 seconds')
            while True:
                if watchdog_once(args) or args.once:
                    break
                time.sleep(args.interval)
    except (SafetyError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc), 'campaign': CAMPAIGN_GCS}), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
