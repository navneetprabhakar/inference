"""Read-only mission control. Run: python -m ganesh_core.dashboard.

Sources are JSON objects. Ledger values are defaults; GCS telemetry overrides
those, and local telemetry overrides GCS (including nested objects). Stages may
be flat flags (sft_complete) or records in stages (sft: {status, step, max_steps}).
No cloud resources are created, changed, or stopped by this module.
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_GCS = 'gs://forge-ownbase-a100-20261110/ganesh-base-clean-v1/telemetry/status.json'
PRETRAIN_TARGET = 10_030_000_000
TITLES = ['Spark of Random Init', '1B Token Apprentice', '3B Syntax Forger',
          '6B Context Weaver', '10B Foundation Titan', 'BODMAS & Textbook Sage',
          'Grandmaster of Chat & MCP']


def _merge(base, override):
    result = dict(base)
    for key, value in override.items():
        result[key] = (_merge(result[key], value)
                       if isinstance(result.get(key), dict) and isinstance(value, dict)
                       else value)
    return result


def _number(value, default=None):
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (ValueError, TypeError, OverflowError):
        return default


def _yes(value):
    return value is True or (isinstance(value, str) and value.lower() in
                             ('true', 'complete', 'completed', 'passed', 'verified', 'cleared'))


def _pct(value):
    return min(100.0, max(0.0, _number(value, 0)))


def compute_gamified_state(telemetry: dict, ledger: dict) -> dict:
    """Derive display state without I/O. Unknown metrics remain null.

    tokens_seen refers to pretraining unless pretrain_tokens_seen is supplied.
    Completion gates require explicit flags/status, never just step == max_steps.
    XP measures training progress; dump and benchmark are separate safety gates.
    """
    data = _merge(ledger, telemetry)
    stage = str(data.get('stage', data.get('mode', 'pretrain' if _number(data.get('tokens_seen'), 0) > 0 else 'staging'))).lower()
    stages = data.get('stages', {})
    stages = stages if isinstance(stages, dict) else {}

    def record(name):
        value = stages.get(name, data.get(name, {}))
        return value if isinstance(value, dict) else {}

    def complete(name):
        return (_yes(data.get(name + '_complete')) or _yes(record(name).get('status'))
                or _yes(record(name).get('complete'))
                or (stage == name and (_yes(data.get('status')) or _yes(data.get('complete')))))

    def progress(name):
        if complete(name):
            return 100.0
        rec = record(name)
        supplied = rec.get('progress_pct', data.get(name + '_progress_pct'))
        if supplied is not None:
            return _pct(supplied)
        step = _number(rec.get('step', data.get('step') if stage == name else 0), 0)
        maximum = _number(rec.get('max_steps', data.get('max_steps') if stage == name else 0), 0)
        return _pct(100 * step / maximum) if maximum > 0 else 0.0

    tokens = max(0, _number(data.get('pretrain_tokens_seen',
                        record('pretrain').get('tokens_seen', data.get('tokens_seen'))), 0))
    qualified = complete('stage_a') or _yes(data.get('qualification_complete'))
    pre_done = complete('pretrain') or tokens >= PRETRAIN_TARGET
    mid_done, sft_done = complete('midtrain'), complete('sft')
    verified = _yes(data.get('gcs_dump_verified'))
    benchmark = complete('benchmark') or _yes(data.get('local_benchmark_passed'))
    level = 1
    if stage not in ('staging', 'stage_a', 'qualification'):
        level = 1 + sum(tokens >= threshold for threshold in (1e9, 3e9, 6e9, 10e9))
    if stage == 'midtrain' or mid_done:
        level = 6
    if sft_done and verified:
        level = 7
    thresholds = [1e9, 3e9, 6e9, 10e9]
    remaining = max(0, int(thresholds[level - 1] - tokens)) if level <= 4 else None
    xp = (80 * (1 if pre_done else min(tokens / PRETRAIN_TARGET, 1))
          + .1 * progress('midtrain') + .1 * progress('sft'))
    speed = _number(data.get('tokens_per_sec', data.get('tokens_per_second')))
    speed = max(0, speed) if speed is not None else None
    loss = _number(data.get('current_loss', data.get('loss')))
    step, maximum = _number(data.get('step'), 0), _number(data.get('max_steps'), 0)
    eta = _number(data.get('eta_seconds'))
    if eta is None and stage == 'pretrain' and speed and tokens < PRETRAIN_TARGET:
        eta = (PRETRAIN_TARGET - tokens) / speed
    if eta is None and maximum > step:
        step_seconds = _number(data.get('seconds_per_step'))
        if step_seconds is not None:
            eta = (maximum - step) * max(0, step_seconds)
    eta_text = 'Awaiting telemetry'
    if eta is not None:
        minutes = math.ceil(max(0, eta) / 60)
        eta_text = f'{minutes // 60}h {minutes % 60:02d}m'
    history = []
    raw_history = data.get('history', [])
    for row in (raw_history[-2000:] if isinstance(raw_history, list) else []):
        if isinstance(row, dict) and _number(row.get('step')) is not None:
            history.append({key: _number(row.get(key, row.get('current_loss') if key == 'loss' else None))
                            for key in ('step', 'loss', 'val_loss', 'tokens_per_sec')})
    history.sort(key=lambda row: row['step'])
    elapsed = max(0, _number(data.get('elapsed_hours'), 0), _number(data.get('accrued_hours'), 0))
    spent = max(0, _number(data.get('spent_usd', data.get('cost_usd', data.get('accrued_usd'))), elapsed * 5.60))
    quests = []

    def quest(key, title, target, pct, cleared, active):
        quests.append(dict(id=key, title=title, target=target,
                           progress_pct=100.0 if cleared else _pct(pct),
                           status='CLEARED' if cleared else 'ACTIVE' if active else 'LOCKED'))

    quest('stage_a', 'Stage A: 4xA100 Spot Qualification & Resume Drill',
          'Qualification + successful resume drill', progress('stage_a'), qualified, True)
    for index, target in enumerate((1e9, 3e9, 6e9, PRETRAIN_TARGET), 1):
        label = ('1.0B', '3.0B', '6.0B', '10.03B')[index - 1]
        title = f'Milestone {index}: {label} ' + ('Foundation Complete' if index == 4 else 'ClimbMix Tokens')
        quest(f'milestone_{index}', title, int(target), tokens / target * 100,
              tokens >= target or pre_done, qualified and (index == 1 or quests[-1]['status'] == 'CLEARED'))
    quest('midtrain', 'Stage B2: 4K Context, OpenStax, BODMAS & Identity Mid-Training',
          '4K context curriculum complete', progress('midtrain'), mid_done, pre_done)
    quest('sft', 'Stage C: 53.5k Multi-Turn Chat, BODMAS & MCP Tool SFT (2 Epochs)',
          '53,500 conversations · 2 epochs', progress('sft'), sft_done, mid_done)
    quest('gcs_dump', 'Safety Gate: Full VM Data Dump Verified in GCS Before Shutdown',
          'Explicit GCS verification', 0, verified, sft_done)
    quest('benchmark', 'Final Trial: Local Mac MPS 6-Pillar Benchmark',
          'All six pillars passed', progress('benchmark'), benchmark, verified)
    badge_specs = [
        ('✦', 'First Spark', 'Random initialization journey begun', tokens > 0 or qualified),
        ('⚡', 'Spot Survivor', 'Qualification and resume drill cleared', qualified),
        ('◆', 'Billion Club', 'One billion pretraining tokens', tokens >= 1e9),
        ('⌘', 'Context Weaver', 'Six billion pretraining tokens', tokens >= 6e9),
        ('▲', 'Foundation Titan', '10.03B foundation complete', pre_done),
        ('∑', 'Textbook Sage', 'Mid-training curriculum complete', mid_done),
        ('☷', 'Chat & MCP Master', 'SFT complete and GCS dump verified', sft_done and verified),
        ('♜', 'Six-Pillar Champion', 'Local benchmark passed', benchmark),
    ]
    return {
        'model_hero': {'name': 'ganesh-base', 'creator': 'Navneet Prabhakar',
                       'params': '360.8M Dense (24L GQA SwiGLU)',
                       'origin': '100% Random Init · Zero Open Weights'},
        'level_info': {'level': level, 'title': TITLES[level - 1], 'overall_xp_pct': round(xp, 2),
                       'next_level_title': TITLES[level] if level < 7 else None,
                       'xp_to_next_tokens': remaining},
        'speed_and_metrics': {'tokens_per_sec': speed, 'tokens_per_hour': speed * 3600 if speed is not None else None,
            'approx_mfu_pct': speed * 6 * 360.8e6 / (max(_number(data.get('gpu_count'), 1), 1) * 312e12) * 100 if speed is not None else None,
            'current_loss': loss, 'val_loss': _number(data.get('val_loss')),
            'perplexity': math.exp(min(loss, 20)) if loss else None,
            'lr': _number(data.get('lr')), 'step': step, 'max_steps': maximum, 'stage': stage,
            'eta_formatted': eta_text, 'history': history},
        'budget_shield': {'spent_usd': spent, 'hard_cap_usd': 136.0, 'elapsed_hours': elapsed,
            'hard_cap_hours': 24.3, 'hourly_rate_usd': 5.60, 'vm_name': data.get('vm_name', 'Not reported'),
            'zone': data.get('zone', 'Not reported'), 'vm_status': data.get('vm_status', 'UNKNOWN'),
            'preemptions_used': max(0, int(_number(data.get('preemptions_used', data.get('preemptions')), 0))), 'max_preemptions': 3,
            'gcs_dump_status': 'VERIFIED' if verified else str(data.get('gcs_dump_status', 'NOT VERIFIED'))},
        'quests': quests,
        'badges': [dict(icon=icon, name=name, desc=desc, unlocked=bool(done)) for icon, name, desc, done in badge_specs],
    }


class StatusStore:
    def __init__(self, telemetry_file, ledger_file, gcs_uri):
        self.paths = {'local': telemetry_file, 'ledger': ledger_file}
        self.gcs_uri = gcs_uri
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.cache = {'gcs': {}, 'local': {}, 'ledger': {}}
        self.sources = {key: {'status': 'pending', 'last_success': None} for key in self.cache}

    def poll_once(self):
        updates = {}
        for source, path in self.paths.items():
            try:
                if not path:
                    updates[source] = (None, 'disabled')
                    continue
                value = json.loads(Path(path).read_text(encoding='utf-8'))
                if not isinstance(value, dict):
                    raise ValueError('Expected JSON object')
                updates[source] = (value, 'ok')
            except (OSError, ValueError):
                updates[source] = (None, 'unavailable')
        try:
            if self.gcs_uri:
                result = subprocess.run(['gcloud', 'storage', 'cat', self.gcs_uri],
                                        capture_output=True, text=True, timeout=8, check=True)
                value = json.loads(result.stdout)
                if not isinstance(value, dict):
                    raise ValueError('Expected JSON object')
                updates['gcs'] = (value, 'ok')
            else:
                updates['gcs'] = (None, 'disabled')
        except (OSError, ValueError, subprocess.SubprocessError):
            updates['gcs'] = (None, 'unavailable')
        with self.lock:
            for source, (value, status) in updates.items():
                self.sources[source]['status'] = status
                if value is not None:
                    self.cache[source] = value
                    self.sources[source]['last_success'] = datetime.now(timezone.utc).isoformat()

    def poll(self):
        while not self.stop.is_set():
            start = time.monotonic()
            self.poll_once()
            self.stop.wait(max(0, 12 - (time.monotonic() - start)))

    def snapshot(self):
        with self.lock:
            state = compute_gamified_state(_merge(self.cache['gcs'], self.cache['local']), self.cache['ledger'])
            state['sources'] = {key: dict(value) for key, value in self.sources.items()}
            return state


def make_handler(store):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            if path == '/api/status':
                body = json.dumps(store.snapshot(), allow_nan=False).encode('utf-8')
                content_type = 'application/json; charset=utf-8'
            elif path == '/':
                body = Path(__file__).with_suffix('.html').read_bytes()
                content_type = 'text/html; charset=utf-8'
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            if path == '/api/status':
                self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8787)
    parser.add_argument('--telemetry-file', default='runs/telemetry.json')
    parser.add_argument('--gcs-status-uri', default=DEFAULT_GCS, help='Empty string disables GCS polling')
    parser.add_argument('--ledger-file', default='runs/campaign_ledger.json')
    args = parser.parse_args()
    store = StatusStore(args.telemetry_file, args.ledger_file, args.gcs_status_uri)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(store))
    worker = threading.Thread(target=store.poll, name='telemetry-poller', daemon=True)
    worker.start()
    print(f'ganesh-base mission control: http://{args.host}:{server.server_port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        store.stop.set()
        server.server_close()
        worker.join(timeout=9)


if __name__ == '__main__':
    main()
