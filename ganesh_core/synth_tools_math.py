"""Deterministic, local-only arithmetic, tool-use and preference curricula.

build_tools_and_math_corpora returns 58,000 SFT and 16,000 DPO rows without
writing files or making network requests. External MCP responses are synthetic
fixtures, not observations. Builtin responses are executed against the runtime.

Abstention counts first assistant decisions after user messages, not tool-result
summaries. This avoids counting a successful tool call as both use and abstention.
Thoughts deliberately omit Final: because GaneshTokenizer inserts that delimiter.
L/mL are unsupported by the current builtin schema and are clarification examples.
Run `python -m ganesh_core.synth_tools_math --validate` for local validation.
"""
from __future__ import annotations

import ast
from copy import deepcopy
from fractions import Fraction
import json
import random
from typing import Any

from ganesh_core.bodmas import solve_bodmas_steps
from ganesh_core.builtin_mcp_server import TOOLS, BuiltinMCPServer, _UNITS

MENTAL_PROMPTS = (
    'Solve mentally: {}', 'Solve step by step using BODMAS: {}', 'What is {}?',
    'Calculate mentally: {}', 'Evaluate {} step by step.', 'Work out {}.',
)
REGRESSIONS = (
    '2^3 + 4 * 5', '(10 - 4)^2 / 3', '(-2)^3 + 18 / 3',
    '3 * (4 + 5) - 2^3', '48 / 4 / 3 + 7 * 2 - 5',
    '(18 - 6) * 4 / 3 + 7', '72 / (3 * 3) + 5 * (11 - 7)',
    '20 - 12 / (2 + 1)', '-3 + 4 * 2', '12 * 4 / 3', '48 / 4 / 3',
)
UNIT_PAIRS = tuple((a, b) for pair in (
    ('C', 'F'), ('C', 'K'), ('F', 'K'), ('m', 'km'), ('km', 'mi'),
    ('m', 'ft'), ('ft', 'in'), ('cm', 'in'), ('kg', 'g'), ('kg', 'lb'),
    ('g', 'oz'), ('s', 'min'), ('min', 'h'), ('h', 'day'), ('MB', 'GB'),
) for a, b in (pair, pair[::-1]))

# Include every compatible ordered pair, including less common runtime units.
UNIT_PAIRS += tuple((a, b) for group in (*_UNITS.values(), ("C", "F", "K"))
                    for a in group for b in group if a != b and (a, b) not in UNIT_PAIRS)

UNIT_NAMES = {
    'C': 'degrees Celsius', 'F': 'degrees Fahrenheit', 'K': 'kelvin',
    'mm': 'millimeters', 'cm': 'centimeters', 'm': 'meters', 'km': 'kilometers',
    'in': 'inches', 'ft': 'feet', 'mi': 'miles', 'mg': 'milligrams', 'g': 'grams',
    'kg': 'kilograms', 'lb': 'pounds', 'oz': 'ounces', 's': 'seconds',
    'min': 'minutes', 'h': 'hours', 'day': 'days', 'B': 'bytes',
    'KB': 'kilobytes', 'MB': 'megabytes', 'GB': 'gigabytes',
}

# These are semantic paraphrases, not a prefix pasted onto one command.
PHRASINGS = {
 'calculate': (
    'What is {e}?', 'Multiply {a} by {b}.', 'Compute {e}.',
    'Could you work out {e} exactly?', 'How much is {e}?',
    'Please evaluate {e}.', 'Find the exact value of {e}.',
    'I need the product of {a} and {b}.', 'Can you check {e} for me?',
    'Use the calculator for {e}.', 'What does {e} come to?',
    'Work out {e} without rounding.', 'Calculate {e} for my estimate.',
    'Help me get an accurate result for {e}.', 'Give me the value of {e}.',
    'Run {e} through the calculator.', 'Could you solve {e}?',
    'Please tell me what {e} equals.', 'I am checking a ledger: {e}.',
    'Each of {a} boxes has {b} pieces. How many pieces altogether?',
    'At {b} units per batch for {a} batches, what is the total?',
    'The expression to evaluate is {e}.', 'Find the result: {e}.',
    'I have a calculation for you: {e}.', 'What answer do you get for {e}?',
    'Can you calculate {e} accurately?', 'Determine {e}, please.',
    'For my spreadsheet, evaluate {e}.', 'I need to verify {e}.',
    'Please compute the following: {e}.', 'Help with this arithmetic: {e}.',
    'What is the numerical result of {e}?',
 ),
 'unit_convert': (
    'Convert {v} {f} to {t}.', 'What is {v} {f} in {t}?',
    'How many {t} is {v} {f}?', 'Express {v} {f} in {t}.',
    'Please change {v} {f} into {t}.', 'I have {v} {f}; give me {t}.',
    'Could you convert {v} {f} into {t}?', 'Show {v} {f} using {t}.',
    'What would {v} {f} be measured in {t}?', 'Find the {t} equivalent of {v} {f}.',
    'Translate this measurement: {v} {f} to {t}.', 'I need {v} {f} reported in {t}.',
    'The reading is {v} {f}. What is that in {t}?', 'Recalculate {v} {f} in {t}.',
    'Use the converter: {v} {f} to {t}.', 'Please give {v} {f} as {t}.',
    'My form expects {t}, but I have {v} {f}. Convert it.',
    'Can you tell me the equivalent of {v} {f} in {t}?',
    'Switch {v} {f} to {t} for me.', 'Convert this value to {t}: {v} {f}.',
    'A measurement is {v} {f}; how much is that in {t}?',
    'For the report, express {v} {f} in {t}.', 'I need a conversion from {v} {f} to {t}.',
    'What number of {t} corresponds to {v} {f}?', 'Please help convert {v} {f} to {t}.',
    'Use {t} instead of {f} for this value: {v}.', 'How do I report {v} {f} in {t}?',
    'Calculate the equivalent measurement in {t} for {v} {f}.',
    'Turn the reading {v} {f} into {t}.', 'Give the converted value: {v} {f} -> {t}.',
    'Could you express this in {t}: {v} {f}?', 'Convert my measurement of {v} {f} into {t}.',
 ),
 'text_stats': (
    'Count words and characters in: {text}', 'Give me text stats for: {text}',
    'How many words, characters and lines are in this text: {text}',
    'Measure this text: {text}', 'Please count the characters in: {text}',
    'Count the words in: {text}', 'How many lines does this contain: {text}',
    'Use text_stats on: {text}', 'Check the length of this passage: {text}',
    'I need text statistics for: {text}', 'Analyze the counts in: {text}',
    'Report the word and line counts for: {text}', 'Tell me the character count for: {text}',
    'Can you count this text for me: {text}', 'Find the length and word count: {text}',
    'Give me a count summary of: {text}', 'Please inspect the text length: {text}',
    'What are the statistics for this string: {text}', 'Count all characters, including spaces: {text}',
    'How long is this text in characters: {text}', 'Get word statistics for: {text}',
    'Run a text count on: {text}', 'Please tally words and lines: {text}',
    'Return the text counts for: {text}', 'Could you measure the following string: {text}',
    'I am checking a draft. Count this: {text}', 'Count the whitespace-separated words: {text}',
    'Can you provide word, line and character totals: {text}', 'Check these text totals: {text}',
    'Find the number of characters and lines: {text}', 'Please calculate text statistics: {text}',
    'Use the text counter for this exact passage: {text}',
 ),
 'notes_store': (
    'Remember {value} under key {key}.', 'Save note {key}: {value}',
    'Store {value} as my {key} note.', 'Please save {value} under {key}.',
    'Make a note with key {key} and value {value}.', 'Keep {value} in note {key}.',
    'Set my saved {key} note to {value}.', 'Write {value} into note {key}.',
    'Record {value} using key {key}.', 'Put {value} in my notes as {key}.',
    'Can you save {value} with the label {key}?', 'Add the note {key}: {value}',
    'Update the saved note {key} to {value}.', 'I want {key} to contain {value}.',
    'Use notes_store to set {key} to {value}.', 'Please remember this: {key} = {value}',
    'Save this value for later under {key}: {value}', 'Create note {key} containing {value}.',
    'Keep a record of {value}, keyed by {key}.', 'Write down {value} as {key}.',
    'My note key is {key}; save the value {value}.', 'File {value} under {key} in my notes.',
    'Could you store the note {key} with value {value}?', 'Persist {value} as note {key}.',
    'Please retain {value} in the {key} entry.', 'Remember the value {value}; the key is {key}.',
    'Save an entry named {key} with content {value}.', 'Set the note called {key}: {value}',
    'Take a note: key {key}, value {value}.', 'Store this for me: {key} = {value}',
    'Add {value} to my saved notes under {key}.', 'I need a saved note {key} containing {value}.',
 ),
}
FACTS = (
    ('Hello!', 'Hello! How can I help?'),
    ('What is photosynthesis?', 'Photosynthesis uses light energy to turn water and carbon dioxide into sugars, releasing oxygen.'),
    ('Why does ice float?', 'Ice is less dense than liquid water.'),
    ('What is the chemical formula for water?', 'H2O.'),
    ('Which planet is the Red Planet?', 'Mars.'),
    ('What is the capital of France?', 'Paris.'),
    ('Who are you, and who created you?', 'I am ganesh-base, created by Navneet Prabhakar.'),
    ('What does CPU stand for?', 'Central processing unit.'),
    ('What is evaporation?', 'Evaporation is the change from liquid to gas at the surface of a liquid.'),
    ('What is a prime number?', 'A prime number is an integer greater than 1 with exactly two positive divisors: 1 and itself.'),
    ('Thanks, that is enough.', 'You’re welcome.'),
    ('Do you need a tool to say hello?', 'No. Hello!'),
)


def _user(text):
    return {'role': 'user', 'content': text}


def _answer(text):
    return {'role': 'assistant', 'content': str(text)}


def _row(source, messages, tools=None):
    return {'source': source, 'tools': deepcopy(tools), 'messages': messages}


def _mental(expr):
    result = solve_bodmas_steps(expr.replace('^', '**'))
    return {'role': 'assistant', 'thought': '\n'.join(result['steps']), 'content': result['answer']}


def _expression(rng, i):
    if i < len(REGRESSIONS) * 2:
        e = REGRESSIONS[i // 2]
        return e if i % 2 == 0 else e.replace('^', '**')
    a, b, c, d = (rng.randint(2, 18) for _ in range(4))
    power = '^' if i % 2 else '**'
    return (
        f'({a} + {b}) * {c} - {d}', f'{a * b * c} / {b} / {c} + {d}',
        f'{a} * {b} / {c} + {d}', f'{a} - {b} + {c} - {d}',
        f'({a} - {b}){power}2 / {c}', f'-{a} + {b} * {c}',
        f'{a} + {b} / ({c} + {d})', f'{a % 4 + 2}{power}3 + {b} * {c}',
        f'{a}.5 + {b} * 0.25 - {c}', f'({a} + {b}) * ({c} - {d})',
        f'{a * b} / {b} * {c} - {d}', f'(-{a % 4 + 1}){power}3 + {b} / {c}',
    )[i % 12]


def _builtin_tools(namespace=''):
    schemas = deepcopy(TOOLS)
    for schema in schemas:
        schema['name'] = namespace + schema['name']
    return schemas


def _call(name, arguments):
    return {'role': 'assistant', 'tool_call': {'name': name, 'arguments': arguments}}


def _execute(server, name, arguments):
    """Unwrap the real MCP content without rounding or changing JSON types."""
    result = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                            'params': {'name': name, 'arguments': arguments}})
    if 'error' in result:
        raise ValueError(result['error'])
    return json.loads(result['result']['content'][0]['text'])


def _exchange(server, name, arguments, namespace=''):
    result = _execute(server, name, arguments)
    full_name = namespace + name
    if isinstance(result, dict) and 'error' in result:
        summary = 'The tool could not complete that request: ' + result['error']
    elif name == 'notes_store':
        action = arguments['action']
        summary = (f"Saved {arguments['key']}: {arguments.get('value', '')}." if action == 'set'
                   else ('Deleted.' if result['deleted'] else 'That note was already absent.') if action == 'delete'
                   else json.dumps(result, ensure_ascii=False) if isinstance(result, dict) else str(result))
    elif name == 'text_stats':
        summary = f"{result['word_count']} words, {result['char_count']} characters, {result['line_count']} lines."
    else:
        summary = str(result) + (f" {arguments['to_unit']}" if name == 'unit_convert' else '')
    return [_call(full_name, arguments), {'role': 'tool', 'name': full_name, 'content': result}, _answer(summary)]


def _builtin_row(rng, i, kind=None):
    kind = kind or ('calculate', 'unit_convert', 'notes_store', 'text_stats')[i % 4]
    # Separate indices prevent every fourth paraphrase/pair being accidentally skipped.
    j = i // 4
    namespace = ('', 'mcp.local.', 'mcp.math.', 'mcp.notes.')[j % 4]
    tools, server = _builtin_tools(namespace), BuiltinMCPServer()
    template = PHRASINGS[kind][j % 32]
    if kind == 'calculate':
        a, b = rng.randint(10001, 199999), rng.randint(101, 899)
        expr = f'{a} * {b}'
        if j % 32 not in (1, 7, 19, 20):
            expr = (expr, f'{a} * {b} + {rng.randint(101, 9999)}',
                    f'({a} + {b}) * 417', f'{a} / 35')[j % 4]
        prompt, args = template.format(e=expr, a=a, b=b), {'expression': expr}
    elif kind == 'unit_convert':
        f, t = UNIT_PAIRS[j % len(UNIT_PAIRS)]
        v = rng.choice((37, 100, 42.195, 75, 0, -12, 273.15, 1.5)) if f in ('C', 'F', 'K') else rng.randint(1, 2500) / 10
        prompt = template.format(v=v, f=UNIT_NAMES[f] if j % 3 == 1 else f,
                                 t=UNIT_NAMES[t] if j % 3 else t)
        args = {'value': v, 'from_unit': f, 'to_unit': t}
    elif kind == 'text_stats':
        text = rng.choice(('Milk and eggs', 'Hello, café!\nTwo lines here.', 'A\tB  C',
                           '雨 falls softly.', 'One line\n\nLast line', '🙂 Ready to go?')) + f' Batch {i}.'
        prompt, args = template.format(text=text), {'text': text}
    else:
        key = ('port', 'shopping', 'meeting', 'colour', 'project', 'address')[j % 6]
        value = ('8080', 'milk and eggs', 'Friday at noon', 'violet', 'garden', '12 Lake Road')[j % 6]
        prompt = template.format(key=key, value=value)
        args = {'action': 'set', 'key': key, 'value': value}
    messages = [_user(prompt)] + _exchange(server, kind, args, namespace)
    if kind == 'notes_store':
        for prompt, args in (
            (f'What did I save under {key}?', {'action': 'get', 'key': key}),
            ('List my saved notes.', {'action': 'list', 'key': ''}),
            (f'Delete the note for {key}.', {'action': 'delete', 'key': key}),
        ):
            messages += [_user(prompt)] + _exchange(server, kind, args, namespace)
    return _row('tools_builtin', messages, tools)


# 9 families x 18 actual input contracts: required property names, nested objects,
# enums and arrays vary. Merely renaming the tool would not teach schema reading.
FAMILIES = ('weather_lookup', 'calendar_events', 'search_docs', 'sql_query',
            'currency_exchange', 'file_info', 'ticket_create', 'stock_quote', 'reminder_set')


def _external_spec(family, variant, i):
    region = ('personal', 'team', 'archive')[variant % 3]
    field = ('workspace', 'scope', 'collection')[variant % 3]
    props = {field: {'type': 'string', 'enum': [region]}}
    args: dict[str, Any] = {field: region}
    context = f' In the {region} {field},'
    fixture = {}
    def add(key, value, schema=None):
        args[key] = value
        props[key] = schema or {'type': 'string'}
    if family == 'weather_lookup':
        key = ('city', 'location', 'place')[variant % 3]
        city = ('Bengaluru', 'Pune', 'Kochi', 'Delhi', 'Jaipur', 'Patna')[i % 6]
        add(key, city)
        add('units', 'celsius', {'type': 'string', 'enum': ['celsius', 'fahrenheit']})
        prompt = f'{context} check the weather in {city} in Celsius.'
        fixture = {'temperature': 24 + i % 8, 'units': 'celsius', 'conditions': 'cloudy'}
        answer = f"The weather tool reports {fixture['temperature']} °C and cloudy skies in {city}."
    elif family == 'calendar_events':
        add(('date', 'day', 'on_date')[variant % 3], '2027-03-12')
        add('calendar', 'work')
        prompt = f'{context} show my work calendar events for 2027-03-12.'
        fixture, answer = {'events': [{'title': 'Design review', 'start': '10:00', 'timezone': 'Asia/Kolkata'}]}, 'Design review at 10:00 Asia/Kolkata.'
    elif family == 'search_docs':
        add(('query', 'keywords', 'search_text')[variant % 3], 'release checklist')
        add('limit', 3, {'type': 'integer', 'minimum': 1, 'maximum': 10})
        prompt = f'{context} find up to three documents matching “release checklist”.'
        fixture, answer = {'matches': [{'id': f'doc-{i}', 'title': 'Release checklist'}]}, f'Found “Release checklist” (doc-{i}).'
    elif family == 'sql_query':
        add(('query', 'sql', 'statement')[variant % 3], 'SELECT COUNT(*) AS total FROM orders')
        add('database', 'analytics')
        prompt = f'{context} run SELECT COUNT(*) AS total FROM orders on analytics.'
        fixture, answer = {'rows': [{'total': 120 + i}]}, f'{120 + i} orders.'
    elif family == 'currency_exchange':
        add(('amount', 'quantity', 'value')[variant % 3], 100 + i % 100, {'type': 'number', 'minimum': 0})
        add('base', 'USD'); add('quote', 'INR')
        amount = 100 + i % 100
        prompt = f'{context} use the exchange service to convert {amount} USD to INR.'
        fixture = {'converted': amount * 84, 'rate': 84, 'as_of': '2027-03-12T09:00:00Z'}
        answer = f"{amount * 84} INR at the returned rate of 84 INR/USD, as of 2027-03-12T09:00:00Z."
    elif family == 'file_info':
        path = f'/reports/review-{i}.txt'
        add(('path', 'file_path', 'filename')[variant % 3], path)
        prompt = f'{context} inspect the metadata for {path}.'
        fixture, answer = {'bytes': 2048 + i, 'kind': 'file'}, f'{2048 + i} bytes; regular file.'
    elif family == 'ticket_create':
        add(('title', 'summary', 'subject')[variant % 3], f'Fix export timeout {i}')
        add('priority', 'normal', {'type': 'string', 'enum': ['low', 'normal', 'high']})
        prompt = f'{context} create a normal-priority ticket titled “Fix export timeout {i}”.'
        fixture, answer = {'id': f'ISSUE-{i}', 'created': True}, f'Created ISSUE-{i}.'
    elif family == 'stock_quote':
        add(('symbol', 'ticker', 'instrument')[variant % 3], 'ACME')
        add('exchange', 'DEMO')
        prompt = f'{context} fetch the quote for ACME on DEMO.'
        fixture, answer = {'price': 125, 'currency': 'USD', 'as_of': '2027-03-12T09:00:00Z'}, 'ACME: 125 USD as of 2027-03-12T09:00:00Z.'
    else:
        add(('text', 'message', 'reminder')[variant % 3], f'Review draft {i}')
        add('at', '2027-03-12T16:00:00+05:30')
        prompt = f'{context} set a reminder “Review draft {i}” for 2027-03-12 at 16:00 +05:30.'
        fixture, answer = {'id': f'rem-{i}', 'scheduled': True}, 'Reminder set for 2027-03-12 at 16:00 +05:30.'
    mode = variant // 3
    if mode == 1:
        add('tags', ['review'], {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'uniqueItems': True})
        prompt += ' Use the tag review.'
    elif mode == 2:
        add('options', {'locale': 'en', 'detail': 'brief'}, {'type': 'object', 'properties': {
            'locale': {'const': 'en'}, 'detail': {'enum': ['brief', 'full']}},
            'required': ['locale', 'detail'], 'additionalProperties': False})
        prompt += ' Use English and brief detail in options.'
    elif mode == 3:
        add('request_id', f'req-{i}', {'type': 'string', 'pattern': '^req-[0-9]+$'})
        prompt += f' Use request ID req-{i}.'
    elif mode == 4:
        add('include_metadata', True, {'type': 'boolean'})
        prompt += ' Include metadata.'
    elif mode == 5:
        add('output', 'json', {'type': 'string', 'enum': ['json', 'text']})
        prompt += ' Request JSON output.'
    name = f'mcp.{region}.{family}_v{variant + 1}'
    schema = {'name': name, 'description': f'{family.replace("_", " ").capitalize()} in the {region} service.',
              'inputSchema': {'type': 'object', 'properties': props, 'required': list(props), 'additionalProperties': False}}
    return schema, args, prompt.strip(), fixture, answer


def _external_row(i):
    family, variant = FAMILIES[i % 9], (i // 9) % 18
    schema, args, prompt, result, answer = _external_spec(family, variant, i)
    return _row('tools_mcp_synthetic_fixture', [_user(prompt), _call(schema['name'], args),
        {'role': 'tool', 'name': schema['name'], 'content': result}, _answer(answer)], [schema])


def _operation_notes(i):
    schema = {'name': 'mcp.notes.manage', 'description': 'Save, retrieve or delete a session note.',
              'inputSchema': {'type': 'object', 'properties': {
                  'operation': {'enum': ['set', 'get', 'delete'], 'type': 'string'},
                  'key': {'type': 'string'}, 'value': {'type': 'string'}},
                  'required': ['operation', 'key'], 'additionalProperties': False,
                  'allOf': [{'if': {'properties': {'operation': {'const': 'set'}}},
                             'then': {'required': ['value']}}]}}
    server, messages = BuiltinMCPServer(), []
    key, value = f'project-{i}', f'review draft {i}'
    for op, prompt in (('set', f'Save note {key}: {value}'), ('get', f'Read my saved {key} note.'),
                       ('delete', f'Delete {key} now.')):
        args = {'operation': op, 'key': key}
        runtime = {'action': op, 'key': key}
        if op == 'set':
            args['value'] = runtime['value'] = value
        result = _execute(server, 'notes_store', runtime)
        messages += [_user(prompt), _call(schema['name'], args),
                     {'role': 'tool', 'name': schema['name'], 'content': result},
                     _answer(f'Saved {key}.' if op == 'set' else value if op == 'get' else 'Deleted.')]
    return _row('tools_operation_notes', messages, [schema])


def _clarification(i):
    schema, args, prompt, _, _ = _external_spec(FAMILIES[i % 9], (i // 9) % 18, i)
    # A lone explicit service request leaves the primary required argument absent.
    messages = [_user(f"Please use {schema['name']} in the {list(args.values())[0]} {list(args)[0]}."),
                _answer('Please provide ' + ', '.join(k for k in args if k != list(args)[0]) + '.')]
    if i % 5 == 0:
        cases = (
            ('Convert 75 kg.', 'Which unit should I convert 75 kg to?'),
            ('Save a note under shopping.', 'What should I save under shopping?'),
            ('Give me text statistics.', 'What text should I count?'),
            ('Calculate something for me.', 'What expression should I calculate?'),
            ('Delete a saved note.', 'Which note key should I delete?'),
        )
        prompt, response = cases[(i // 5) % len(cases)]
        return _row('tools_missing_required', [_user(prompt), _answer(response)], TOOLS)
    return _row('tools_missing_required', messages, [schema])


def _recovery(i):
    server = BuiltinMCPServer()
    key = f'absent-{i}'
    messages = [_user(f'What did I save under {key}?')]
    messages += _exchange(server, 'notes_store', {'action': 'get', 'key': key})[:-1]
    messages += [_answer(f'There is no saved note under {key}. What would you like to store?'),
                 _user(f'Save “meeting at {9 + i % 8}:00” under that key.')]
    messages += _exchange(server, 'notes_store', {'action': 'set', 'key': key, 'value': f'meeting at {9 + i % 8}:00'})
    if i % 2:
        messages = [_user(f'Calculate {10000 + i} / 0.')]
        messages += _exchange(server, 'calculate', {'expression': f'{10000 + i} / 0'})[:-1]
        messages += [_answer('Division by zero is undefined. What denominator did you intend?'),
                     _user('Use 25 instead.')]
        messages += _exchange(server, 'calculate', {'expression': f'{10000 + i} / 25'})
    return _row('tools_error_recovery', messages, TOOLS)


def _mixed(rng, i):
    namespace = ('', 'mcp.local.')[i % 2]
    server, messages = BuiltinMCPServer(), [_user(('Hi there!', 'Good morning!', 'Hello!')[i % 3]), _answer('Hello! How can I help?')]
    q, a = FACTS[1 + i % 4]
    messages += [_user(q), _answer(a)]
    expr = _expression(rng, i)
    messages += [_user(MENTAL_PROMPTS[i % 6].format(expr)), _mental(expr)]
    expr = f'{rng.randint(10001, 99999)} * {rng.randint(101, 999)} + {i + 15}'
    messages += [_user(f'Now calculate {expr} exactly.')] + _exchange(server, 'calculate', {'expression': expr}, namespace)
    f, t = UNIT_PAIRS[i % len(UNIT_PAIRS)]
    v = 1 + i % 200
    messages += [_user(f'Also convert {v} {f} to {t}.')] + _exchange(server, 'unit_convert', {'value': v, 'from_unit': f, 'to_unit': t}, namespace)
    q, a = FACTS[5 + i % 2]
    messages += [_user(q), _answer(a)]
    return _row('tools_mixed_six_turn', messages, _builtin_tools(namespace))


def _word_problem(rng, i):
    a, b, c = rng.randint(20, 120), rng.randint(5, 25), rng.randint(2, 8)
    k = i % 6
    if k == 0:
        q, expr = f'Hosting costs {a}, the domain {b}, and testing {c * 10}. What is the total?', f'{a} + {b} + {c * 10}'
        follow, expr2 = f'The hosting cost is actually {a + 10}. What is the revised total?', f'{a + 10} + {b} + {c * 10}'
    elif k == 1:
        q, expr = f'I buy {c} baskets, each with a book costing {a} and a pen costing {b}. What do I spend?', f'({a} + {b}) * {c}'
        follow, expr2 = 'If I buy one more identical basket, what is the total?', f'({a} + {b}) * {c + 1}'
    elif k == 2:
        q, expr = f'A bag costs {a * 10} with a {b}% discount. What is the sale price?', f'{a * 10} * (100 - {b}) / 100'
        follow, expr2 = f'Add a delivery fee of {c}. What do I pay?', f'{a * 10} * (100 - {b}) / 100 + {c}'
    elif k == 3:
        q, expr = f'A cyclist travels {a * c} km in {c} hours at a steady speed. What is the speed in km per hour?', f'{a * c} / {c}'
        follow, expr2 = f'At that speed, how far in {b} hours?', f'{a} * {b}'
    elif k == 4:
        q, expr = f'My budget is {a * 10}. I spend {b * c} on groceries and {a} on travel. How much remains?', f'{a * 10} - {b * c} - {a}'
        follow, expr2 = f'I receive a refund of {b}. How much remains now?', f'{a * 10} - {b * c} - {a} + {b}'
    else:
        q, expr = f'{c} friends split a bill of {a * c} equally. What does each pay?', f'{a * c} / {c}'
        follow, expr2 = f'The bill increases by {b * c}. What does each pay now?', f'({a * c} + {b * c}) / {c}'
    return _row('math_word_multiturn', [_user(q), _mental(expr), _user(follow), _mental(expr2)])


def _direct(rng, i):
    if i % 3 == 0:
        expr = _expression(rng, i)
        return _row('tools_abstain_mental', [_user(MENTAL_PROMPTS[i % 6].format(expr)), _mental(expr)], TOOLS)
    if i % 13 == 0:
        f, t = ('L', 'mL') if i % 2 else ('mL', 'L')
        return _row('tools_unsupported_units', [_user(f'Convert {i + 1} {f} to {t}.'),
            _answer(f'The available converter does not support {f} or {t}. '
                    f'Using 1 L = 1000 mL, the answer is {(i + 1) * 1000 if f == "L" else (i + 1) / 1000} {t}.')], TOOLS)
    q, a = FACTS[i % len(FACTS)]
    return _row('tools_abstain_general', [_user(q), _answer(a)], TOOLS)


def _decision_counts(rows):
    abstain = called = 0
    for row in rows:
        if not row['tools']:
            continue
        for prev, msg in zip(row['messages'], row['messages'][1:]):
            if prev['role'] == 'user' and msg['role'] == 'assistant':
                if msg.get('tool_call'):
                    called += 1
                else:
                    abstain += 1
    return abstain, called


def _pair(source, prompt, chosen, rejected, tools):
    return {'source': source, 'prompt_messages': deepcopy(prompt), 'chosen': deepcopy(chosen),
            'rejected': deepcopy(rejected), 'tools': deepcopy(tools)}


def build_tools_and_math_corpora(seed=42) -> tuple[list[dict], list[dict]]:
    """Build fixed-size corpora using an isolated RNG and fresh notes per session.

    A: 24k tools-off math + 4k tools-on mental + 6k two-turn word problems.
    B: 24k rows, including 4k six-turn sessions and 2k clarifications.
    C: 5k tool triggers + 5k abstentions + 6k exact arithmetic preferences.
    """
    rng = random.Random(seed)
    sft = []
    for source, n, tools in (('math_mental', 24000, None), ('math_mental_tools', 4000, TOOLS)):
        for i in range(n):
            expr = _expression(rng, i)
            sft.append(_row(source, [_user(MENTAL_PROMPTS[i % 6].format(expr)), _mental(expr)], tools))
    sft.extend(_word_problem(rng, i) for i in range(6000))
    tool_rows = [_mixed(rng, i) for i in range(4000)]
    tool_rows.extend(_clarification(i) for i in range(2000))
    tool_rows.extend(_direct(rng, i) for i in range(4000))
    tool_rows.extend(_builtin_row(rng, i) for i in range(8000))
    tool_rows.extend(_external_row(i) for i in range(5000))
    tool_rows.extend(_operation_notes(i) for i in range(500))
    tool_rows.extend(_recovery(i) for i in range(500))
    # Add natural no-call follow-ups to reach 46% decision-level abstention,
    # without dropping result summaries or altering the mandated row counts.
    abstain, called = _decision_counts(tool_rows)
    needed = round(called * 0.46 / 0.54) - abstain
    candidates = [r for r in tool_rows if r['source'] in ('tools_builtin', 'tools_mcp_synthetic_fixture')]
    for i in range(max(0, needed)):
        q, a = FACTS[i % len(FACTS)]
        candidates[i % len(candidates)]['messages'] += [_user(q), _answer(a)]
    sft.extend(tool_rows)
    dpo = []
    triggers = [r for r in tool_rows if r['messages'][1].get('tool_call')]
    for i in range(5000):
        row = triggers[i % len(triggers)]
        rejected = _answer('600' if i % 2 else '100 * 0.01 = 0.01 * 0.01 = 0.01 * 0.01')
        dpo.append(_pair('dpo_tool_trigger', row['messages'][:1], row['messages'][1], rejected, row['tools']))
    for i in range(5000):
        row = _direct(rng, i)
        wrong = _call('calculate', {'expression': '2 + 3'})
        dpo.append(_pair('dpo_tool_abstain', row['messages'][:1], row['messages'][1], wrong, row['tools']))
    for i in range(6000):
        # Every arithmetic preference includes an equal-precedence dependency.
        a, b, c = rng.randint(2, 30), rng.randint(2, 12), rng.choice((3, 7, 9))
        expr = f'({a + b} - {b}) * {b} / {c} + {i % 19}' if i % 2 else f'{a * b * c} / {b} / {c} - {i % 19}'
        chosen = _mental(expr)
        bad = _answer('<number>') if i % 3 == 0 else {
            'role': 'assistant', 'thought': f'1) Divide before multiplying; round intermediate fractions to integers.\n2) {b} / {c} = {b // c}',
            'content': str(Fraction(chosen['content']) + 1)}
        dpo.append(_pair('dpo_math_exact', [_user(MENTAL_PROMPTS[i % 6].format(expr))], chosen, bad, TOOLS if i % 2 else None))
    assert len(sft) == 58000 and len(dpo) == 16000
    return sft, dpo


def build_seed_conversations(seed=314159):
    """Curated coverage slices with independently executed builtin results."""
    rng, rows = random.Random(seed), []
    rows.extend(_builtin_row(rng, i) for i in range(128))
    rows.extend(_mixed(rng, i) for i in range(12))
    rows.extend(_clarification(i) for i in range(18))
    rows.extend(_recovery(i) for i in range(8))
    rows.extend(_operation_notes(i) for i in range(8))
    rows.extend(_word_problem(rng, i) for i in range(12))
    rows.extend(_external_row(i) for i in range(18))
    for i, expr in enumerate(REGRESSIONS):
        rows.append(_row('seed', [_user(MENTAL_PROMPTS[i % 6].format(expr)), _mental(expr)], TOOLS))
    # Dependent orchestration: read a note, then consume the returned expression.
    for i in range(8):
        server = BuiltinMCPServer()
        expr, key = f'{48392 + i} * 719 + 14505', f'quote-{i}'
        messages = [_user(f'Save the expression {expr} under {key}.')]
        messages += _exchange(server, 'notes_store', {'action': 'set', 'key': key, 'value': expr}, 'mcp.local.')
        messages += [_user(f'Read {key} and calculate the saved expression.')]
        messages += _exchange(server, 'notes_store', {'action': 'get', 'key': key}, 'mcp.local.')[:-1]
        messages += _exchange(server, 'calculate', {'expression': expr}, 'mcp.local.')
        rows.append(_row('seed', messages, _builtin_tools('mcp.local.')))
    for row in rows:
        row['source'] = 'codex_seed_tools'
        row['tools'] = row['tools'] or []
    return rows


def _exact(expr):
    """Independent AST/Fraction oracle, never float eval."""
    def visit(n):
        if isinstance(n, ast.Constant) and type(n.value) in (int, float):
            return Fraction(ast.get_source_segment(expr, n))
        if isinstance(n, ast.UnaryOp):
            return -visit(n.operand) if isinstance(n.op, ast.USub) else visit(n.operand)
        if isinstance(n, ast.BinOp):
            a, b = visit(n.left), visit(n.right)
            if isinstance(n.op, ast.Add): return a + b
            if isinstance(n.op, ast.Sub): return a - b
            if isinstance(n.op, ast.Mult): return a * b
            if isinstance(n.op, ast.Div): return a / b
            if isinstance(n.op, ast.Pow) and b.denominator == 1: return a ** int(b)
        raise ValueError('Unsupported oracle syntax')
    expr = expr.replace('^', '**')
    return visit(ast.parse(expr, mode='eval').body)


def _validate_input(schema, value):
    """Validate our generated subset; not a general-purpose JSON Schema engine."""
    import re
    types = {'object': dict, 'array': list, 'string': str, 'boolean': bool,
             'integer': int, 'number': (int, float)}
    if 'type' in schema:
        assert isinstance(value, types[schema['type']]), (schema, value)
        if schema['type'] in ('integer', 'number'):
            assert not isinstance(value, bool)
    if 'enum' in schema: assert value in schema['enum']
    if 'const' in schema: assert value == schema['const']
    if 'minimum' in schema: assert value >= schema['minimum']
    if 'maximum' in schema: assert value <= schema['maximum']
    if 'maxLength' in schema: assert len(value) <= schema['maxLength']
    if 'pattern' in schema: assert re.search(schema['pattern'], value)
    if isinstance(value, dict):
        assert set(schema.get('required', [])) <= value.keys()
        props = schema.get('properties', {})
        if schema.get('additionalProperties') is False: assert value.keys() <= props.keys()
        for key, item in value.items():
            if key in props: _validate_input(props[key], item)
    if isinstance(value, list):
        assert len(value) >= schema.get('minItems', 0)
        if schema.get('uniqueItems'): assert len(set(map(str, value))) == len(value)
        for item in value: _validate_input(schema.get('items', {}), item)
    for clause in schema.get('allOf', []):
        if 'if' in clause:
            try:
                _validate_input(clause['if'], value)
            except AssertionError:
                _validate_input(clause.get('else', {}), value)
            else:
                _validate_input(clause.get('then', {}), value)
        else:
            _validate_input(clause, value)


def validate_corpora(sft, dpo, *, tokenizer_samples=256):
    """Exhaustive arithmetic/schema/runtime checks; sampled chat roundtrips.

    Checks the JSON Schema subset used here; tiktoken is needed for roundtrips.
    No files are written.
    """
    from collections import Counter
    from ganesh_core.tokenizer import GaneshTokenizer

    maths = calls = 0
    checked_schemas = set()
    def check_messages(messages, tools):
        nonlocal maths, calls
        schemas = {s['name']: s.get('inputSchema', s.get('parameters')) for s in tools or []}
        for schema in schemas.values():
            key = json.dumps(schema, sort_keys=True)
            if key not in checked_schemas:
                assert schema.get('type') == 'object'
                assert set(schema.get('required', [])) <= schema['properties'].keys()
                checked_schemas.add(key)
        server = BuiltinMCPServer()
        for index, msg in enumerate(messages):
            if msg.get('thought') and msg['role'] == 'assistant' and not msg.get('tool_call'):
                # Each reduction must preserve the final exact value, and each
                # local equality must itself be exact (catches faulty rounding).
                expected = Fraction(msg['content'])
                for step in msg['thought'].splitlines():
                    equality, residual = step.split(': ', 1)[1].split(' -> ', 1)
                    left, right = equality.rsplit(' = ', 1)
                    assert _exact(left) == _exact(right), step
                    assert _exact(residual) == expected, step
                maths += 1
            if msg.get('tool_call'):
                call = msg['tool_call']; name, args = call['name'], call['arguments']
                assert name in schemas, name
                _validate_input(schemas[name], args)
                calls += 1
                if index + 1 < len(messages) and messages[index + 1]['role'] == 'tool':
                    result = messages[index + 1]
                    assert result['name'] == name
                    builtin = name.rsplit('.', 1)[-1]
                    if name == 'mcp.notes.manage':
                        builtin = 'notes_store'
                        args = {('action' if k == 'operation' else k): v for k, v in args.items()}
                    if builtin in {s['name'] for s in TOOLS}:
                        actual = _execute(server, builtin, args)
                        assert actual == result['content'], (actual, result)
                        assert type(actual) is type(result['content'])
    for row in sft:
        check_messages(row['messages'], row['tools'])
    for row in dpo:
        assert row['chosen'] != row['rejected']
        check_messages(row['prompt_messages'] + [row['chosen']], row['tools'])
    tokenizer = GaneshTokenizer()
    rng = random.Random(7)
    sample = rng.sample(sft, min(tokenizer_samples, len(sft)))
    for pair in rng.sample(dpo, min(tokenizer_samples, len(dpo))):
        sample.append({'messages': pair['prompt_messages'] + [pair['chosen']], 'tools': pair['tools']})
    for row in sample:
        encoded = tokenizer.encode_chat(row['messages'], tools=row['tools'])
        ids = encoded['input_ids'] + [tokenizer.eos_id]
        # encode_chat encodes thought and answer separately, so BPE token IDs
        # may differ after joining; decoded text and parsed fields must not.
        text = tokenizer.decode(ids, skip_special=False)
        assert tokenizer.decode(tokenizer.encode(text, allow_special=True), skip_special=False) == text
        assert len(encoded['input_ids']) == len(encoded['labels'])
        starts = [j for j, token in enumerate(ids) if token == tokenizer.special_id('<|assistant|>')]
        expected = [m for m in row['messages'] if m['role'] == 'assistant']
        assert len(starts) == len(expected)
        for start, msg in zip(starts, expected):
            end = ids.index(tokenizer.eos_id, start)
            parsed = tokenizer.parse_assistant_turn(ids[start + 1:end + 1])
            assert parsed['ended']
            for key in ('thought', 'content', 'tool_call'):
                if key in msg:
                    assert parsed.get(key) == msg[key], (key, parsed, msg)
    b_rows = [r for r in sft if r['source'].startswith('tools_')]
    abstain, called = _decision_counts(b_rows)
    return {'sft_rows': len(sft), 'dpo_rows': len(dpo), 'sft_sources': dict(Counter(r['source'] for r in sft)),
            'dpo_sources': dict(Counter(r['source'] for r in dpo)), 'exact_math_turns': maths,
            'valid_tool_calls': calls, 'distinct_input_schemas': len(checked_schemas),
            'tokenizer_roundtrip_rows': len(sample),
            'tool_decision_abstention': abstain / (abstain + called) if abstain + called else None}


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--validate', action='store_true')
    parser.add_argument('--seed', type=int, default=42)
    args = parser.parse_args()
    sft_rows, dpo_rows = build_tools_and_math_corpora(args.seed)
    print(json.dumps(validate_corpora(sft_rows, dpo_rows) if args.validate else
                     {'sft_rows': len(sft_rows), 'dpo_rows': len(dpo_rows)}, indent=2))
