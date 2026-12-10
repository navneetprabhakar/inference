"""Stage-2 8x NVIDIA L4 Spot (g2-standard-96) continual mid-training + SFT + DPO controller.

launch --dry-run is entirely local and read-only. Every real GCP command requires
explicit --approve-paid-gcp. launch starts a Spot VM in 6-hour rolling windows;
keep watchdog running for automatic Spot preemption recovery and 6-hour rollover.
Staged inputs are immutable. Milestones are separate campaigns initialized from
checkpoints/ganesh-base-360m-pretrained.

Reuses l4_campaign.py's tested journaling, controller ownership, conservative
spend accounting, two-slot verified GCS snapshots, and download_models pipeline
in an isolated module namespace without mutating Stage-1 state.
"""
from __future__ import annotations

import argparse
import ast
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import threading
import time

GPU_COUNT = 8
MACHINE_TYPE = 'g2-standard-96'
BOOT_DISK_GB = 250
# Live GCE us-central1 g2-standard-96 Spot (~$4.79/h) + 250GB pd-ssd (~$0.06/h).
HOURLY_RATE_USD = 4.85
BUDGET_BUFFER = 1.25
WINDOW_SECONDS = 21600
GLOBAL_MIDTRAIN_BATCH_TOKENS = GPU_COUNT * 2 * 4 * 4096  # 262,144 tokens/step
CLIMBMIX_GCS = 'gs://forge-ownbase-a100-20261110/ownbase-v2/corpus-inventory'
STAGE1_INPUTS_GCS = 'gs://forge-ownbase-a100-20261110/ganesh-base-l4-v1.1/inputs'
SERVICE_ACCOUNT = 'forge-ownbase-bench@executespecv1.iam.gserviceaccount.com'
ROOT = Path(__file__).resolve().parents[1]

MILESTONES = {
    '3b': dict(
        tokens=6_000 * GLOBAL_MIDTRAIN_BATCH_TOKENS,  # 1,572,864,000 tokens (5,000 plateau + 1,000 WSD cooldown)
        steps=6_000,
        decay_steps=1_000,
        warmup=200,
        climbmix_train_shards=52,  # ~2.34B ClimbMix tokens + ~1.26B local (35%) = ~3.60B blended pool
        HARD_CAP_USD=55.0,
        HARD_CAP_HOURS=11.5,
        final_models=(
            'ganesh-base-360m-pretrained-v2',
            'ganesh-base-360m-sft-v2',
            'ganesh-base-360m-instruct-v2',
        ),
    ),
    '10b': dict(
        tokens=10_000_000_000,
        steps=math.ceil(10_000_000_000 / GLOBAL_MIDTRAIN_BATCH_TOKENS),  # 38,147
        warmup=400,
        climbmix_train_shards=224,
        HARD_CAP_USD=175.0,
        HARD_CAP_HOURS=36.0,
        final_models=(
            'ganesh-base-360m-pretrained-v2-10b',
            'ganesh-base-360m-sft-v2-10b',
            'ganesh-base-360m-instruct-v2-10b',
        ),
    ),
}


def midtrain_spec(milestone: str) -> dict:
    m = MILESTONES[milestone]
    return dict(
        name='midtrain',
        max_steps=m['steps'],
        target_tokens=m['tokens'],
        learning_rate=1.5e-4,
        min_lr_ratio=0.1,
        warmup_steps=m['warmup'],
        schedule='wsd',
        decay_steps=m.get('decay_steps', math.ceil(m['steps'] * 0.15)),
        save_every=250,
        eval_every=200,
        eval_batches=16,
        rolling_keep=2,
    )


def stage_specs(work: Path, milestone: str) -> list[dict]:
    from ganesh_core.dpo import DPODataset
    from ganesh_core.tokenizer import GaneshTokenizer
    from ganesh_core.trainer import SFTConversationDataset

    tok = GaneshTokenizer()
    sft_rows = len(SFTConversationDataset(work / 'data/sft_v2/train.jsonl', tok, 4096))
    # 8 GPUs * batch_size=2 * grad_accum_steps=8 = 128 conversations/step (~1.5 epochs)
    sft_steps = max(200, math.ceil((1.5 * sft_rows) / 128))
    dpo_pairs = len(DPODataset(work / 'data/dpo_v2/train.jsonl', tok, 2048))
    dpo_steps = min(800, max(100, math.ceil(dpo_pairs / 16)))
    return [
        dict(name='probe', max_steps=20, save_every=20, eval_every=20, warmup_steps=5, rolling_keep=1),
        midtrain_spec(milestone),
        dict(
            name='sft',
            max_steps=sft_steps,
            learning_rate=3e-5,
            schedule='cosine',
            min_lr_ratio=0.1,
            warmup_steps=60,
            eval_every=250,
            save_every=250,
            rolling_keep=2,
        ),
        dict(
            name='dpo',
            max_steps=dpo_steps,
            seq_len=2048,
            batch_size=4,
            grad_accum_steps=4,
            learning_rate=2e-6,
            min_lr_ratio=0.1,
            warmup_steps=30,
            beta=0.1,
            anchor_weight=0.35,
            eval_every=200,
            save_every=200,
            rolling_keep=2,
        ),
    ]


def trainer_argv(spec: dict, work: Path, *, seconds: float, milestone: str = '3b', resume=None) -> list[str]:
    cfg = dict(spec)
    name = cfg.pop('name')
    finals = MILESTONES[milestone]['final_models']
    wall_mins = max(1.0, (seconds - 15.0) / 60.0)
    if name in ('probe', 'midtrain'):
        opts = dict(
            mode='pretrain',
            device='cuda',
            dtype='bf16',
            seq_len=4096,
            batch_size=2,
            grad_accum_steps=4,
            compile_model=False,
            gradient_checkpointing=False,
            data_dir=str(work / 'data/midtrain'),
            output_dir=str(work / 'artifacts/checkpoints' / name),
            stage_name=name,
            telemetry_file=str(work / 'artifacts/telemetry' / f'{name}.json'),
            max_wall_minutes=wall_mins,
        )
        opts.update(cfg)
        opts['resume_from' if resume else 'init_from'] = str(resume or work / 'data/base_model')
        prefix = [
            sys.executable, '-m', 'torch.distributed.run',
            '--standalone', f'--nproc_per_node={GPU_COUNT}',
            '-m', 'ganesh_core.trainer',
        ]
    elif name == 'sft':
        opts = dict(
            mode='sft',
            pack_sft=False,
            compile_model=False,
            gradient_checkpointing=True,
            device='cuda',
            dtype='bf16',
            seq_len=4096,
            batch_size=2,
            grad_accum_steps=8,
            data_dir=str(work / 'data/sft_v2'),
            output_dir=str(work / 'artifacts/checkpoints/sft'),
            stage_name='sft',
            telemetry_file=str(work / 'artifacts/telemetry/sft.json'),
            max_wall_minutes=wall_mins,
        )
        opts.update(cfg)
        opts['resume_from' if resume else 'init_from'] = str(
            resume or (work / 'artifacts/checkpoints' / finals[0])
        )
        prefix = [
            sys.executable, '-m', 'torch.distributed.run',
            '--standalone', f'--nproc_per_node={GPU_COUNT}',
            '-m', 'ganesh_core.trainer',
        ]
    elif name == 'dpo':
        opts = dict(
            device='cuda',
            dtype='bf16',
            seq_len=2048,
            batch_size=4,
            grad_accum_steps=4,
            gradient_checkpointing=True,
            data_dir=str(work / 'data/dpo_v2'),
            output_dir=str(work / 'artifacts/checkpoints/dpo'),
            stage_name='dpo',
            telemetry_file=str(work / 'artifacts/telemetry/dpo.json'),
            max_wall_minutes=wall_mins,
        )
        opts.update(cfg)
        opts['resume_from' if resume else 'init_from'] = str(
            resume or (work / 'artifacts/checkpoints' / finals[1])
        )
        prefix = [sys.executable, '-m', 'ganesh_core.dpo']
    else:
        raise ValueError(f'Unknown stage: {name}')

    argv = list(prefix)
    for key, value in opts.items():
        if value is False or value is None:
            continue
        argv.append('--' + key.replace('_', '-'))
        if value is not True:
            argv.append(str(value))
    return argv


def cost_report(milestone: str, l4_8x_tps: float = 104_000.0) -> None:
    if not math.isfinite(l4_8x_tps) or l4_8x_tps <= 0:
        raise ValueError('8x L4 throughput assumption must be positive and finite')
    m = MILESTONES[milestone]
    post_hours = 0.65  # ~18m 8x L4 SFT + ~20m single-GPU DPO + dumps
    print(f'Stage 2 ({milestone}): {m["steps"]:,} steps x {GLOBAL_MIDTRAIN_BATCH_TOKENS:,} tokens + SFT + Anchored DPO; WSD 15% cooldown')
    print('Device                   tok/s assumption      hours       days     USD/run    USD +25%')
    rows = (
        ('Local M4 Mac ($0)', 776.0, 0.0, 3.0),
        ('1x T4 Spot*', 8_000.0, 0.15, 2.5),
        ('1x L4 Spot*', 13_500.0, 0.28, 1.5),
        ('8x L4 Spot (g2-96)*', l4_8x_tps, HOURLY_RATE_USD, post_hours),
        ('1x A100 40GB Spot*', 48_000.0, 1.58, 0.9),
        ('4x A100 40GB Spot*', 185_000.0, 8.82, 0.4),
    )
    for name, tps, rate, extra_h in rows:
        hours = m['tokens'] / tps / 3600.0 + extra_h
        usd = hours * rate
        print(f'{name:<24}{tps:>13,.0f}{hours:>12.2f}{hours/24:>11.2f}{usd:>12.2f}{usd*BUDGET_BUFFER:>12.2f}')
    allowed = min(m['HARD_CAP_HOURS'], m['HARD_CAP_USD'] / (HOURLY_RATE_USD * BUDGET_BUFFER))
    print(f'Local M4 Mac: $0.00; exact midtrain seconds = {m["tokens"]}/776 = {m["tokens"]/776:.1f}s.')
    print(f'8x L4 Spot caps: ${m["HARD_CAP_USD"]:.2f} (+25% buffered), {m["HARD_CAP_HOURS"]:.1f}h max; unbuffered compute allowance {allowed:.2f}h.')
    print('Fallback: 16 verified g2-standard-96 zones across us-central1, us-east1, us-west1, us-east4, us-west4, europe-west4.')
    print('Rollback: alternating slot-a/slot-b verified GCS snapshots with SHA-256 receipts; original pretrained base untouched.')
    print(f'Rolling Spot window: {WINDOW_SECONDS}s (6h); keep watchdog running for automatic rollover and 0-VM termination.')


def runtime(milestone: str):
    """Return an isolated 8x L4 Stage-2 instance of the campaign recovery engine."""
    m = MILESTONES[milestone]
    spec = importlib.util.spec_from_file_location('_ganesh_stage2_8xl4_engine', ROOT / 'ganesh_core/l4_campaign.py')
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)
    e = engine
    e.MACHINE_TYPE = MACHINE_TYPE
    e.CAMPAIGN_GCS = e.BUCKET + '/ganesh-base-8xl4-stage2-' + milestone
    e.HARD_CAP_USD = m['HARD_CAP_USD']
    e.HARD_CAP_HOURS = m['HARD_CAP_HOURS']
    e.HOURLY_RATE_USD = HOURLY_RATE_USD
    e.WORK_DIR = Path('/var/tmp/ganesh_8xl4_stage2_' + milestone)
    e.LEDGER = ROOT / f'runs/l4_stage2_{milestone}_ledger.json'
    e.FINAL_MODELS = m['final_models']
    e.MAX_PREEMPTIONS = 32

    old_budget, old_startup, old_create = e.budget_seconds, e.startup_script, e.create_argv
    e.budget_seconds = lambda ledger: min(WINDOW_SECONDS, old_budget(ledger))

    def create_argv(run_id, zone, seconds, script):
        argv = old_create(run_id, zone, seconds, script)
        return [
            f'--boot-disk-size={BOOT_DISK_GB}GB' if x.startswith('--boot-disk-size=') else
            f'--machine-type={MACHINE_TYPE}' if x.startswith('--machine-type=') else x
            for x in argv
        ]
    e.create_argv = create_argv

    def startup(run_id, zone, seconds, code_hash):
        script = old_startup(run_id, zone, seconds, code_hash)
        script = script.replace('"gpu_count": 1', f'"gpu_count": {GPU_COUNT}')
        return script.replace(
            'ganesh_core.l4_campaign vm-worker',
            f'ganesh_core.l4_stage2_campaign vm-worker --milestone {milestone} --approve-paid-gcp',
        )
    e.startup_script = startup

    def blockers(root=ROOT):
        required = {
            'trainer': {
                'mode', 'init_from', 'resume_from', 'seq_len', 'schedule', 'decay_steps',
                'target_tokens', 'max_wall_minutes', 'gradient_checkpointing', 'pack_sft',
                'compile_model', 'batch_size', 'grad_accum_steps', 'learning_rate', 'min_lr_ratio',
            },
            'dpo': {
                'device', 'dtype', 'seq_len', 'batch_size', 'grad_accum_steps', 'learning_rate',
                'min_lr_ratio', 'warmup_steps', 'beta', 'anchor_weight', 'gradient_checkpointing',
                'eval_every', 'save_every', 'rolling_keep', 'init_from', 'resume_from',
                'data_dir', 'output_dir', 'max_steps', 'stage_name', 'telemetry_file', 'max_wall_minutes',
            },
        }
        issues = []
        for mod_name, req_fields in required.items():
            p = Path(root) / 'ganesh_core' / f'{mod_name}.py'
            if not p.is_file():
                issues.append(f'Missing ganesh_core.{mod_name}')
                continue
            tree = ast.parse(p.read_text())
            fields = {
                n.target.id for n in ast.walk(tree)
                if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
            }
            if req_fields - fields:
                issues.append(f'{mod_name} missing: ' + ', '.join(sorted(req_fields - fields)))
        return issues

    e.trainer_blockers = blockers
    e.trainer_argv = lambda sp, wk, *, seconds, resume=None: trainer_argv(
        sp, wk, seconds=seconds, milestone=milestone, resume=resume
    )
    e.stage_specs = lambda wk: stage_specs(wk, milestone)

    old_inventory, old_restore = e.file_inventory, e.restore_state

    def inventory(root):
        result = old_inventory(root)
        for item in result:
            item['sha256'] = e.sha256(Path(root) / item['path'])
        return result

    e.file_inventory = inventory

    def restore(work):
        old_restore(work)
        marker = work / 'artifacts/DUMP_VERIFIED.json'
        if marker.exists():
            for item in e.read_json(marker)['files']:
                if item['path'].startswith('telemetry/'):
                    continue
                if (not re.fullmatch('[0-9a-f]{64}', item.get('sha256', ''))
                        or e.sha256(work / 'artifacts' / item['path']) != item['sha256']):
                    raise e.SafetyError('Restored snapshot SHA256 mismatch: ' + item['path'])

    e.restore_state = restore
    e.download_inputs = lambda work: download_inputs(e, work)

    class Stage2Worker(e.Worker):
        def status(self):
            elapsed = time.monotonic() - self.started
            artifacts = self.work / 'artifacts'
            payload = dict(
                run_id=self.run_id,
                vm_name=self.run_id,
                zone=self.zone,
                timestamp=e.utc(),
                stage=self.stage,
                milestone=milestone,
                machine_type=MACHINE_TYPE,
                gpu_count=GPU_COUNT,
                elapsed_seconds=elapsed,
                elapsed_hours=elapsed / 3600,
                campaign_complete=self.complete,
                gcs_dump_verified=self.dump_verified,
                reason=self.reason,
                vm_status='COMPLETED' if self.complete else ('STOPPING' if self.stop.is_set() else 'RUNNING'),
            )
            for sname in ('probe', 'midtrain', 'sft', 'dpo'):
                payload[sname + '_complete'] = (artifacts / f'{sname}_complete.json').exists()
            probe_rec = artifacts / 'probe_complete.json'
            if probe_rec.is_file():
                payload['probe'] = e.read_json(probe_rec)
            telemetry = artifacts / 'telemetry' / f'{self.stage}.json'
            if telemetry.is_file():
                payload['trainer'] = e.read_json(telemetry)
            with self.status_lock:
                e.write_json(artifacts / 'telemetry/status.json', payload)
                e.upload_json(e.CAMPAIGN_GCS + '/telemetry/status.json', payload)

        def train(self, spec, resume=None):
            if self.stop.is_set():
                raise e.SafetyError('Worker stopping')
            remaining = self.max_seconds - (time.monotonic() - self.started) - e.DUMP_RESERVE_SECONDS
            if remaining <= 0:
                raise e.SafetyError('Insufficient budget time for training and final dump')
            argv = e.trainer_argv(spec, self.work, seconds=remaining, resume=resume)
            logs = self.work / 'artifacts/logs'
            logs.mkdir(parents=True, exist_ok=True)
            e.write_json(self.work / f'artifacts/manifests/{spec["name"]}-command.json', {'argv': argv})
            child_env = {
                k: v for k, v in {
                    **os.environ,
                    'PYTHONUNBUFFERED': '1',
                    'PYTORCH_CUDA_ALLOC_CONF': 'expandable_segments:True',
                    'NCCL_ASYNC_ERROR_HANDLING': '1',
                    'OMP_NUM_THREADS': '8',
                }.items()
                if k not in ('RANK', 'LOCAL_RANK', 'WORLD_SIZE', 'MASTER_ADDR', 'MASTER_PORT')
            }
            if spec['name'] == 'dpo':
                child_env['CUDA_VISIBLE_DEVICES'] = '0'
            with (logs / f'{spec["name"]}.log').open('a') as log:
                self.process = e.subprocess.Popen(
                    argv, stdout=log, stderr=e.subprocess.STDOUT, start_new_session=True, env=child_env
                )
                try:
                    while self.process.poll() is None:
                        if time.monotonic() - self.started >= self.max_seconds - e.DUMP_RESERVE_SECONDS:
                            self.request_stop()
                        if self.stop.wait(1):
                            raise e.SafetyError('Training interrupted')
                    if self.process.returncode:
                        raise e.SafetyError(f'Trainer exit {self.process.returncode}; inspect {log.name}')
                finally:
                    self.stop_child()
            p = e.latest_checkpoint(self.work / 'artifacts/checkpoints' / spec['name'], spec['max_steps'])
            if p is None or e.read_json(p / 'metadata.json')['step'] != spec['max_steps']:
                raise e.SafetyError('Trainer did not reach requested step; no completion receipt written')
            return p

        def run_stages(self):
            artifacts = self.work / 'artifacts'
            export_map = {
                'midtrain': e.FINAL_MODELS[0],
                'sft': e.FINAL_MODELS[1],
                'dpo': e.FINAL_MODELS[2],
            }
            for spec in e.stage_specs(self.work):
                name = spec['name']
                self.stage = name
                receipt = artifacts / f'{name}_complete.json'
                output = artifacts / 'checkpoints' / name
                if receipt.exists():
                    recorded = e.read_json(receipt)
                    rel = Path(recorded['checkpoint'])
                    if rel.is_absolute() or '..' in rel.parts or recorded.get('step') != spec['max_steps']:
                        raise e.SafetyError('Invalid stage completion receipt')
                    if recorded.get('stage') != name:
                        raise e.SafetyError('Stage receipt identity mismatch')
                    if not all((artifacts / rel / f).is_file() for f in e.BASE_FILES):
                        raise e.SafetyError('Completion receipt points to missing checkpoint')
                    if e.read_json(artifacts / rel / 'metadata.json').get('step') != spec['max_steps']:
                        raise e.SafetyError('Completed checkpoint step mismatch')
                    continue
                self.status()
                cp = e.latest_checkpoint(output, spec['max_steps'])
                if cp is None or e.read_json(cp / 'metadata.json')['step'] != spec['max_steps']:
                    cp = self.train(spec, cp)
                record = dict(stage=name, step=spec['max_steps'], timestamp=e.utc())
                if name == 'probe':
                    telemetry = e.read_json(artifacts / 'telemetry/probe.json')
                    tps = telemetry.get('tokens_per_sec', 0)
                    if not isinstance(tps, (int, float)) or not math.isfinite(tps) or tps <= 0:
                        raise e.SafetyError('Probe has no valid measured throughput')
                    record.update(
                        tokens_per_sec=tps,
                        usd_per_1b_tokens=round(1e9 / tps / 3600 * HOURLY_RATE_USD, 3),
                        estimated_3b_midtrain_hours=round(3e9 / tps / 3600, 3),
                        estimated_3b_midtrain_usd=round(3e9 / tps / 3600 * HOURLY_RATE_USD, 2),
                    )
                    # Remove transient probe trainer_state.pt after recording throughput to keep 3-min GCS dumps fast.
                    state_pt = cp / 'trainer_state.pt'
                    if state_pt.is_file():
                        state_pt.unlink()
                else:
                    alias = artifacts / 'checkpoints' / export_map[name]
                    with e.DUMP_LOCK:
                        if alias.exists():
                            if any(not (alias / f).is_file() or e.sha256(alias / f) != e.sha256(cp / f) for f in e.BASE_FILES):
                                raise e.SafetyError('Immutable final checkpoint conflict')
                        else:
                            e.disk_guard(alias, sum((cp / f).stat().st_size for f in e.BASE_FILES))
                            tmp = alias.with_name('.' + alias.name + '-' + e.uuid.uuid4().hex)
                            tmp.mkdir()
                            for f in e.BASE_FILES:
                                e.shutil.copy2(cp / f, tmp / f)
                            tmp.rename(alias)
                    # Prune finished stage's multi-GB optimizer checkpoints once weights-only export is sealed.
                    with e.DUMP_LOCK:
                        for step_dir in output.glob('step-*'):
                            for st_name in ('trainer_state.pt', 'dpo_state.pt'):
                                st = step_dir / st_name
                                if st.is_file():
                                    st.unlink()
                    cp = alias
                record['checkpoint'] = cp.relative_to(artifacts).as_posix()
                e.write_json(receipt, record)
                if not e.sync_full_dump_to_gcs(self.work, self.run_id, f'{name}-complete'):
                    raise e.SafetyError('Stage completion dump not verified')

        def run(self):
            e.COMMAND_STOP = self.cancel_commands
            self.work.mkdir(parents=True, exist_ok=True)
            handlers = {s: signal.signal(s, self.request_stop) for s in (signal.SIGTERM, signal.SIGINT)}
            threads, error, restored = [], None, False
            try:
                wheel_dir = self.work / 'code/vendor_wheels'
                if not wheel_dir.is_dir():
                    raise e.SafetyError('Offline vendor_wheels directory required')
                e.require_trainer()
                missing = [p for p in ('tiktoken', 'safetensors', 'numpy') if importlib.util.find_spec(p) is None]
                if missing:
                    offline_flags = ['--no-index', f'--find-links={wheel_dir}']
                    pip_res = e.command(
                        [sys.executable, '-m', 'pip', 'install', '--quiet', *offline_flags, *missing],
                        timeout=600, check=False,
                    )
                    if pip_res.returncode != 0:
                        e.command(
                            [sys.executable, '-m', 'pip', 'install', '--quiet', '--break-system-packages', *offline_flags, *missing],
                            timeout=600,
                        )
                gpus = e.command(
                    ['nvidia-smi', '--query-gpu=name,memory.total', '--format=csv,noheader,nounits']
                ).stdout.strip().splitlines()
                if len(gpus) != GPU_COUNT or any(
                    not re.search(r'\bL4\b', g) or not 22000 <= float(g.rsplit(',', 1)[1]) <= 25000
                    for g in gpus
                ):
                    raise e.SafetyError(f'Worker requires exactly {GPU_COUNT} NVIDIA L4 24GB GPUs; found {len(gpus)}')
                self.stage = 'staging'
                e.restore_state(self.work)
                restored = True
                e.write_json(
                    self.work / 'artifacts/telemetry/worker.json',
                    {'run_id': self.run_id, 'gpu_count': GPU_COUNT, 'machine_type': MACHINE_TYPE, 'started': e.utc()},
                )
                for target in (self.monitor, self.periodic_dump):
                    thread = threading.Thread(target=target, daemon=True)
                    thread.start()
                    threads.append(thread)
                e.download_inputs(self.work)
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
                e.COMMAND_STOP = None
                if (self.work / 'artifacts/logs').is_dir():
                    e.gc('storage', 'cp', '-r', str(self.work / 'artifacts/logs'),
                         f'{e.CAMPAIGN_GCS}/vm-dumps/{self.run_id}/', timeout=120, check=False)
                if restored:
                    self.dump_verified = e.sync_full_dump_to_gcs(self.work, self.run_id, self.reason, final=error is None)
                self.complete = error is None and self.dump_verified
                try:
                    self.status()
                except Exception as exc:
                    print(f'Final telemetry failed: {exc}', file=sys.stderr)
                for signum, handler in handlers.items():
                    signal.signal(signum, handler)
                if self.complete:
                    e.command(['sudo', 'poweroff'], timeout=30)
            if error is not None:
                raise error
            if not self.dump_verified:
                raise e.SafetyError('Final dump unverified: refusing guest poweroff')

    e.Worker = Stage2Worker
    return e


def validate_local_dataset(e, directory):
    directory = Path(directory)
    manifest = e.read_json(directory / 'manifest.json')
    listed = set()
    totals = {'train': 0, 'val': 0}
    for item in manifest['files']:
        rel = Path(item['path'])
        if rel.is_absolute() or '..' in rel.parts or len(rel.parts) != 2 or rel.parts[0] not in totals or rel.suffix != '.u16':
            raise e.SafetyError('Invalid dataset manifest path')
        path = directory / rel
        if path.is_symlink() or rel.as_posix() in listed or path.stat().st_size != item['tokens'] * 2 or e.sha256(path) != item['sha256']:
            raise e.SafetyError('Local dataset checksum/size mismatch')
        listed.add(rel.as_posix())
        totals[rel.parts[0]] += item['tokens']
    if listed != {p.relative_to(directory).as_posix() for p in directory.rglob('*.u16')}:
        raise e.SafetyError('Unlisted data shards')
    if any(totals[s] < 4097 or totals[s] != manifest['splits'][s]['tokens'] for s in totals):
        raise e.SafetyError('Dataset split counts mismatch')
    return manifest


def _list_climbmix_objects(e, max_train_shards: int) -> list[dict]:
    corpus = []
    for split, remote_split in (('train', 'train'), ('val', 'validation')):
        wildcard = f'{CLIMBMIX_GCS}/{remote_split}/**'
        raw = json.loads(e.gc('storage', 'objects', 'list', wildcard, '--format=json', timeout=300).stdout)
        items = []
        for obj in raw:
            name = str(obj.get('name', ''))
            bucket = str(obj.get('bucket', ''))
            if not name.endswith('.u16') or not bucket:
                continue
            uri = f'gs://{bucket}/{name}'
            size = int(obj.get('size', 0))
            md5 = obj.get('md5_hash') or obj.get('md5Hash')
            generation = str(obj.get('generation', ''))
            if not md5 or not generation.isdigit() or size < 8194 or size % 2:
                raise e.SafetyError(f'ClimbMix requires versioned, checksummed uint16 objects: {uri}')
            items.append(dict(uri=uri, generation=generation, bytes=size, md5=md5, split=split))
        items.sort(key=lambda x: x['uri'])
        if split == 'train':
            items = items[:max_train_shards]
        corpus.extend(items)
    if {x['split'] for x in corpus} != {'train', 'val'}:
        raise e.SafetyError('Missing ClimbMix train/validation shards')
    return corpus


def stage_inputs(e, args):
    local_manifest = validate_local_dataset(e, args.data_dir)
    if not (ROOT / 'vendor_wheels').is_dir():
        raise e.SafetyError('vendor_wheels required for offline bootstrap')
    for ds_dir in (args.sft_dir, args.dpo_dir):
        if not all((Path(ds_dir) / f).is_file() for f in ('train.jsonl', 'val.jsonl')):
            raise e.SafetyError(f'Missing train.jsonl/val.jsonl in {ds_dir}')
    for name in e.BASE_FILES:
        if not (args.base_checkpoint / name).is_file():
            raise e.SafetyError('Missing base checkpoint file: ' + name)

    m = MILESTONES[args.milestone]
    with e.ledger_lock(args.ledger):
        ledger = e.validate_ledger(e.read_json(args.ledger)) if args.ledger.exists() else e.new_ledger()
        e.require_no_instances()
        e.claim_controller(ledger)
        e.write_json(args.ledger, ledger)
        existing_manifest = e.remote_json(e.CAMPAIGN_GCS + '/inputs/inputs_manifest.json', optional=True)
        refresh = getattr(args, 'refresh_code', False)
        if existing_manifest and not refresh:
            raise e.SafetyError('Inputs already staged; pass --refresh-code or restore original ledger')
        if refresh and existing_manifest is None:
            raise e.SafetyError('Cannot --refresh-code before initial stage-inputs')

        if refresh:
            manifest = dict(existing_manifest)
            manifest['files'] = dict(manifest['files'])
            with tempfile.TemporaryDirectory(prefix='stage2-code-') as tmp:
                code = Path(tmp) / 'code.tar.gz'
                e.make_tar(code, [(ROOT / 'ganesh_core', 'ganesh_core'), (ROOT / 'tests', 'tests'), (ROOT / 'vendor_wheels', 'vendor_wheels')])
                manifest['files']['code.tar.gz'] = dict(bytes=code.stat().st_size, sha256=e.sha256(code))
                e.gc('storage', 'cp', str(code), e.CAMPAIGN_GCS + '/inputs/code.tar.gz', timeout=1800)
            manifest['trainer_sha256'] = e.sha256(ROOT / 'ganesh_core/trainer.py')
            manifest['dpo_sha256'] = e.sha256(ROOT / 'ganesh_core/dpo.py')
            e.upload_json(e.CAMPAIGN_GCS + '/inputs/inputs_manifest.json', manifest)
            if e.remote_json(e.CAMPAIGN_GCS + '/inputs/inputs_manifest.json') != manifest:
                raise e.SafetyError('Input manifest readback mismatch')
            ledger['inputs_manifest'] = manifest
            e.write_json(args.ledger, ledger)
            return

        corpus = _list_climbmix_objects(e, m['climbmix_train_shards'])
        stage1_manifest = e.remote_json(STAGE1_INPUTS_GCS + '/inputs_manifest.json', optional=True) or {}
        stage1_files = stage1_manifest.get('files', {}) if isinstance(stage1_manifest, dict) else {}

        manifest = dict(
            project=e.PROJECT,
            campaign=e.CAMPAIGN_GCS,
            milestone=args.milestone,
            files={},
            climbmix=corpus,
            local_mix_fraction=args.local_mix_fraction,
            local_manifest=local_manifest,
            trainer_sha256=e.sha256(ROOT / 'ganesh_core/trainer.py'),
            dpo_sha256=e.sha256(ROOT / 'ganesh_core/dpo.py'),
        )
        with tempfile.TemporaryDirectory(prefix='stage2-upload-') as tmp:
            tmp = Path(tmp)
            code = tmp / 'code.tar.gz'
            mid_tar = tmp / 'stage2_midtrain_local.tar.gz'
            sft_tar = tmp / 'sft_v2.tar.gz'
            dpo_tar = tmp / 'dpo_v2.tar.gz'
            e.make_tar(code, [(ROOT / 'ganesh_core', 'ganesh_core'), (ROOT / 'tests', 'tests'), (ROOT / 'vendor_wheels', 'vendor_wheels')])
            e.make_tar(mid_tar, [(args.data_dir, 'stage2_midtrain_local')])
            e.make_tar(sft_tar, [(args.sft_dir, 'sft_v2')])
            e.make_tar(dpo_tar, [(args.dpo_dir, 'dpo_v2')])
            inputs = [
                ('code.tar.gz', code),
                ('stage2_midtrain_local.tar.gz', mid_tar),
                ('sft_v2.tar.gz', sft_tar),
                ('dpo_v2.tar.gz', dpo_tar),
            ]
            inputs.extend(('base_model/' + name, args.base_checkpoint / name) for name in e.BASE_FILES)
            for name, path in inputs:
                spec = dict(bytes=path.stat().st_size, sha256=e.sha256(path))
                manifest['files'][name] = spec
                # Instant server-side GCS copy when identical SHA-256 + byte size already exists in Stage-1 inputs!
                if stage1_files.get(name) == spec:
                    e.gc('storage', 'cp', f'{STAGE1_INPUTS_GCS}/{name}', f'{e.CAMPAIGN_GCS}/inputs/{name}', timeout=600)
                else:
                    e.gc('storage', 'cp', str(path), f'{e.CAMPAIGN_GCS}/inputs/{name}', timeout=3600)

        e.upload_json(e.CAMPAIGN_GCS + '/inputs/inputs_manifest.json', manifest)
        if e.remote_json(e.CAMPAIGN_GCS + '/inputs/inputs_manifest.json') != manifest:
            raise e.SafetyError('Input manifest readback mismatch')
        ledger['inputs_manifest'] = manifest
        e.write_json(args.ledger, ledger)
        e.upload_json(
            e.CAMPAIGN_GCS + '/telemetry/status.json',
            {'stage': 'staged', 'milestone': args.milestone, 'gpu_count': GPU_COUNT, 'campaign_complete': False, 'gcs_dump_verified': False},
        )
        print(json.dumps({
            'staged': True,
            'campaign': e.CAMPAIGN_GCS,
            'climbmix_shards': len(corpus),
            'climbmix_train_tokens': sum(x['bytes'] // 2 for x in corpus if x['split'] == 'train'),
            'local_train_tokens': local_manifest['splits']['train']['tokens'],
            'trainer_blockers': e.trainer_blockers(),
        }, indent=2))


def download_inputs(e, work):
    manifest = e.remote_json(e.CAMPAIGN_GCS + '/inputs/inputs_manifest.json')
    e.write_json(work / 'artifacts/manifests/inputs_manifest.json', manifest)
    data = work / 'data'
    data.mkdir(parents=True, exist_ok=True)
    allowed_names = {
        'stage2_midtrain_local.tar.gz',
        'sft_v2.tar.gz',
        'dpo_v2.tar.gz',
        *('base_model/' + n for n in e.BASE_FILES),
    }
    for name, spec in manifest['files'].items():
        if name == 'code.tar.gz':
            continue
        if name not in allowed_names:
            raise e.SafetyError('Unexpected input file: ' + name)
        if name.endswith('.tar.gz'):
            stem = name[:-7]
            marker = data / stem / '.staged.json'
            if marker.is_file() and e.read_json(marker) == spec:
                continue
            target = data / name
            e.disk_guard(data, spec['bytes'] * 2)
            e.gc('storage', 'cp', f'{e.CAMPAIGN_GCS}/inputs/{name}', str(target), timeout=3600)
            if target.stat().st_size != spec['bytes'] or e.sha256(target) != spec['sha256']:
                raise e.SafetyError('Input checksum mismatch: ' + name)
            if (data / stem).exists():
                e.shutil.rmtree(data / stem)
            e.safe_extract(target, data)
            target.unlink()
            if stem in ('sft_v2', 'dpo_v2') and not all((data / stem / f).is_file() for f in ('train.jsonl', 'val.jsonl')):
                raise e.SafetyError('Dataset missing train.jsonl/val.jsonl: ' + stem)
            e.write_json(marker, spec)
        else:
            target = data / name
            if target.is_file() and target.stat().st_size == spec['bytes'] and e.sha256(target) == spec['sha256']:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            e.disk_guard(data, spec['bytes'])
            e.gc('storage', 'cp', f'{e.CAMPAIGN_GCS}/inputs/{name}', str(target), timeout=3600)
            if target.stat().st_size != spec['bytes'] or e.sha256(target) != spec['sha256']:
                raise e.SafetyError('Base checkpoint checksum mismatch: ' + name)

    local = data / 'stage2_midtrain_local'
    validate_local_dataset(e, local)

    combined = data / 'midtrain'
    if (combined / '.blend_ready.json').is_file():
        return
    if combined.exists():
        e.shutil.rmtree(combined)
    e.disk_guard(data, sum(x['bytes'] for x in manifest['climbmix']))
    for split in ('train', 'val'):
        (combined / split).mkdir(parents=True, exist_ok=True)

    def fetch_shard(indexed_item):
        index, item = indexed_item
        if (not item['uri'].startswith(CLIMBMIX_GCS + '/')
                or item['split'] not in ('train', 'val')
                or not str(item['generation']).isdigit()):
            raise e.SafetyError('Invalid ClimbMix source')
        target = combined / item['split'] / f'climbmix_{index:05d}.u16'
        e.gc('storage', 'cp', f'{item["uri"]}#{item["generation"]}', str(target), timeout=3600)
        md5 = hashlib.md5()
        with target.open('rb') as f:
            for block in iter(lambda: f.read(8 * 1024**2), b''):
                md5.update(block)
        if target.stat().st_size != item['bytes'] or base64.b64encode(md5.digest()).decode() != item['md5']:
            raise e.SafetyError('ClimbMix checksum mismatch: ' + item['uri'])
        return item['split'], item['bytes'] // 2

    climb_tokens = {'train': 0, 'val': 0}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for split, n_tok in pool.map(fetch_shard, enumerate(manifest['climbmix'])):
            climb_tokens[split] += n_tok

    mix = {}
    fraction = manifest['local_mix_fraction']
    if not 0 < fraction < 1:
        raise e.SafetyError('Invalid local blend fraction')
    for split in ('train', 'val'):
        paths = sorted((local / split).glob('*.u16'))
        local_tokens = sum(p.stat().st_size // 2 for p in paths)
        repeats = max(1, round(climb_tokens[split] * fraction / (1 - fraction) / local_tokens))
        for repeat in range(repeats):
            for index, path in enumerate(paths):
                target = combined / split / f'local_{repeat:05d}_{index:05d}.u16'
                e.os.link(path, target)
        mix[split] = dict(
            climbmix_tokens=climb_tokens[split],
            local_tokens=local_tokens * repeats,
            local_repeats=repeats,
            local_fraction=local_tokens * repeats / (climb_tokens[split] + local_tokens * repeats),
        )
    e.write_json(work / 'artifacts/manifests/corpus_mix.json', mix)
    e.write_json(combined / '.blend_ready.json', mix)


def self_test():
    import contextlib
    import io
    import shutil
    import subprocess
    import tarfile
    import unittest
    from unittest.mock import patch
    import numpy as np

    class CampaignTests(unittest.TestCase):
        def test_dry_run_never_spawns_process(self):
            with tempfile.TemporaryDirectory() as tmp:
                for milestone in MILESTONES:
                    tmp_ledger = str(Path(tmp) / f'{milestone}.json')
                    with patch('subprocess.Popen', side_effect=AssertionError('No subprocess allowed')), contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(main(['launch', '--dry-run', '--milestone', milestone, '--ledger', tmp_ledger]), 0)
                    text = out.getvalue()
                    self.assertIn('Local M4 Mac', text)
                    self.assertIn('1x T4', text)
                    self.assertIn('8x L4 Spot', text)
                    self.assertIn('21600s', text)
                    self.assertIn('25%', text)

        def test_unapproved_operations_never_spawn_process(self):
            with patch('subprocess.Popen', side_effect=AssertionError('No subprocess allowed')), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(['launch']), 1)
                self.assertEqual(main(['stage-inputs']), 1)
                self.assertEqual(main(['watchdog', '--once']), 1)

        def test_schedule_ddp_and_resume_arguments(self):
            for milestone, m in MILESTONES.items():
                spec = midtrain_spec(milestone)
                self.assertEqual(spec['max_steps'], math.ceil(m['tokens'] / GLOBAL_MIDTRAIN_BATCH_TOKENS))
                self.assertEqual(spec['decay_steps'], m.get('decay_steps', math.ceil(m['steps'] * 0.15)))
                args = trainer_argv(spec, Path('/tmp/work'), seconds=21000, milestone=milestone)
                self.assertIn('torch.distributed.run', args)
                self.assertIn(f'--nproc_per_node={GPU_COUNT}', args)
                self.assertEqual(args[args.index('--seq-len') + 1], '4096')
                self.assertEqual(args[args.index('--mode') + 1], 'pretrain')
                self.assertIn('--init-from', args)
                args_res = trainer_argv(spec, Path('/tmp/work'), seconds=21000, milestone=milestone, resume=Path('/tmp/cp'))
                self.assertIn('--resume-from', args_res)
                self.assertNotIn('--init-from', args_res)
                sft_args = trainer_argv(dict(name='sft', max_steps=1305), Path('/tmp/work'), seconds=21000, milestone=milestone)
                self.assertIn('torch.distributed.run', sft_args)
                self.assertIn('--gradient-checkpointing', sft_args)
                self.assertEqual(sft_args[sft_args.index('--init-from') + 1], f'/tmp/work/artifacts/checkpoints/{m["final_models"][0]}')
                dpo_args = trainer_argv(dict(name='dpo', max_steps=800), Path('/tmp/work'), seconds=21000, milestone=milestone)
                self.assertNotIn('torch.distributed.run', dpo_args)
                self.assertIn('ganesh_core.dpo', dpo_args)
                self.assertEqual(dpo_args[dpo_args.index('--init-from') + 1], f'/tmp/work/artifacts/checkpoints/{m["final_models"][1]}')

        def test_startup_shell_and_isolation(self):
            from ganesh_core import l4_campaign
            original = l4_campaign.CAMPAIGN_GCS
            for milestone in MILESTONES:
                e = runtime(milestone)
                self.assertEqual(e.trainer_blockers(), [])
                script = e.startup_script('ganesh-l4-test', 'us-central1-a', WINDOW_SECONDS, 'a' * 64)
                proc = subprocess.run(['bash', '-n'], input=script, text=True, capture_output=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn('ganesh_core.l4_stage2_campaign vm-worker', script)
                self.assertIn(f'"gpu_count": {GPU_COUNT}', script)
                self.assertIn('--milestone ' + milestone, script)
                args = e.create_argv('ganesh-l4-test', 'us-central1-a', WINDOW_SECONDS, '/tmp/startup.sh')
                for flag in (
                    '--no-address',
                    '--provisioning-model=SPOT',
                    '--max-run-duration=21600s',
                    '--service-account=' + SERVICE_ACCOUNT,
                    f'--machine-type={MACHINE_TYPE}',
                    f'--boot-disk-size={BOOT_DISK_GB}GB',
                ):
                    self.assertIn(flag, args)
                self.assertNotIn('--accelerator', ' '.join(args))
            self.assertEqual(l4_campaign.CAMPAIGN_GCS, original)

        def test_caps_and_conservative_accounting(self):
            for milestone in MILESTONES:
                e = runtime(milestone)
                ledger = e.new_ledger()
                self.assertEqual(e.budget_seconds(ledger), WINDOW_SECONDS)
                ledger['accrued_usd'] = e.HARD_CAP_USD / BUDGET_BUFFER - 0.01
                with self.assertRaises(e.SafetyError):
                    e.budget_seconds(ledger)
                ledger = e.new_ledger()
                ledger['accrued_hours'] = e.HARD_CAP_HOURS
                with self.assertRaises(e.SafetyError):
                    e.budget_seconds(ledger)
                ledger = e.new_ledger()
                ledger['runs'] = [dict(run_id='ganesh-l4-test', started_at=0, max_seconds=21600, accounted_seconds=0)]
                e.reconcile(ledger, [], now=90000)
                self.assertEqual(ledger['accrued_hours'], 6)
                self.assertAlmostEqual(ledger['accrued_usd'], 6 * HOURLY_RATE_USD)

        def test_mock_download_blend_and_checksum_failure(self):
            for corrupt in (False, True):
                e = runtime('3b')
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    local = root / 'source/stage2_midtrain_local'
                    local_manifest = {'files': [], 'splits': {}}
                    for split in ('train', 'val'):
                        (local / split).mkdir(parents=True)
                        path = local / split / (split + '_00000.u16')
                        np.asarray([32759] + [1] * 8192 + [32760], dtype='<u2').tofile(path)
                        local_manifest['files'].append(dict(
                            path=path.relative_to(local).as_posix(),
                            tokens=8194,
                            bytes=16388,
                            sha256=e.sha256(path),
                        ))
                        local_manifest['splits'][split] = {'tokens': 8194}
                    e.write_json(local / 'manifest.json', local_manifest)
                    mid_arch = root / 'mid.tar.gz'
                    with tarfile.open(mid_arch, 'w:gz') as tar:
                        tar.add(local, arcname='stage2_midtrain_local')
                    for ds_name in ('sft_v2', 'dpo_v2'):
                        ds_src = root / 'source' / ds_name
                        ds_src.mkdir(parents=True)
                        (ds_src / 'train.jsonl').write_text('{}\n')
                        (ds_src / 'val.jsonl').write_text('{}\n')
                        ds_arch = root / f'{ds_name}.tar.gz'
                        with tarfile.open(ds_arch, 'w:gz') as tar:
                            tar.add(ds_src, arcname=ds_name)
                    payload = (local / 'train/train_00000.u16').read_bytes()
                    manifest = {
                        'files': {
                            'stage2_midtrain_local.tar.gz': {'bytes': mid_arch.stat().st_size, 'sha256': e.sha256(mid_arch)},
                            'sft_v2.tar.gz': {'bytes': (root / 'sft_v2.tar.gz').stat().st_size, 'sha256': e.sha256(root / 'sft_v2.tar.gz')},
                            'dpo_v2.tar.gz': {'bytes': (root / 'dpo_v2.tar.gz').stat().st_size, 'sha256': e.sha256(root / 'dpo_v2.tar.gz')},
                        },
                        'local_mix_fraction': 0.35,
                        'climbmix': [],
                    }
                    for split in ('train', 'val'):
                        manifest['climbmix'].append(dict(
                            uri=CLIMBMIX_GCS + '/' + split + '/test.u16',
                            generation='123',
                            bytes=len(payload),
                            md5=base64.b64encode(hashlib.md5(payload).digest()).decode(),
                            split=split,
                        ))
                    work = root / 'work'

                    def transfer(*args, **kwargs):
                        self.assertEqual(args[:2], ('storage', 'cp'))
                        src_uri, dest = args[2], Path(args[3])
                        if src_uri.endswith('stage2_midtrain_local.tar.gz'):
                            shutil.copyfile(mid_arch, dest)
                        elif src_uri.endswith('sft_v2.tar.gz'):
                            shutil.copyfile(root / 'sft_v2.tar.gz', dest)
                        elif src_uri.endswith('dpo_v2.tar.gz'):
                            shutil.copyfile(root / 'dpo_v2.tar.gz', dest)
                        else:
                            dest.write_bytes(b'x' * len(payload) if corrupt else payload)

                    with patch.object(e, 'remote_json', return_value=manifest), patch.object(e, 'gc', side_effect=transfer):
                        if corrupt:
                            with self.assertRaisesRegex(e.SafetyError, 'ClimbMix checksum'):
                                e.download_inputs(work)
                        else:
                            e.download_inputs(work)
                            for split in ('train', 'val'):
                                paths = list((work / 'data/midtrain' / split).glob('*.u16'))
                                self.assertEqual(len(paths), 2)
                                original = work / 'data/stage2_midtrain_local' / split / (split + '_00000.u16')
                                linked = next(p for p in paths if p.name.startswith('local_'))
                                self.assertEqual(original.stat().st_ino, linked.stat().st_ino)
                            self.assertTrue((work / 'artifacts/manifests/corpus_mix.json').is_file())
                            self.assertTrue((work / 'data/sft_v2/train.jsonl').is_file())
                            self.assertTrue((work / 'data/dpo_v2/train.jsonl').is_file())

    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(CampaignTests))
    return 0 if result.wasSuccessful() else 1


def main(argv=None):
    if (sys.argv[1:] if argv is None else argv) == ['--self-test']:
        return self_test()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('stage-inputs', 'launch', 'watchdog', 'pause', 'resume', 'recover', 'vm-worker'):
        p = sub.add_parser(command)
        p.add_argument('--milestone', choices=MILESTONES, default='3b')
        p.add_argument('--approve-paid-gcp', action='store_true')
        p.add_argument('--ledger', type=Path)
        if command == 'launch':
            p.add_argument('--dry-run', action='store_true')
            p.add_argument('--l4-tokens-per-second', type=float, default=104_000.0)
        elif command == 'stage-inputs':
            p.add_argument('--data-dir', type=Path, default=ROOT / 'datasets/stage2_midtrain_local')
            p.add_argument('--sft-dir', type=Path, default=ROOT / 'datasets/sft_v2')
            p.add_argument('--dpo-dir', type=Path, default=ROOT / 'datasets/dpo_v2')
            p.add_argument('--base-checkpoint', type=Path, default=ROOT / 'checkpoints/ganesh-base-360m-pretrained')
            p.add_argument('--local-mix-fraction', type=float, default=0.35)
            p.add_argument('--refresh-code', action='store_true')
        elif command == 'watchdog':
            p.add_argument('--once', action='store_true')
            p.add_argument('--interval', type=int, default=45)
        elif command == 'pause':
            p.add_argument('--force-delete-unverified', action='store_true')
        elif command == 'resume':
            p.add_argument('--refresh-code', action='store_true')
        elif command == 'recover':
            p.add_argument('--from-run', type=str, default=None)
            p.add_argument('--download-latest', action='store_true')
        else:
            p.add_argument('--run-id', required=True)
            p.add_argument('--zone', required=True)
            p.add_argument('--max-seconds', required=True, type=int)
    args = parser.parse_args(argv)
    e = runtime(args.milestone)
    args.ledger = args.ledger or e.LEDGER
    try:
        if args.command == 'launch' and args.dry_run:
            cost_report(args.milestone, args.l4_tokens_per_second)
            e.launch(args)
            return 0
        if not args.approve_paid_gcp:
            raise e.SafetyError('Real operations require --approve-paid-gcp')
        args.dry_run = False
        if args.command == 'stage-inputs':
            if not 0 < args.local_mix_fraction < 1:
                raise e.SafetyError('local-mix-fraction must be between 0 and 1')
            stage_inputs(e, args)
        elif args.command == 'launch':
            e.launch(args)
        elif args.command == 'watchdog':
            if args.interval < 10:
                raise e.SafetyError('Watchdog interval must be >=10 seconds')
            while True:
                if e.watchdog_once(args) or args.once:
                    break
                time.sleep(args.interval)
        elif args.command == 'pause':
            e.pause_campaign(args)
        elif args.command == 'resume':
            if getattr(args, 'refresh_code', False):
                stage_inputs(e, argparse.Namespace(
                    milestone=args.milestone,
                    ledger=args.ledger,
                    data_dir=ROOT / 'datasets/stage2_midtrain_local',
                    sft_dir=ROOT / 'datasets/sft_v2',
                    dpo_dir=ROOT / 'datasets/dpo_v2',
                    base_checkpoint=ROOT / 'checkpoints/ganesh-base-360m-pretrained',
                    local_mix_fraction=0.35,
                    refresh_code=True,
                ))
                args.refresh_code = False
            e.resume_campaign(args)
        elif args.command == 'recover':
            e.recover_campaign(args)
        else:
            if (not re.fullmatch(r'ganesh-l4-[a-z0-9-]+', args.run_id)
                    or args.zone not in e.PREFERRED_ZONES + e.FALLBACK_ZONES
                    or not 360 < args.max_seconds <= WINDOW_SECONDS):
                raise e.SafetyError('Invalid worker identity, zone or duration')
            e.Worker(args).run()
    except (e.SafetyError, OSError, ValueError, e.subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
