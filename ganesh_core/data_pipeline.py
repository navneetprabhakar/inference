"""Streaming local data builders. No downloads, model weights, or paid services.

JSONL datasets contain tokenizer-ready source/tools/messages records. Public
sources without language metadata use a conservative English lexical filter;
this is a heuristic, not a language identification model. Related public rows
are assigned by a stable group hash to prevent train/validation leakage.
"""
from __future__ import annotations

import argparse
from array import array
from collections import Counter, defaultdict
import hashlib
from itertools import islice
import json
from pathlib import Path
import random
import re
import shutil
import sys
import unicodedata
import xml.etree.ElementTree as ET

from ganesh_core.bodmas import (CALCULATE_SCHEMA, generate_bodmas_sft_examples,
                               generate_bodmas_textbook_docs, solve_bodmas_steps)
from ganesh_core.builtin_mcp_server import TOOLS as BUILTIN_MCP_TOOLS
from ganesh_core.identity_curriculum import (generate_identity_pretrain_docs,
                                             generate_identity_sft_examples)
from ganesh_core.tokenizer import GaneshTokenizer

_MIN_FREE = 20 * 1024**3


def _space(path: Path, pending: int = 0):
    if shutil.disk_usage(path).free - pending < _MIN_FREE:
        raise OSError('Refusing to reduce free disk space below 20 GiB')


def _digest(text: str) -> str:
    normalized = ' '.join(unicodedata.normalize('NFKC', text).casefold().split())
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()


def _split(key: str, ratio: float, seed: int) -> str:
    h = hashlib.sha256(f'{seed}:{key}'.encode()).digest()
    return 'val' if int.from_bytes(h[:8], 'big') / 2**64 < ratio else 'train'


def _validate(ratio, **counts):
    if not 0 <= ratio < 1:
        raise ValueError('val_ratio must be in [0, 1)')
    if any(not isinstance(n, int) or n < 0 for n in counts.values()):
        raise ValueError('Limits must be nonnegative integers')


def _records(path: Path):
    if not path.exists():
        return
    if path.suffix == '.parquet':
        import pyarrow.parquet as pq
        for batch in pq.ParquetFile(path).iter_batches(batch_size=256):
            yield from batch.to_pylist()
    elif path.suffix == '.jsonl':
        with path.open(encoding='utf-8') as f:
            for line in f:
                if line.strip():
                    yield json.loads(line)


def extract_openstax_texts(openstax_dir):
    """Yield substantive CNXML paragraphs in stable path order, preserving tails."""
    for path in sorted(Path(openstax_dir).rglob('*.cnxml')):
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            continue
        for paragraph in root.iter():
            if paragraph.tag.rsplit('}', 1)[-1] != 'para':
                continue
            text = ' '.join(''.join(paragraph.itertext()).split())
            if len(text) >= 200:
                yield text


class _Shards:
    def __init__(self, directory, size):
        self.directory, self.size = directory, size
        directory.mkdir(parents=True, exist_ok=True)
        self.file = None
        self.entries = []

    def write(self, tokens):
        offset = 0
        while offset < len(tokens):
            if self.file is None:
                path = self.directory / f'shard_{len(self.entries):04d}.u16'
                self.file = path.open('xb')
                self.entries.append({'path': f'{self.directory.name}/{path.name}', 'tokens': 0})
            entry = self.entries[-1]
            count = min(self.size - entry['tokens'], len(tokens) - offset)
            buf = array('H', tokens[offset:offset + count])
            if buf.itemsize != 2:
                raise RuntimeError('uint16 storage is not supported on this platform')
            if sys.byteorder != 'little':
                buf.byteswap()
            _space(self.directory, len(buf) * 2)
            self.file.write(buf.tobytes())
            entry['tokens'] += count
            offset += count
            if entry['tokens'] == self.size:
                self.close()

    def close(self):
        if self.file:
            self.file.close()
            self.file = None


def build_pretrain_shards(raw_dir, output_dir, *, max_climbmix_docs=50000,
                          max_openstax_docs=20000, bodmas_docs=5000, identity_docs=1500,
                          shard_size_tokens=10_000_000, val_ratio=0.02, seed=42):
    _validate(val_ratio, max_climbmix_docs=max_climbmix_docs,
              max_openstax_docs=max_openstax_docs, bodmas_docs=bodmas_docs, identity_docs=identity_docs)
    if not isinstance(shard_size_tokens, int) or shard_size_tokens < 1:
        raise ValueError('shard_size_tokens must be a positive integer')
    raw, out = Path(raw_dir), Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    if (out / 'manifest.json').exists() or any(out.glob('*/shard_*.u16')):
        raise FileExistsError('Pretraining output already exists; use an empty output directory')
    _space(out)
    tokenizer = GaneshTokenizer()
    writers = {s: _Shards(out / s, shard_size_tokens) for s in ('train', 'val')}
    seen, counts, source_counts = set(), Counter(), Counter()

    def documents():
        climb = (r['text'] for p in sorted((raw / 'climbmix').glob('*.parquet'))
                 for r in _records(p) if isinstance(r.get('text'), str))
        for t in islice(climb, max_climbmix_docs): yield 'climbmix', t
        for t in islice(extract_openstax_texts(raw / 'openstax'), max_openstax_docs): yield 'openstax', t
        for t in generate_bodmas_textbook_docs(bodmas_docs, seed): yield 'bodmas', t
        for t in generate_identity_pretrain_docs(identity_docs, seed=seed): yield 'identity', t

    try:
        for source, text in documents():
            text = text.strip()
            key = _digest(text)
            if not text or key in seen:
                continue
            seen.add(key)
            split = _split(key, val_ratio, seed)
            ids = [tokenizer.bos_id] + tokenizer.encode_ordinary(text)
            writers[split].write(ids)
            counts[split] += 1
            source_counts[source] += 1
    finally:
        for w in writers.values(): w.close()
    manifest = {'format': 'uint16', 'byte_order': 'little', 'bos_id': tokenizer.bos_id,
                'seed': seed, 'val_ratio': val_ratio, 'sources': dict(source_counts),
                'splits': {s: {'documents': counts[s], 'tokens': sum(e['tokens'] for e in w.entries),
                               'shards': w.entries} for s, w in writers.items()}}
    manifest['total_tokens'] = sum(s['tokens'] for s in manifest['splits'].values())
    with (out / 'manifest.json').open('x', encoding='utf-8') as f:
        json.dump(manifest, f, indent=2)
    return manifest


_SIGNOFF = re.compile(r'\b(?:best\s+regards|kind\s+regards|warm\s+regards|sincerely)\s*[,!]|\b(?:thanks|thank you|cheers)\s*,\s*[A-Z][a-z]+', re.I)
_NAME = re.compile(r'\b(?:my name is|call me)\s+([A-Za-z][A-Za-z\'-]*)', re.I)
_ENGLISH = set('the a an is are was were i you your my we it this that to of in for and or can do does please what how why who where when with have has would could thanks hello hi yes no'.split())


def _clean_chat(record, tokenizer):
    if record.get('lang', record.get('language', 'en')) not in (None, 'en', 'English', 'english'):
        return None
    raw = record.get('messages') or record.get('history')
    if not isinstance(raw, list):
        return None
    messages = []
    names = {name.lower() for msg in raw if msg.get('role') in ('user', 'human', 'prompter')
             for name in _NAME.findall(str(msg.get('content', msg.get('text', ''))))}
    for msg in raw:
        role = {'human': 'user', 'prompter': 'user', 'gpt': 'assistant', 'bot': 'assistant'}.get(msg.get('role'), msg.get('role'))
        text = msg.get('content', msg.get('text'))
        if role not in ('user', 'assistant') or not isinstance(text, str):
            return None
        text = text.strip()
        if not text or _SIGNOFF.search(text) or '<|' in text or len(tokenizer.encode_ordinary(text)) > 3500:
            return None
        if role == 'user':
            names.update(n.lower() for n in _NAME.findall(text))
        else:
            if any(n.lower() in names for n in _NAME.findall(text)):
                return None
            if any(re.search(r'\bI(?: am|\x27m)\s+' + re.escape(n) + r'\b', text, re.I) for n in names):
                return None
        if role != ('user' if len(messages) % 2 == 0 else 'assistant'):
            return None
        messages.append({'role': role, 'content': text})
    if len(messages) < 2 or messages[-1]['role'] != 'assistant':
        return None
    words = re.findall(r"[a-z]+", ' '.join(m['content'] for m in messages).lower())
    if len(set(words) & _ENGLISH) < 2:
        return None
    return messages


def _oasst(path):
    nodes = {r['message_id']: r for r in _records(path)
             if r.get('lang') == 'en' and not r.get('deleted') and r.get('review_result') is not False}
    children = defaultdict(list)
    for r in nodes.values():
        children[r.get('parent_id')].append(r)
    for root in sorted(children[None], key=lambda r: r['message_id']):
        stack = [(root, [])]
        paths = []
        while stack:
            node, history = stack.pop()
            if len(history) >= 30:
                continue
            history = history + [{'role': 'user' if node['role'] == 'prompter' else node['role'], 'content': node['text']}]
            following = children[node['message_id']]
            if node['role'] == 'assistant':
                paths.append(history)
            for child in sorted(following, key=lambda r: (r.get('rank') if r.get('rank') is not None else 999, r['message_id']), reverse=True):
                stack.append((child, history))
        # Prefer the longest complete branch; try alternatives if it fails cleaning.
        yield root['message_tree_id'], sorted(paths, key=len, reverse=True)


def _public_rows(raw, tokenizer, limits, stats):
    sources = [('smoltalk', raw / 'smoltalk/smol.parquet'),
               ('everyday', raw / 'everyday/train.parquet'),
               ('squad', raw / 'squad/train.jsonl'),
               ('taskmaster', raw / 'taskmaster2/sft-train.jsonl'),
               ('no_robots', raw / 'no_robots/candidates.jsonl')]
    for source, path in sources:
        if not limits[source]: continue
        accepted = 0
        if not path.exists(): stats['missing_' + source] += 1
        for r in _records(path):
            if r.get('official_split', 'train') != 'train': continue
            messages = _clean_chat(r, tokenizer)
            if messages is None:
                stats['filtered_' + source] += 1
                continue
            group = r.get('conversation_id') or r.get('group') or r.get('prompt_id') or _digest(messages[0]['content'])
            yield {'source': source, 'tools': None, 'messages': messages}, str(group)
            accepted += 1
            if accepted >= limits[source]: break
    if limits['oasst']:
        accepted = 0
        for group, paths in _oasst(raw / 'oasst1/train.parquet'):
            for history in paths:
                if len(history) < 4: continue
                messages = _clean_chat({'messages': history, 'lang': 'en'}, tokenizer)
                if messages is not None:
                    yield {'source': 'oasst', 'tools': None, 'messages': messages}, group
                    accepted += 1
                    break
            else:
                stats['filtered_oasst'] += 1
            if accepted >= limits['oasst']: break


def _schema(name, properties, required, description):
    return {'name': name, 'description': description,
            'parameters': {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}}


def _tool_rows(n, ratio, rng):
    abstain = round(n * ratio)
    for i in range(n):
        kind = i % 5
        use_builtin = (i % 2 == 0)
        if use_builtin:
            schemas = [{'name': t['name'], 'description': t['description'], 'parameters': t['inputSchema']}
                       for t in BUILTIN_MCP_TOOLS]
            mcp = False
        else:
            schemas = [CALCULATE_SCHEMA,
                       _schema('unit_convert', {'value': {'type': 'number'}, 'from_unit': {'type': 'string', 'enum': ['km', 'm']},
                                                'to_unit': {'type': 'string', 'enum': ['km', 'm']}}, ['value', 'from_unit', 'to_unit'], 'Convert metres and kilometres.'),
                       _schema('notes_store', {'operation': {'type': 'string', 'enum': ['set', 'get', 'delete']},
                                               'key': {'type': 'string'}, 'value': {'type': 'string'}}, ['operation', 'key'], 'Store, read, or delete a note. Set requires value.'),
                       _schema('text_stats', {'text': {'type': 'string'}, 'metrics': {'type': 'array', 'items': {'type': 'string', 'enum': ['words', 'characters']}, 'minItems': 1}}, ['text', 'metrics'], 'Count whitespace-separated words and Unicode characters.'),
                       _schema('search_docs', {'query': {'type': 'string'}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 10}}, ['query', 'limit'], 'Search the supplied document collection.')]
            schemas[2]['parameters']['allOf'] = [
                {'if': {'properties': {'operation': {'const': 'set'}}}, 'then': {'required': ['value']}}
            ]
            mcp = True
            schemas = [{'name': 'mcp.local.' + s['name'], 'description': s['description'], 'parameters': s['parameters']} for s in schemas]
        if use_builtin and kind == 4:
            kind = i % 4
        chosen = schemas[kind]
        name = chosen['name']
        messages = []

        def exchange(prompt, args, result, final):
            messages.extend([{'role': 'user', 'content': prompt},
                             {'role': 'assistant', 'thought': 'This request needs an exact tool result or stored information.',
                              'tool_call': {'name': name, 'arguments': args}},
                             {'role': 'tool', 'name': name, 'content': result},
                             {'role': 'assistant', 'content': final}])
        if i < abstain:
            a, b = rng.randint(2, 30), rng.randint(2, 30)
            pairs = [(f'What is {a} + {b} * 2?', str(a + b * 2)),
                     (f'I read {a} books last month and {b} this month. How many did I read altogether?', str(a + b)),
                     (f'For exercise {i + 1}, explain what a noun is using the word {rng.choice(["river", "bird", "garden", "city"])}.', 'A noun names a person, place, thing, or idea. That word is a noun.'),
                     (f'Hi! I have {a} minutes to chat.', 'Hello! What would you like to talk about?'),
                     (f'Write a short greeting for a group of {a} students.', 'Hello, everyone! Welcome to class.')]
            prompt, answer = pairs[kind]
            messages = [{'role': 'user', 'content': prompt}, {'role': 'assistant', 'content': answer}]
        elif kind == 0:
            expr = f'{rng.randint(1001, 99999)} * {rng.randint(11, 99)} + {i}'
            answer = solve_bodmas_steps(expr)['answer']
            exchange(f'Could you work out {expr} exactly?', {'expression': expr}, {'answer': answer}, answer)
        elif kind == 1:
            value = rng.randint(10001, 99999)
            exchange(f'Convert {value} metres into kilometres precisely.', {'value': value, 'from_unit': 'm', 'to_unit': 'km'},
                     {'value': value / 1000, 'unit': 'km'}, f'{value / 1000:g} km.')
        elif kind == 2:
            key, value = f'locker-{i}', f'{rng.randint(100,999)}'
            op_key = 'action' if use_builtin else 'operation'
            exchange(f'Please save my {key} code as {value}.', {op_key: 'set', 'key': key, 'value': value}, {'key': key, 'value': value}, f'Saved {key} as {value}.')
            exchange(f'What code did I save for {key}?', {op_key: 'get', 'key': key}, value, f'The code saved under {key} is {value}.')
            exchange(f'Please delete the saved {key} code.', {op_key: 'delete', 'key': key}, {'deleted': True}, 'Deleted the saved code.')
        elif kind == 3:
            text = f'{rng.choice(["Quiet", "Bright", "Small", "Distant"])} stars shine over station {i}.'
            t_args = {'text': text} if use_builtin else {'text': text, 'metrics': ['words', 'characters']}
            t_res = {'char_count': len(text), 'word_count': len(text.split()), 'line_count': 1} if use_builtin else {'words': len(text.split()), 'characters': len(text)}
            exchange(f'Count the words and characters in this exact text: {text}', t_args,
                     t_res, f'{len(text.split())} words and {len(text)} characters.')
        else:
            project = f'Project {rng.choice(["Cedar", "Maple", "Birch", "Pine"])}-{i}'
            day = rng.randint(1, 28)
            exchange(f'Find the launch date recorded in the documents for {project}.', {'query': project + ' launch date', 'limit': 2},
                     {'matches': [{'id': f'doc-{i}', 'text': f'{project} launches on 2027-04-{day:02d}.'}]},
                     f'According to doc-{i}, the launch date is 2027-04-{day:02d}.')
        yield {'source': ('mcp_' if mcp else 'internal_') + ('abstention' if i < abstain else 'tools'),
               'tools': schemas, 'messages': messages}


def _context_rows(n, rng):
    for i in range(n):
        name = rng.choice(['Maya', 'Sam', 'Asha', 'Leo', 'Nina', 'Ravi'])
        old, new = rng.sample(['Pune', 'Delhi', 'Jaipur', 'Kochi', 'Bengaluru', 'Chennai'], 2)
        item = rng.choice(['painting', 'cycling', 'chess', 'reading', 'gardening'])
        number = rng.randint(1, 99)
        pairs = [(f'My name is {name}. I live in {old}, enjoy {item}, and have {number} books.',
                  f'You are {name}, live in {old}, enjoy {item}, and have {number} books.'),
                 (f'Correction: I live in {new}, not {old}. Everything else is unchanged.',
                  f'Understood. Your city is {new}.'),
                 ('What is my current city, and what hobby did I mention?', f'You live in {new} and enjoy {item}.')]
        if i % 2:
            pairs.append(('What is my name and how many books do I have?', f'Your name is {name}, and you have {number} books.'))
        yield {'source': 'context_correction', 'tools': None,
               'messages': [{'role': role, 'content': text} for pair in pairs for role, text in zip(('user', 'assistant'), pair)]}


def build_sft_dataset(raw_dir, output_dir, *, max_smoltalk=25000, max_oasst_trees=6000,
                      max_everyday=2200, max_squad=1500, max_taskmaster=1200,
                      max_no_robots=1000, bodmas_mental=4000, bodmas_tool=2000,
                      tool_and_mcp_examples=3000, identity_examples=1500,
                      abstention_ratio=0.5, val_ratio=0.03, seed=42):
    limits = dict(smoltalk=max_smoltalk, oasst=max_oasst_trees, everyday=max_everyday,
                  squad=max_squad, taskmaster=max_taskmaster, no_robots=max_no_robots)
    _validate(val_ratio, **limits, bodmas_mental=bodmas_mental, bodmas_tool=bodmas_tool,
              tool_and_mcp_examples=tool_and_mcp_examples, identity_examples=identity_examples)
    if not 0 <= abstention_ratio <= 1:
        raise ValueError('abstention_ratio must be in [0, 1]')
    out, raw = Path(output_dir), Path(raw_dir)
    out.mkdir(parents=True, exist_ok=True)
    if any((out / n).exists() for n in ('train.jsonl', 'val.jsonl', 'summary.json')):
        raise FileExistsError('SFT output already exists; use an empty output directory')
    _space(out)
    tokenizer, rng = GaneshTokenizer(), random.Random(seed)
    stats, sources, splits, tokens = Counter(), Counter(), Counter(), Counter()
    seen = set()
    # Context curriculum scales down with requested synthetic limits for smoke runs.
    context_count = min(2000, (bodmas_mental + bodmas_tool + tool_and_mcp_examples + 3) // 4)

    def rows():
        yield from _public_rows(raw, tokenizer, limits, stats)
        for row in generate_bodmas_sft_examples(bodmas_mental, bodmas_tool, seed):
            yield row, _digest(row['messages'][0]['content'])
        for row in _tool_rows(tool_and_mcp_examples, abstention_ratio, rng):
            yield row, _digest(row['messages'][0]['content'])
        for row in _context_rows(context_count, rng):
            yield row, _digest(row['messages'][0]['content'])
        builtin_schemas = [{'name': t['name'], 'description': t['description'], 'parameters': t['inputSchema']}
                           for t in BUILTIN_MCP_TOOLS]
        for idx_id, row in enumerate(generate_identity_sft_examples(identity_examples, default_tools=builtin_schemas, seed=seed)):
            yield row, f"identity-{idx_id}-{_digest(json.dumps(row['messages'], sort_keys=True))}"

    with (out / 'train.jsonl').open('x', encoding='utf-8') as train, (out / 'val.jsonl').open('x', encoding='utf-8') as val:
        files = {'train': train, 'val': val}
        for row, group in rows():
            encoded = tokenizer.encode_chat(row['messages'], tools=row['tools'])
            # No truncation: a retained conversation must fit the model's 4K context.
            if len(encoded['input_ids']) > 4096 or not any(label != -100 for label in encoded['labels']):
                stats['invalid_or_over_context'] += 1
                continue
            key = _digest(json.dumps({'messages': row['messages'], 'tools': row['tools']}, ensure_ascii=False, sort_keys=True))
            if key in seen:
                stats['duplicates'] += 1
                continue
            seen.add(key)
            split = _split(group, val_ratio, seed)
            payload = json.dumps(row, ensure_ascii=False) + '\n'
            _space(out, len(payload.encode('utf-8')))
            files[split].write(payload)
            sources[row['source']] += 1
            splits[split] += 1
            tokens[split] += len(encoded['input_ids'])
            if row['tools']:
                stats['tool_enabled'] += 1
                if not any(m.get('tool_call') for m in row['messages']): stats['tool_enabled_no_call'] += 1
    summary = {'seed': seed, 'val_ratio': val_ratio, 'rows': sum(splits.values()), 'sources': dict(sources),
               'splits': {s: {'rows': splits[s], 'tokens': tokens[s]} for s in ('train', 'val')},
               'statistics': dict(stats), 'context_requested': context_count,
               'abstention_ratio': abstention_ratio,
               'language_filter': 'OASST explicit en; other sources metadata plus English lexical heuristic',
               'mcp_format': 'MCP tools/list name/description/inputSchema; namespaced calls in Ganesh tool_call envelope'}
    with (out / 'summary.json').open('x', encoding='utf-8') as f:
        json.dump(summary, f, indent=2)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task', choices=['pretrain', 'sft', 'all'], required=True)
    parser.add_argument('--raw-dir', default='raw_data')
    parser.add_argument('--output-dir', default='datasets')
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--val-ratio', type=float, default=None)
    parser.add_argument('--abstention-ratio', type=float, default=0.5)
    parser.add_argument('--smoke', action='store_true', help='Cap every source at 8 examples and shard size at 1024 tokens')
    pre = dict(max_climbmix_docs=50000, max_openstax_docs=20000, bodmas_docs=5000, identity_docs=1500, shard_size_tokens=10_000_000)
    sft = dict(max_smoltalk=25000, max_oasst_trees=6000, max_everyday=2200, max_squad=1500,
               max_taskmaster=1200, max_no_robots=1000, bodmas_mental=4000, bodmas_tool=2000,
               tool_and_mcp_examples=3000, identity_examples=1500)
    for key, default in {**pre, **sft}.items():
        parser.add_argument('--' + key.replace('_', '-'), type=int, default=default)
    args = parser.parse_args(argv)
    for task, defaults in [('pretrain', pre), ('sft', sft)]:
        if args.task not in ('all', task): continue
        options = {key: min(getattr(args, key), 1024 if key == 'shard_size_tokens' else 8) if args.smoke else getattr(args, key) for key in defaults}
        options['seed'] = args.seed
        if args.val_ratio is not None: options['val_ratio'] = args.val_ratio
        if task == 'sft': options['abstention_ratio'] = args.abstention_ratio
        destination = Path(args.output_dir) / task if args.task == 'all' else Path(args.output_dir)
        build = build_pretrain_shards if task == 'pretrain' else build_sft_dataset
        print(json.dumps(build(args.raw_dir, destination, **options), indent=2))


if __name__ == '__main__':
    main()
