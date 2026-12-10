"""Deterministic, fail-closed quality checks for SFT and preference JSONL."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re

from ganesh_core.tokenizer import GaneshTokenizer, IGNORE_INDEX

_REDACTION = re.compile(r'<(?:number|name|person|email|phone|url|address|location|org|date|time|id|unk|redacted|pii)>|\[(?:REDACTED|PII)\]', re.I)
_SIGNOFF = re.compile(r'(?:^|\n)\s*(?:Thanks|Thank you|Best|Best regards|Regards|Sincerely|Cheers),\s*\n?\s*[A-Z][a-z]+')
_IDENTITY = re.compile(r'ChatGPT|OpenAI|Anthropic|Claude|As an AI language model', re.I)
_INTRO = re.compile(r"\b(?i:my name is|i am|i'm)\s+([A-Z][a-z]{2,20})\b")
_NON_NAMES = set('Planning Looking Working Trying Happy Sorry Sure Ready Going Tracking Asking Here Fine Good New From Interested'.lower().split())


def _messages(value):
    if not isinstance(value, list) or not value or not all(isinstance(m, dict) for m in value):
        raise ValueError('messages must be a nonempty list of objects')
    for m in value:
        if m.get('role') not in ('system', 'user', 'assistant', 'tool'):
            raise ValueError('invalid message role')
    return value


def _text(value):
    """Include thought and nested tool arguments, not just visible content."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return '\n'.join(_text(v) for v in value.values())
    if isinstance(value, list):
        return '\n'.join(_text(v) for v in value)
    return ''


def _check_messages(messages, tools):
    if tools is not None and not isinstance(tools, list):
        raise ValueError('tools must be a list')
    names = {match.group(1) for m in messages if m['role'] == 'user'
             for match in _INTRO.finditer(_text(m.get('content', '')))
             if match.group(1).lower() not in _NON_NAMES | {'ganesh'}}
    for msg in messages:
        role, text = msg['role'], _text({k: v for k, v in msg.items() if k != 'role'})
        if role in ('assistant', 'user') and _REDACTION.search(text):
            raise ValueError('redaction_placeholder')
        if role != 'assistant':
            continue
        if _SIGNOFF.search(text):
            raise ValueError('email_signoff')
        if _IDENTITY.search(text):
            raise ValueError('third_party_identity')
        if any(re.search(r"\b(?:my name is|i am|i'm)\s+" + re.escape(name) + r'\b', text, re.I) for name in names):
            raise ValueError('persona_inversion')
        words = re.findall(r'\b\w+\b', text.lower())
        if any(n >= 4 for n in Counter(tuple(words[i:i + 5]) for i in range(len(words) - 4)).values()):
            raise ValueError('phrase_repetition')
        if msg.get('tool_call') is None:
            continue
        call = msg['tool_call']
        if not isinstance(call, dict) or not tools:
            raise ValueError('tool_call_without_schema')
        schemas = [t.get('function', t) for t in tools if isinstance(t, dict)]
        matches = [s for s in schemas if isinstance(s, dict) and s.get('name') == call.get('name') and isinstance(call.get('name'), str)]
        if len(matches) != 1:
            raise ValueError('undeclared_or_ambiguous_tool')
        schema = matches[0].get('parameters', matches[0].get('inputSchema', {}))
        args = call.get('arguments')
        if not isinstance(schema, dict) or not isinstance(args, dict):
            raise ValueError('invalid_tool_arguments')
        required, properties = schema.get('required', []), schema.get('properties', {})
        if not isinstance(required, list) or not all(isinstance(k, str) for k in required) or not isinstance(properties, dict):
            raise ValueError('invalid_tool_schema')
        if not all(k in args for k in required):
            raise ValueError('missing_tool_arguments')
        if schema.get('additionalProperties') is False and any(k not in properties for k in args):
            raise ValueError('extra_tool_arguments')


def _encode(messages, tools, tokenizer, max_seq_len):
    if max_seq_len < 1:
        raise ValueError('max_seq_len must be positive')
    # encode_chat truncates silently; a quality gate must reject lost responses.
    full = tokenizer.encode_chat(messages, tools=tools)
    if len(full['input_ids']) > max_seq_len:
        raise ValueError('sequence_too_long')
    enc = tokenizer.encode_chat(messages, tools=tools, max_seq_len=max_seq_len)
    if len(enc['input_ids']) != len(enc['labels']) or not any(x != IGNORE_INDEX for x in enc['labels']):
        raise ValueError('no_supervised_tokens')
    return enc


def _dpo_messages(row):
    if 'prompt_messages' in row:
        prompt = row['prompt_messages']
        if not isinstance(prompt, list) or not all(isinstance(m, dict) for m in prompt):
            raise ValueError('invalid prompt_messages')
        chosen, rejected = row['chosen'], row['rejected']
        if not all(isinstance(m, dict) and m.get('role') == 'assistant' for m in (chosen, rejected)):
            raise ValueError('responses must be assistant objects')
        a, b = _messages(prompt + [chosen]), _messages(prompt + [rejected])
        split = len(prompt)
    else:
        a, b = _messages(row['messages_chosen']), _messages(row['messages_rejected'])
        split = 0
        while split < min(len(a), len(b)) and a[split] == b[split]:
            split += 1
    if a == b:
        raise ValueError('identical_preferences')
    if split >= min(len(a), len(b)) or a[split]['role'] != 'assistant' or b[split]['role'] != 'assistant':
        raise ValueError('preferences must diverge at an assistant response')
    # A differing user/tool trajectory would compare responses to different tasks.
    if [m for m in a[split:] if m['role'] != 'assistant'] != [m for m in b[split:] if m['role'] != 'assistant']:
        raise ValueError('mismatched_preference_context')
    return a, b, split


def encode_dpo_row(row, tokenizer, max_seq_len=4096):
    """Encode both branches, supervising only their assistant response suffixes."""
    a, b, split = _dpo_messages(row)
    tools = row.get('tools')
    result = []
    for messages in (a, b):
        enc = _encode(messages, tools, tokenizer, max_seq_len)
        prompt_ids = tokenizer.encode_chat(messages[:split], tools=tools)['input_ids']
        enc['labels'][:len(prompt_ids)] = [IGNORE_INDEX] * len(prompt_ids)
        if not any(x != IGNORE_INDEX for x in enc['labels']):
            raise ValueError('no_response_tokens')
        result.append(enc)
    return tuple(result)


def audit_sft_row(row, tokenizer, max_seq_len=4096) -> tuple[bool, str]:
    try:
        messages = _messages(row['messages'])
        _check_messages(messages, row.get('tools'))
        _encode(messages, row.get('tools'), tokenizer, max_seq_len)
        return True, 'ok'
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        return False, str(exc)


def audit_dpo_row(row, tokenizer, max_seq_len=4096) -> tuple[bool, str]:
    try:
        a, _, _ = _dpo_messages(row)
        # Audit prompt + chosen strictly; rejected intentionally models undesirable behaviors
        # (e.g., persona inversion, repetition loops, spurious tool calls, or placeholders).
        _check_messages(a, row.get('tools'))
        encode_dpo_row(row, tokenizer, max_seq_len)
        return True, 'ok'
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        return False, str(exc)


def audit_jsonl_file(path, mode='sft', max_seq_len=4096) -> dict:
    if mode not in ('sft', 'dpo') or max_seq_len < 1:
        raise ValueError('invalid mode or max_seq_len')
    tokenizer = GaneshTokenizer()
    audit = audit_sft_row if mode == 'sft' else audit_dpo_row
    reasons, total, accepted = Counter(), 0, 0
    with Path(path).open('rb') as stream:
        for line in stream:
            total += 1
            try:
                ok, reason = audit(json.loads(line), tokenizer, max_seq_len)
            except (ValueError, UnicodeError):
                ok, reason = False, 'invalid_json'
            accepted += int(ok)
            if not ok:
                reasons[reason] += 1
    return {'path': str(path), 'mode': mode, 'total': total, 'accepted': accepted,
            'rejected': total - accepted, 'reasons': dict(sorted(reasons.items()))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('sft', 'dpo'), default='sft')
    parser.add_argument('--max-seq-len', type=int, default=4096)
    parser.add_argument('paths', nargs='+')
    args = parser.parse_args()
    reports = [audit_jsonl_file(p, args.mode, args.max_seq_len) for p in args.paths]
    print(json.dumps(reports, indent=2))
    return int(any(r['rejected'] or not r['total'] for r in reports))


if __name__ == '__main__':
    raise SystemExit(main())
