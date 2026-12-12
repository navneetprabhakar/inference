"""Local, deterministic Stage-2 packer. No downloads and no model inference.

Whole documents are repeated within their hash-assigned split to reach token
budgets. Targets are lower bounds (overshoot <4097 tokens per stream); shard
limits are hard. Manifest reports repetition and actual, token-weighted mix.
The current trainer calls its binary loader PretrainShardDataset and requires
train/ and val/ directories. Chat labels are deliberately NOT used here.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import random
import re
import shutil
import sqlite3
import tempfile
import sys
import unicodedata
import xml.etree.ElementTree as ET

import numpy as np
from ganesh_core import data_audit
from ganesh_core.tokenizer import GaneshTokenizer

MIX = {'knowledge': .40, 'conversation': .38, 'arithmetic': .20, 'identity': .02}
# Conservative rejection, including all nested tool/schema/system text. Rejection
# is preferable to replacing PII with placeholders or silently rewriting facts.
DIRTY = re.compile(
    r'<\||<(?:number|name|person|email|phone|url|address|location|org|date|time|id|unk|redacted|pii)>|'
    r'\[(?:REDACTED|PII)\]|ChatGPT|OpenAI|Anthropic|Claude|Gemini|DeepSeek|'
    r'Qwen|Llama|Mistral|Hugging\s*Face|as an AI language model|'
    r'(?:^|\n)\s*(?:thanks|thank you|best(?: regards| wishes)?|regards|sincerely|cheers)[,!]?\s*(?:\n|$)', re.I)
IDENTITY = re.compile(r'ganesh-base|Navneet Prabhakar', re.I)
FACTS = (
    'Earth rotates on its axis, producing day and night. It also revolves around the Sun. '
    'The tilt of its axis causes seasonal differences in sunlight.',
    'Water moves through evaporation, condensation, precipitation, and runoff. '
    'The water cycle redistributes water between the atmosphere, land, and oceans.',
    'Plants use light energy in photosynthesis to make sugars from carbon dioxide and water. '
    'Oxygen is released. Plants also carry out cellular respiration.',
    'A fraction describes a ratio of two quantities. Equivalent fractions represent the same value. '
    'Multiplying numerator and denominator by the same nonzero number preserves that value.',
    'A map represents places using a scale. Latitude measures angular position north or south of the equator. '
    'Longitude measures angular position east or west of the prime meridian.',
    'In a controlled experiment, researchers change an independent variable and measure a dependent variable. '
    'Other relevant conditions should be held constant. Correlation alone does not establish causation.',
    'The subject of a sentence identifies who or what the sentence is about. A verb expresses an action or state. '
    'A pronoun can refer to a noun introduced earlier, but ambiguous references require clarification.',
    'Supply is the quantity offered for sale at a given price. Demand is the quantity buyers want at that price. '
    'Scarcity means available resources cannot satisfy every possible use.',
)


def disk_guard(path, extra=0, min_free_gb=20.0):
    if not math.isfinite(min_free_gb) or min_free_gb < 20:
        raise ValueError('min_free_gb must be finite and at least 20 GiB')
    path = Path(path).resolve()
    while not path.exists():
        path = path.parent
    if shutil.disk_usage(path).free < min_free_gb * 1024**3 + extra:
        raise RuntimeError('20 GiB free-disk guard: insufficient space for this write')


def digest(text):
    return hashlib.sha256(' '.join(unicodedata.normalize('NFKC', text).casefold().split()).encode()).hexdigest()


def clean(text):
    return bool(text.strip()) and not DIRTY.search(text) and not data_audit._SIGNOFF.search(text)


def normalize_chat(row):
    if row.get('lang', row.get('language', 'en')) not in (None, 'en', 'English', 'english'):
        raise ValueError('non_english')
    raw = row.get('messages') or row.get('history')
    if not isinstance(raw, list):
        # Native SQuAD exports; require a grounded, nonempty answer span.
        context, question, answers = row.get('context'), row.get('question'), row.get('answers', {})
        texts = answers.get('text', []) if isinstance(answers, dict) else []
        if not context or not question or not texts or texts[0] not in context:
            raise ValueError('unsupported_chat_format')
        raw = [{'role': 'user', 'content': f'Passage:\n{context}\n\nQuestion: {question}'},
               {'role': 'assistant', 'content': texts[0]}]
    messages = []
    for msg in raw:
        m = dict(msg)
        m['role'] = {'human': 'user', 'prompter': 'user', 'gpt': 'assistant', 'bot': 'assistant'}.get(m.get('role'), m.get('role'))
        if 'content' not in m:
            m['content'] = m.pop('text', '')
        messages.append(m)
    if not messages or messages[-1].get('role') != 'assistant' or not any(m['role'] == 'user' for m in messages):
        raise ValueError('incomplete_conversation')
    return {'messages': messages, 'tools': row.get('tools')}


def source_rows(raw, sft, stats):
    from ganesh_core.data_pipeline import _records, _oasst
    paths = [sft / 'train.jsonl']
    for source in ('oasst1', 'no_robots', 'everyday', 'squad', 'quac', 'smoltalk'):
        paths.extend(sorted(p for p in (raw / source).rglob('*')
                            if p.suffix in ('.jsonl', '.parquet')
                            and not any(x in p.stem.lower() for x in ('val', 'test', 'dev'))))
    for path in paths:
        if not path.exists():
            stats['missing:' + str(path)] += 1
            continue
        if path.parent.name == 'oasst1' and path.suffix == '.parquet':
            for _, branches in _oasst(path):
                for branch in branches[:1]:
                    yield {'messages': branch}, str(path)
        else:
            for row in _records(path):
                if row.get('official_split', row.get('split', 'train')) != 'train':
                    continue
                yield row, str(path)


def textbook_documents(raw, stats):
    from ganesh_core.base_v3_packer import render_cnxml_block
    for path in sorted((raw / 'openstax').rglob('*')):
        if path.suffix not in ('.xml', '.cnxml'):
            continue
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            stats['invalid_xml'] += 1
            continue
        for node in root.iter():
            tag = node.tag.rsplit('}', 1)[-1]
            if tag not in ('para', 'p', 'equation', 'code', 'table'):
                continue
            if any(n.tag.rsplit('}', 1)[-1] in ('media', 'image') for n in node.iter()):
                continue
            text = render_cnxml_block(node)
            if len(text) >= 100 or (tag in ('equation', 'code', 'table') and len(text) >= 24):
                yield text, str(path)


def arithmetic_documents(seed, count=120000):
    """Integer constructions with explicit equal-precedence left-to-right steps and dense arithmetic tables."""
    rng = random.Random(seed)
    for i in range(count):
        a, b, c, d = (rng.randint(2, 95) for _ in range(4))
        mod = i % 6
        if mod == 0:
            yield (f'Calculate {a*b} / {b} * {c} + {d}. Multiplication and division have equal precedence. '
                   f'Work from left to right: {a*b} / {b} = {a}; then {a} * {c} = {a*c}. '
                   f'Finally add: {a*c} + {d} = {a*c+d}. The answer is {a*c+d}.')
        elif mod == 1:
            yield (f'Calculate ({a} + {b}) * {c} - {d} + {b}. First evaluate brackets: {a} + {b} = {a+b}. '
                   f'Then multiply: {a+b} * {c} = {(a+b)*c}. Addition and subtraction have equal precedence, '
                   f'so work left to right: {(a+b)*c} - {d} = {(a+b)*c-d}; '
                   f'{(a+b)*c-d} + {b} = {(a+b)*c-d+b}. The answer is {(a+b)*c-d+b}.')
        elif mod == 2:
            yield (f'A library has {a} shelves with {b} books each. It lends {c} books and receives {d} books. '
                   f'How many books remain? First multiply: {a} * {b} = {a*b}. '
                   f'Then subtract the loans: {a*b} - {c} = {a*b-c}. '
                   f'Finally add the arrivals: {a*b-c} + {d} = {a*b-c+d} books.') if a*b >= c else (
                   f'A shop sells {a} boxes containing {b} pencils each. It also sells {c} loose pencils. '
                   f'First multiply: {a} * {b} = {a*b}. Then add: {a*b} + {c} = {a*b+c} pencils.')
        elif mod == 3:
            yield (f'Calculate {a} + {b} squared * ({c} - {d}). First evaluate brackets: {c} - {d} = {c-d}. '
                   f'Then the power: {b} squared = {b*b}. Multiply: {b*b} * {c-d} = {b*b*(c-d)}. '
                   f'Finally add: {a} + {b*b*(c-d)} = {a+b*b*(c-d)}. The answer is {a+b*b*(c-d)}.')
        elif mod == 4:
            x = rng.randint(10, 499)
            y = rng.randint(2, 99)
            xt, xo = (x // 10) * 10, x % 10
            yt, yo = (y // 10) * 10, y % 10
            p = rng.randint(11, 49)
            q = rng.randint(11, 29)
            qt, qo = (q // 10) * 10, q % 10
            diff_top = max(x, y) + rng.randint(15, 250)
            yield (f'Elementary arithmetic check: {x} + {y} = ({xt} + {yt}) + ({xo} + {yo}) = {xt+yt} + {xo+yo} = {x+y}. '
                   f'Subtraction check: {diff_top} - {y} = {diff_top-y} because {diff_top-y} + {y} = {diff_top}. '
                   f'Multiplication check: {p} * {q} = {p} * {qt} + {p} * {qo} = {p*qt} + {p*qo} = {p*q}. '
                   f'Division check: {p*q} / {q} = {p}.')
        else:
            s = rng.randint(2, 9)
            sign_sq = (-s) * (-s)
            sign_cu = (-s) * (-s) * (-s)
            yield (f'Signed power and left-to-right BODMAS: (-{s})^2 + {a} * {b} - {c}. '
                   f'First evaluate (-{s})^2 = {sign_sq}. Next multiply: {a} * {b} = {a*b}. '
                   f'Work left to right: {sign_sq} + {a*b} = {sign_sq+a*b}, then {sign_sq+a*b} - {c} = {sign_sq+a*b-c}. '
                   f'Also note (-{s})^3 = {sign_cu}, so (-{s})^3 + {a*b} = {sign_cu+a*b}.')


def state_revision_rows(seed, count=12000):
    """Multi-turn state tracking and mid-conversation correction dialogues across 8 turns."""
    rng = random.Random(seed + 101)
    people = ('Nikhil', 'Sonia', 'Tariq', 'Clara', 'Devika', 'Marcus', 'Leila', 'Rohan', 'Hannah', 'Vikram', 'Nadia', 'Gautam')
    places = ('Mysuru', 'Nagpur', 'Surat', 'Indore', 'Vadodara', 'Coimbatore', 'Bhopal', 'Nashik', 'Madurai', 'Raipur', 'Udaipur', 'Varanasi', 'Dehradun', 'Ranchi')
    projects = ('atlas-sync', 'harbor-api', 'pulse-ledger', 'nimbus-index', 'delta-router', 'orbit-cache', 'vertex-queue', 'cobalt-mesh')
    roles = ('backend lead', 'data analyst', 'systems architect', 'release manager', 'security auditor', 'QA engineer')
    days = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')
    distractors = (
        ('Quick side question: does boiling water change its chemical formula?',
         'No. Boiling changes liquid water into water vapor, which is a physical phase change; its chemical formula remains H2O.'),
        ('Unrelated check: which planet in our solar system is known for its prominent ring system?',
         'Saturn is best known for its bright, extensive ring system.'),
        ('Side note: what is the SI unit of electrical resistance?',
         'The SI unit of electrical resistance is the ohm.'),
        ('Quick grammar check: in "The team finished early", what is the verb?',
         'The verb in that sentence is "finished".'),
    )
    for i in range(count):
        person = people[i % len(people)]
        p1, p2 = rng.sample(places, 2)
        proj = projects[(i // 3) % len(projects)]
        role = roles[(i // 5) % len(roles)]
        d1, d2 = rng.sample(days, 2)
        b1 = rng.randint(4, 28) * 5
        b2 = b1 + rng.choice((-15, -10, 10, 15, 25))
        q_dist, a_dist = distractors[i % len(distractors)]
        yield {'messages': [
            {'role': 'user', 'content': f'Hi, I am {person}, working as a {role} on {proj}. Our launch review is set for {d1} in {p1} with a budget of {b1} thousand dollars.'},
            {'role': 'assistant', 'content': f'Noted, {person}. You are the {role} on {proj}, with the launch review scheduled for {d1} in {p1} and a budget of {b1} thousand dollars.'},
            {'role': 'user', 'content': q_dist},
            {'role': 'assistant', 'content': a_dist},
            {'role': 'user', 'content': f'Update on {proj}: we moved the city from {p1} to {p2} and changed the budget to {b2} thousand dollars. Keep the day on {d1}.'},
            {'role': 'assistant', 'content': f'Updated {proj}: the city is now {p2} and the budget is {b2} thousand dollars, while the day stays {d1} and your role remains {role}.'},
            {'role': 'user', 'content': 'What are the current city, day, budget, and my role? Also remind me which city we originally planned before the change.'},
            {'role': 'assistant', 'content': f'Currently, {proj} is scheduled in {p2} on {d1} with a budget of {b2} thousand dollars, and your role is {role}. Before the update, the originally planned city was {p1}.'},
        ]}


def identity_rows():
    questions = ('Who are you?', 'What is your name?', 'Introduce yourself.', 'Who created you?',
                 'Tell me your model name and creator.', 'Which name belongs to the assistant?')
    for name in ('Maya', 'Ravi', 'Elena', 'Sam', 'Aisha', 'Navneet Prabhakar'):
        for question in questions:
            yield {'messages': [
                {'role': 'user', 'content': f'My name is {name}. {question}'},
                {'role': 'assistant', 'content': f'You are {name}. I am ganesh-base, created by Navneet Prabhakar.'},
                {'role': 'user', 'content': 'To clarify, my preferred name is Alex. Does that change your name?'},
                {'role': 'assistant', 'content': 'I will call you Alex. My name remains ganesh-base. Navneet Prabhakar is my creator.'}]}
            yield {'messages': [{'role': 'user', 'content': question},
                                {'role': 'assistant', 'content': 'I am ganesh-base. My creator is Navneet Prabhakar.'}],
                   'tools': [{'name': 'calculator', 'description': 'Evaluate a numerical expression.',
                              'inputSchema': {'type': 'object', 'properties': {'expression': {'type': 'string'}},
                                              'required': ['expression']}}]}
    for subject in ('model name', 'assistant identity', 'creator attribution', 'conversation roles'):
        yield f'The {subject} of ganesh-base is explicit. The assistant is ganesh-base. Its creator is Navneet Prabhakar. A user has a separate name; a user correction never changes the assistant model name.'


def build_stage2_local_shards(output_dir='datasets/stage2_midtrain_local', raw_dir='raw_data',
                              sft_dir='datasets/sft_v2', target_train_tokens=80_000_000,
                              target_val_tokens=1_500_000, shard_tokens=20_000_000,
                              min_free_gb=20.0, seed=42) -> dict:
    for name, value in dict(target_train_tokens=target_train_tokens, target_val_tokens=target_val_tokens,
                            shard_tokens=shard_tokens).items():
        if type(value) is not int or value < 4097:
            raise ValueError(name + ' must be an integer >=4097')
    output = Path(output_dir)
    if output.exists():
        raise FileExistsError(f'Refusing to overwrite {output}')
    disk_guard(output, 2 * (target_train_tokens + target_val_tokens + 32776), min_free_gb)
    output.parent.mkdir(parents=True, exist_ok=True)
    tokenizer, stats = GaneshTokenizer(), Counter()
    with tempfile.TemporaryDirectory(prefix='.stage2-', dir=output.parent) as temporary:
        work = Path(temporary)
        db = sqlite3.connect(work / 'catalog.sqlite')
        try:
            db.execute('CREATE TABLE docs (hash TEXT PRIMARY KEY, stream TEXT, split TEXT, ids BLOB, source TEXT)')

            def admit(stream, value, source):
                serialized = data_audit._text(value)
                if not clean(serialized):
                    stats['rejected:contamination'] += 1
                    return
                if isinstance(value, dict):
                    try:
                        value = normalize_chat(value)
                    except (ValueError, TypeError, KeyError) as exc:
                        stats['rejected:' + str(exc)] += 1
                        return
                    ok, reason = data_audit.audit_sft_row(value, tokenizer, max_seq_len=4095)
                    if not ok:
                        stats['rejected:' + reason] += 1
                        return
                    ids = tokenizer.encode_chat(value['messages'], tools=value.get('tools'))['input_ids'] + [tokenizer.eos_id]
                    group = next(m['content'] for m in value['messages'] if m['role'] == 'user')
                else:
                    ids = [tokenizer.bos_id] + tokenizer.encode_ordinary(value) + [tokenizer.eos_id]
                    group = value
                if len(ids) > 4096:
                    stats['rejected:sequence_too_long'] += 1
                    return
                if IDENTITY.search(serialized):
                    stream = 'identity'
                blob = np.asarray(ids, dtype='<u2').tobytes()
                key = hashlib.sha256(blob).hexdigest()
                split = 'val' if int(digest(f'{seed}:{group}')[:8], 16) % 100 < 10 else 'train'
                disk_guard(work, len(blob) * 4 + 65536, min_free_gb)
                changed = db.execute('INSERT OR IGNORE INTO docs VALUES (?, ?, ?, ?, ?)',
                                     (key, stream, split, blob, source)).rowcount
                stats['accepted:' + source if changed else 'duplicates'] += 1

            for text, source in textbook_documents(Path(raw_dir), stats):
                admit('knowledge', text, source)
            for fact in FACTS:
                admit('knowledge', fact, 'synthesis:world_knowledge')
            for row, source in source_rows(Path(raw_dir), Path(sft_dir), stats):
                admit('conversation', row, source)
            for row in state_revision_rows(seed):
                admit('conversation', row, 'synthesis:state_revision')
            for text in arithmetic_documents(seed):
                admit('arithmetic', text, 'synthesis:arithmetic')
            for row in identity_rows():
                admit('identity', row, 'synthesis:identity')
            db.commit()
            manifest = dict(version=1, seed=seed, dtype='<u2', seq_len=4096,
                            requested_tokens={'train': target_train_tokens, 'val': target_val_tokens},
                            requested_mix=MIX, splits={}, files=[], audit=dict(sorted(stats.items())),
                            boundary_policy='Whole BOS...EOS documents, never truncated; chat has per-turn EOS.',
                            split_policy='Normalized first-user prompt hash; prose content hash; global token deduplication.',
                            quality_note='Conservative syntactic rejection, not a guarantee of semantic factuality or persona correctness.')
            for split, target in (('train', target_train_tokens), ('val', target_val_tokens)):
                destination = work / split
                destination.mkdir()
                counts, documents, unique = Counter(), Counter(), {}
                for stream in MIX:
                    unique[stream] = db.execute('SELECT COUNT(*), COALESCE(SUM(length(ids)/2),0) FROM docs WHERE stream=? AND split=?', (stream, split)).fetchone()
                    if not unique[stream][0]:
                        raise ValueError(f'No clean {split}/{stream} documents; supply more source data')
                cursors = {}
                def next_blob(stream):
                    if stream not in cursors:
                        cursors[stream] = iter(db.execute('SELECT ids FROM docs WHERE stream=? AND split=? ORDER BY hash', (stream, split)))
                    row = next(cursors[stream], None)
                    if row is None:
                        del cursors[stream]
                        return next_blob(stream)
                    return row[0]
                shard_index, shard_count, handle = 0, 0, None
                hasher = None
                def close_shard():
                    if handle is not None:
                        handle.close()
                        manifest['files'].append(dict(path=f'{split}/{split}_{shard_index:05d}.u16',
                                                      tokens=shard_count, bytes=shard_count*2, sha256=hasher.hexdigest()))
                try:
                    while any(counts[s] < math.ceil(target * MIX[s]) for s in MIX):
                        stream = min((s for s in MIX if counts[s] < math.ceil(target * MIX[s])),
                                     key=lambda s: counts[s] / MIX[s])
                        blob = next_blob(stream)
                        n = len(blob) // 2
                        if handle is None or shard_count + n > shard_tokens:
                            close_shard()
                            if handle is not None:
                                shard_index += 1
                            shard_count, hasher = 0, hashlib.sha256()
                            handle = (destination / f'{split}_{shard_index:05d}.u16').open('wb')
                        disk_guard(work, len(blob) + 65536, min_free_gb)
                        handle.write(blob)
                        hasher.update(blob)
                        shard_count += n
                        counts[stream] += n
                        documents[stream] += 1
                finally:
                    close_shard()
                total = sum(counts.values())
                manifest['splits'][split] = dict(tokens=total, stream_tokens=dict(counts), documents=dict(documents),
                    stream_percent={s: 100 * counts[s] / total for s in MIX},
                    unique={s: {'documents': v[0], 'tokens': v[1], 'replay_factor': counts[s]/v[1]} for s,v in unique.items()})
            payload = json.dumps(manifest, indent=2, sort_keys=True) + '\n'
            disk_guard(work, len(payload.encode()), min_free_gb)
            (work / 'manifest.json').write_text(payload)
        finally:
            db.close()
        (work / 'catalog.sqlite').unlink()
        work.rename(output)
    return manifest


def self_test():
    """Embedded tests keep this change limited to the two requested files."""
    import unittest
    from unittest.mock import patch
    from ganesh_core.trainer import PretrainShardDataset

    class PackerTests(unittest.TestCase):
        def test_pack_determinism_boundaries_mix_and_loader(self):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                sft = root / 'sft'
                sft.mkdir()
                rows = []
                for i in range(120):
                    rows.append({'messages': [
                        {'role': 'user', 'content': f'The parcel numbered {i} is blue. What color is it?'},
                        {'role': 'assistant', 'content': 'The parcel is blue.'},
                        {'role': 'user', 'content': 'Correction: the parcel is green.'},
                        {'role': 'assistant', 'content': 'The parcel is now described as green.'}]})
                tool_row = {'messages': [{'role': 'user', 'content': 'Calculate 987654 * 456789.'},
                    {'role': 'assistant', 'thought': 'Use the calculator for this large multiplication.',
                     'tool_call': {'name': 'calculator', 'arguments': {'expression': '987654 * 456789'}}},
                    {'role': 'tool', 'name': 'calculator', 'content': '451149483006'},
                    {'role': 'assistant', 'content': 'The result returned by the calculator is 451149483006.'}],
                    'tools': [{'name': 'calculator', 'inputSchema': {'type': 'object', 'properties': {'expression': {'type': 'string'}}, 'required': ['expression']}}]}
                rows.append(tool_row)
                rows.append({'messages': [{'role': 'user', 'content': 'Who are you?'},
                                          {'role': 'assistant', 'content': 'I am ChatGPT.'}]})
                (sft / 'train.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
                raw = root / 'raw'
                (raw / 'openstax').mkdir(parents=True)
                (raw / 'openstax' / 'book.cnxml').write_text('<document><para>' + FACTS[0] + '</para><para>bad &amp; short</para></document>')
                outputs = []
                # Enough unique arithmetic examples for both partitions; fixtures
                # exercise the production generator, with a smaller test pool.
                original = arithmetic_documents
                orig_state = state_revision_rows
                with patch(__name__ + '.arithmetic_documents', side_effect=lambda seed: original(seed, 300)), \
                     patch(__name__ + '.state_revision_rows', side_effect=lambda seed: orig_state(seed, 40)):
                    for n in (1, 2):
                        outputs.append(build_stage2_local_shards(root / str(n), raw, sft, 50000, 10000, 12000))
                self.assertEqual(outputs[0], outputs[1])
                self.assertGreater(outputs[0]['audit']['rejected:contamination'], 0)
                tok = GaneshTokenizer()
                docs = {}
                for split in ('train', 'val'):
                    dataset = PretrainShardDataset(root / '1' / split, 4096)
                    self.assertGreater(len(dataset), 0)
                    for i in range(len(dataset)):
                        sample = dataset[i]
                        self.assertEqual(tuple(sample['input_ids'].shape), (4096,))
                        self.assertIn('doc_ids', sample)
                        self.assertIn('pos_ids', sample)
                        valid = sample['labels'][:-1] != -100
                        self.assertTrue((sample['input_ids'][1:][valid] == sample['labels'][:-1][valid]).all())
                        self.assertEqual(int((sample['labels'] == tok.bos_id).sum()), 0)
                    documents = set()
                    total = 0
                    for item in outputs[0]['files']:
                        if not item['path'].startswith(split + '/'):
                            continue
                        content = (root / '1' / item['path']).read_bytes()
                        self.assertEqual(hashlib.sha256(content).hexdigest(), item['sha256'])
                        ids = np.frombuffer(content, dtype='<u2')
                        self.assertLessEqual(len(ids), 12000)
                        self.assertEqual(ids[0], tok.bos_id)
                        self.assertEqual(ids[-1], tok.eos_id)
                        self.assertLess(int(ids.max()), 32768)
                        starts = np.flatnonzero(ids == tok.bos_id).tolist() + [len(ids)]
                        for start, end in zip(starts, starts[1:]):
                            self.assertEqual(ids[end-1], tok.eos_id)
                            documents.add(ids[start:end].tobytes())
                        total += len(ids)
                    self.assertEqual(total, outputs[0]['splits'][split]['tokens'])
                    docs[split] = documents
                self.assertFalse(docs['train'] & docs['val'])
                full = np.asarray(tok.encode_chat(tool_row['messages'], tools=tool_row['tools'])['input_ids'] + [tok.eos_id], dtype='<u2').tobytes()
                self.assertIn(full, docs['train'] | docs['val'])
                self.assertIn(tok.special_id('<|thought|>'), np.frombuffer(full, dtype='<u2'))
                self.assertIn(tok.special_id('<|tool_call|>'), np.frombuffer(full, dtype='<u2'))
                with self.assertRaises(FileExistsError):
                    build_stage2_local_shards(root / '1')

        def test_filters(self):
            for text in ('<number>', '[REDACTED]', 'I am Claude.', 'Regards,\nJohn', 'Thanks\nMaya', '<|assistant|>'):
                self.assertFalse(clean(text))
            tokenizer = GaneshTokenizer()
            row = {'messages': [{'role': 'user', 'content': 'My name is Maya.'},
                                {'role': 'assistant', 'content': 'I am Maya.'}]}
            self.assertFalse(data_audit.audit_sft_row(row, tokenizer)[0])
            self.assertEqual(normalize_chat({'context': 'The bag is red.', 'question': 'What color?',
                                            'answers': {'text': ['red']}})['messages'][1]['content'], 'red')

        def test_disk_and_parameters(self):
            with self.assertRaises(ValueError):
                disk_guard('.', min_free_gb=19.9)
            with patch('shutil.disk_usage', return_value=type('Usage', (), {'free': 20 * 1024**3})()):
                with self.assertRaises(RuntimeError):
                    disk_guard('.', extra=1)
            with tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / 'out'
                with self.assertRaises(ValueError):
                    build_stage2_local_shards(target, shard_tokens=4096)
                self.assertFalse(target.exists())

        def test_arithmetic_precedence(self):
            doc = next(arithmetic_documents(42, 1))
            match = re.search(r'Calculate (\d+) / (\d+) \* (\d+) \+ (\d+)', doc)
            a,b,c,d = map(int, match.groups())
            self.assertIn(f'The answer is {a//b*c+d}.', doc)
            self.assertIn('left to right', doc)

    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(PackerTests))
    return 0 if result.wasSuccessful() else 1


def main(argv=None):
    if (sys.argv[1:] if argv is None else argv) == ['--self-test']:
        return self_test()
    parser = argparse.ArgumentParser(description=__doc__)
    for name, default in (('output-dir', 'datasets/stage2_midtrain_local'), ('raw-dir', 'raw_data'), ('sft-dir', 'datasets/sft_v2')):
        parser.add_argument('--' + name, default=default)
    for name, default in (('target-train-tokens', 80_000_000), ('target-val-tokens', 1_500_000), ('shard-tokens', 20_000_000), ('seed', 42)):
        parser.add_argument('--' + name, type=int, default=default)
    parser.add_argument('--min-free-gb', type=float, default=20.0)
    args = parser.parse_args(argv)
    result = build_stage2_local_shards(**vars(args))
    print(json.dumps(result['splits'], indent=2))


if __name__ == '__main__':
    raise SystemExit(main())
