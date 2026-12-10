"""Decision-2 frugal 1x NVIDIA L4 Spot (g2-standard-4, ~$0.28/h) SFT v2.1 + calibrated DPO v2.1 controller.

Initializes from checkpoints/ganesh-base-360m-pretrained-v2 (reusing its 1.44 GB
safetensors on GCS via 1-second server-side copy), trains 900 steps (115,200 rows,
~1.0 epoch) of cleaned datasets/sft_v2_1 and 180 calibrated steps (2,880 pairs) of
datasets/dpo_v2_1, and exports:
  - checkpoints/ganesh-base-360m-sft-v2.1
  - checkpoints/ganesh-base-360m-instruct-v2.1
Modeled runtime ~1.45 hours (~$0.41 actual, $0.85 buffered hard cap).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
HOURLY_RATE_USD = 0.28
HARD_CAP_USD = 1.50
HARD_CAP_HOURS = 4.5
WINDOW_CAP_SECONDS = 8640


def runtime():
    spec = importlib.util.spec_from_file_location('_ganesh_v2_2_engine', ROOT / 'ganesh_core/l4_campaign.py')
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)
    e = engine
    e.CAMPAIGN_GCS = e.BUCKET + '/ganesh-base-l4-v2.2'
    e.LEDGER = ROOT / 'runs/l4_v2_2_ledger.json'
    e.WORK_DIR = Path('/var/tmp/ganesh_l4_v2_2_work')
    e.FINAL_MODELS = ('ganesh-base-360m-sft-v2.2', 'ganesh-base-360m-instruct-v2.2')
    e.HOURLY_RATE_USD = HOURLY_RATE_USD
    e.HARD_CAP_USD = HARD_CAP_USD
    e.HARD_CAP_HOURS = HARD_CAP_HOURS
    e.MAX_PREEMPTIONS = 8
    old_budget = e.budget_seconds
    e.budget_seconds = lambda ledger: min(WINDOW_CAP_SECONDS, old_budget(ledger))

    old_startup = e.startup_script

    def startup(run_id, zone, seconds, code_hash):
        script = old_startup(run_id, zone, seconds, code_hash)
        return script.replace('ganesh_core.l4_campaign vm-worker', 'ganesh_core.l4_v2_1_campaign vm-worker')

    e.startup_script = startup

    def stage_specs(work):
        from ganesh_core.dpo import DPODataset
        from ganesh_core.tokenizer import GaneshTokenizer
        from ganesh_core.trainer import SFTConversationDataset

        tok = GaneshTokenizer()
        raw = SFTConversationDataset(work / 'data/sft_v2/train.jsonl', tok, 4096)
        sft_steps = min(1050, max(200, math.ceil(len(raw) / 128)))
        pairs = len(DPODataset(work / 'data/dpo_v2/train.jsonl', tok, 2048))
        dpo_steps = min(200, max(60, math.ceil(pairs / 16)))
        return [
            dict(name='probe', max_steps=20, save_every=20, eval_every=20, warmup_steps=5),
            dict(
                name='sft',
                max_steps=sft_steps,
                learning_rate=2.8e-5,
                schedule='cosine',
                min_lr_ratio=0.1,
                warmup_steps=50,
                eval_every=180,
                save_every=150,
                rolling_keep=2,
            ),
            dict(
                name='dpo',
                max_steps=dpo_steps,
                seq_len=2048,
                batch_size=4,
                grad_accum_steps=4,
                learning_rate=1.8e-6,
                warmup_steps=20,
                beta=0.1,
                anchor_weight=0.40,
                eval_every=90,
                save_every=90,
                rolling_keep=2,
            ),
        ]

    e.stage_specs = stage_specs
    return e


def self_test() -> int:
    import contextlib
    import io
    import subprocess
    import tempfile
    import unittest
    from unittest.mock import patch

    class V21CampaignTests(unittest.TestCase):
        def test_isolation_and_dry_run(self):
            from ganesh_core import l4_campaign
            orig_gcs = l4_campaign.CAMPAIGN_GCS
            e = runtime()
            self.assertEqual(e.CAMPAIGN_GCS, 'gs://forge-ownbase-a100-20261110/ganesh-base-l4-v2.2')
            self.assertEqual(e.FINAL_MODELS, ('ganesh-base-360m-sft-v2.2', 'ganesh-base-360m-instruct-v2.2'))
            self.assertEqual(e.trainer_blockers(), [])
            script = e.startup_script('ganesh-l4-test', 'us-central1-a', 7200, 'a' * 64)
            proc = subprocess.run(['bash', '-n'], input=script, text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('ganesh_core.l4_v2_1_campaign vm-worker', script)
            with tempfile.TemporaryDirectory() as tmp:
                tmp_ledger = str(Path(tmp) / 'ledger.json')
                with patch('subprocess.Popen', side_effect=AssertionError('No subprocess in dry-run')), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(main(['launch', '--dry-run', '--ledger', tmp_ledger]), 0)
                self.assertIn('--machine-type=g2-standard-4', out.getvalue())
            self.assertEqual(l4_campaign.CAMPAIGN_GCS, orig_gcs)

    res = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(V21CampaignTests))
    return 0 if res.wasSuccessful() else 1


def main(argv=None) -> int:
    if (sys.argv[1:] if argv is None else argv) == ['--self-test']:
        return self_test()
    e = runtime()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='subcommand', required=True)

    stage = sub.add_parser('stage-inputs')
    stage.add_argument('--sft-dir', type=Path, default=ROOT / 'datasets/sft_v2_2')
    stage.add_argument('--dpo-dir', type=Path, default=ROOT / 'datasets/dpo_v2_2')
    stage.add_argument('--base-checkpoint', type=Path, default=ROOT / 'checkpoints/ganesh-base-360m-pretrained-v2')
    stage.add_argument('--refresh-code', action='store_true')

    launch_p = sub.add_parser('launch')
    launch_p.add_argument('--dry-run', action='store_true')

    watch = sub.add_parser('watchdog')
    watch.add_argument('--once', action='store_true')
    watch.add_argument('--interval', type=int, default=35)
    watch.set_defaults(dry_run=False)

    pause_p = sub.add_parser('pause')
    pause_p.add_argument('--force-delete-unverified', action='store_true')

    resume_p = sub.add_parser('resume')
    resume_p.add_argument('--refresh-code', action='store_true')

    recover_p = sub.add_parser('recover')
    recover_p.add_argument('--from-run', type=str, default=None)
    recover_p.add_argument('--download-latest', action='store_true')

    for p in (stage, launch_p, watch, pause_p, resume_p, recover_p):
        p.add_argument('--ledger', type=Path, default=e.LEDGER)
    for p in (launch_p, watch, resume_p):
        p.add_argument('--approve-paid-gcp', action='store_true')

    worker = sub.add_parser('vm-worker')
    worker.add_argument('--run-id', required=True)
    worker.add_argument('--zone', choices=e.PREFERRED_ZONES + e.FALLBACK_ZONES, required=True)
    worker.add_argument('--max-seconds', type=int, required=True)

    args = parser.parse_args(argv)
    try:
        if args.subcommand == 'stage-inputs':
            e.stage_inputs(args)
        elif args.subcommand == 'launch':
            e.launch(args)
        elif args.subcommand == 'pause':
            e.pause_campaign(args)
        elif args.subcommand == 'resume':
            e.resume_campaign(args)
        elif args.subcommand == 'recover':
            e.recover_campaign(args)
        elif args.subcommand == 'vm-worker':
            max_allowed = min(e.HARD_CAP_HOURS * 3600, e.HARD_CAP_USD / (e.HOURLY_RATE_USD * e.BUDGET_BUFFER) * 3600)
            if not re.fullmatch(r'ganesh-l4-[a-z0-9-]+', args.run_id) or not 1 <= args.max_seconds <= max_allowed:
                raise e.SafetyError('Invalid worker run ID/duration')
            e.Worker(args).run()
        else:
            if args.interval < 10:
                raise e.SafetyError('Watchdog interval must be >=10 seconds')
            while True:
                if e.watchdog_once(args) or args.once:
                    break
                time.sleep(args.interval)
    except (e.SafetyError, OSError, ValueError, e.subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
