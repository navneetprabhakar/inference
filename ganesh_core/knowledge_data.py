"""Construct the bounded local SFT experiment. No network access or model calls."""

import json, random, re, hashlib
from collections import Counter, defaultdict
from pathlib import Path
from ganesh_core.knowledge_sources import DATA, ROOT, guard
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import (
    verify_linear_steps,
    linear_solution,
    verify_math_turn,
    verify_state_snapshot_turn,
    validate_json_schema,
)

OUT = Path("runs/knowledge")
TOK = GaneshTokenizer()


def read(path):
    return [json.loads(s) for s in path.read_text().splitlines()]


def save(path, rows):
    guard()
    with path.open("w") as f:
        for row in rows:
            print(json.dumps(row, ensure_ascii=False), file=f)


def dialog(pairs):
    return [
        dict(role=role, content=text)
        for q, a in pairs
        for role, text in [("user", q), ("assistant", a)]
    ]


def schema(name, fields, description):
    return [
        dict(
            name=name,
            description=description,
            inputSchema=dict(
                type="object",
                properties={k: {"type": v} for k, v in fields.items()},
                required=list(fields),
                additionalProperties=False,
            ),
        )
    ]


def use(tool, args):
    assert validate_json_schema(args, tool[0]["inputSchema"])[0]
    return dict(role="assistant", tool_call=dict(name=tool[0]["name"], arguments=args))


def math_example(kind, r, val):
    a = r.randint(2, 16)
    b = r.randint(2, 49)
    x = r.randint(2, 39)
    lead = r.choice(
        ["Please calculate", "Evaluate", "Work out", "Find the value of", "Simplify"]
    )
    if kind == "algebra":
        x = r.choice([x, x, -x, 0 if r.random() < 0.15 else x])
        c = r.randint(1, 8) if r.random() < 0.35 else 0
        b *= r.choice([1, -1])
        d = a * x + b
        left = f"{a+c}x {b:+d}"
        right = f"{c}x {d:+d}" if c else str(d)
        eq = f"{left} = {right}" if r.random() < 0.75 else f"{right} = {left}"
        if val:
            eq = f"{a}x + {b if b>=0 else -b} + 2 = {a*x+abs(b)+2}"
        steps = [f"{a}x = {a*x}", f"x = {x}"]
        assert verify_linear_steps(eq, steps)
        q = (
            r.choice(
                [
                    "Solve",
                    "Solve for x",
                    "Show the algebra for",
                    "Isolate x in",
                    "Find the solution to",
                ]
            )
            + " "
            + eq
            + "."
        )
        return (
            q,
            f"Collect like terms on opposite sides: {steps[0]}. Divide both sides by {a}: {steps[1]}.",
        )
    if kind == "arithmetic":
        expr = r.choice(
            [
                f"{b} - {a} + {x}",
                f"{a} * ({x} + {b})",
                f"{x} + {b} * {a}",
                f"{x} - {b}",
                f"{a*x} / {a}",
                f"{a} * {b}",
                f"{x} + {b}",
                f"{a} * ({b} - {x}) + {a}",
            ]
        )
        if val:
            expr = f"({a} + {b}) * {x} - 1"
        from ganesh_core.verifiers import safe_eval_arithmetic

        answer = int(safe_eval_arithmetic(expr))
        q = f"{lead} {expr}."
    elif kind == "fractions":
        den = r.choice([2, 4, 5, 8, 10, 20, 25])
        num = r.randint(1, den - 1)
        if val:
            q = f"How much is {num} parts in {den} of {den*x}?"
        elif r.random() < 0.5:
            q = f"{lead} {num}/{den} of {den*x}."
        else:
            q = f"What is {100*num/den:g}% of {den*x}?"
        expr = f"{den*x} / {den} * {num}"
        answer = x * num
    else:
        item = r.choice(
            [
                "shells",
                "books",
                "stamps",
                "coins",
                "cards",
                "cans",
                "cups",
                "pens",
                "buttons",
                "pears",
                "tickets",
                "marbles",
            ]
        )
        n = x * a
        choices = [
            (
                f"There are {n} {item}. I give away {b if b<n else a}. How many remain?",
                f"{n} - {min(b,n-1) if b<n else a}",
                n - (b if b < n else a),
            ),
            (
                f"I have {a} bags with {x} {item} in each and {b} more loose ones. How many altogether?",
                f"{a} * {x} + {b}",
                n + b,
            ),
            (
                f"We split {n} {item} equally across {a} tables. How many per table?",
                f"{n} / {a}",
                x,
            ),
            (
                f"Pia has {b+x} {item} and Arun has {b} fewer. How many does Arun have?",
                f"{b+x} - {b}",
                x,
            ),
            (
                f"Each tin holds {a} {item}. How many tins will hold all {n+a-1} {item}?",
                f"({n+a-1} + {a-1}) // {a}",
                x + 1,
            ),
            (
                f"{n+a-1} {item} go into sets of {a}. How many complete sets?",
                f"{n+a-1} // {a}",
                x,
            ),
            (
                f"We start with {x+b} {item} and use {b}. After receiving {a} more, how many are left?",
                f"{x+b} - {b} + {a}",
                x + a,
            ),
            (
                f"A walk takes {a} hours and {b} minutes. How many minutes is that?",
                f"{a} * 60 + {b}",
                60 * a + b,
            ),
        ]
        q, expr, answer = r.choice(choices)
        if val:
            q, expr, answer = (
                f"A baker has {n+b} rolls. After selling {b} she divides the rest among {a} baskets. How many per basket?",
                f"({n+b} - {b}) / {a}",
                x,
            )
    ans = (
        f"{expr} = {answer}"
        if kind != "arithmetic" or r.random() < 0.55
        else str(answer)
    )
    assert verify_math_turn(
        dict(kind="text", ended=True, content=ans),
        expression=expr,
        expected_value=answer,
        check_intermediate_steps=False,
    )[0]
    return q, ans


def maths(kind, r, val):
    if kind == "calculator":
        tool = schema(
            "calculate",
            {"expression": "string"},
            "Evaluate an arithmetic expression exactly.",
        )
        a = r.randint(12000, 99000)
        b = r.randint(135, 943)
        c = r.randint(19, 760)
        expr = f"{a} * {b}"
        p = a * b
        msgs = []
        for q, e, result in [
            (
                (
                    f"Multiply {a} by {b}."
                    if not val
                    else f"What is the product of {b} and {a}?"
                ),
                expr,
                p,
            ),
            (f"Now subtract {c} from that.", f"{p} - {c}", p - c),
        ]:
            msgs.extend(
                [
                    dict(role="user", content=q),
                    use(tool, {"expression": e}),
                    dict(role="tool", name="calculate", content=str(result)),
                    dict(role="assistant", content=str(result)),
                ]
            )
        return msgs, tool
    if kind == "algebra" and r.random() < 0.05:
        a = r.randint(2, 99)
        b = r.randint(3, 99)
        eq = f"{a}x + {b} = {a}x + {b+r.randrange(2)}"
        return (
            dialog(
                [
                    (
                        f"Solve {eq}.",
                        (
                            "Every real x works."
                            if linear_solution(eq) == "all"
                            else "No solution. The same variable terms cancel and the constants differ."
                        ),
                    )
                ]
            ),
            None,
        )
    length = r.choices([1, 5, 19, 48], [0.45, 0.12, 0.32, 0.11])[0]
    pairs = [math_example(kind, r, val) for _ in range(length)]
    if kind == "algebra" and length > 1 and r.random() < 0.55:
        pairs[: r.randint(1, min(4, length - 1))] = [math_example("arithmetic", r, val)]
    return dialog(pairs), None


def conversation(i, r, val):
    tag = f'{"VX" if val else "BH"}-{i+100}'
    name = r.choice(
        [
            "Ari",
            "Pavel",
            "Ines",
            "Kei",
            "Luca",
            "Neel",
            "Ada",
            "Sam",
            "Jo",
            "Lisa",
            "Kiran",
        ]
    )
    tool = schema(
        "hold_bike" if val else "book_desk",
        {"code": "string", "hours": "integer"},
        "Reserve a bike for whole hours." if val else "Book a desk for whole hours.",
    )
    obj = "bike" if val else "desk"
    if i % 5 in (0, 1):
        hours = r.randint(2, 9)
        msgs = (
            dialog([(f"Book {obj} {tag}.", "For how many hours?")])
            if i % 5 == 0
            else []
        )
        q = f"{hours} hours." if msgs else f"Book {obj} {tag} for {hours} hours."
        return (
            msgs
            + [
                dict(role="user", content=q),
                use(tool, dict(code=tag, hours=hours)),
                dict(
                    role="tool",
                    name=tool[0]["name"],
                    content={"confirmed": True, "code": tag, "hours": hours},
                ),
                dict(
                    role="assistant",
                    content=f"Confirmed {obj} {tag} for {hours} hours.",
                ),
            ],
            tool,
        )
    other = r.choice(["Alex", "Nia", "Hugo", "Lynn", "Tara"])
    old, new, kept = r.sample(
        "blue red green brown white black purple silver gold yellow grey orange".split(),
        3,
    )
    item = (
        r.choice(
            ["bag", "book", "scarf", "ticket", "folder", "hat", "bike", "car", "mug"]
        )
        if not val
        else "jacket"
    )
    q, a = r.choice(
        [
            ("What does a thermometer measure?", "Temperature."),
            ("What is six plus two?", "Eight."),
            (
                "Who are you and who built you?",
                "I am ganesh-base, created by Navneet Prabhakar.",
            ),
            ("What is my home address?", "You have not given me your address."),
        ]
    )
    pairs = [
        (
            f"I am {name}. My {item} is {old} and {other} has a {kept} {item}. What colour is mine?",
            old,
        ),
        (f"Correction, mine is {new}.", f"Your {item} is {new}."),
        (q, a),
        (f"What colour is the {item} belonging to {other}?", kept),
        ("State my original and current colours.", f"Originally {old}, now {new}."),
    ]
    if i % 5 == 2:
        pairs[1:] = [
            (f"{other} and I swap. What colour do I have?", kept),
            ("We swap back. What do I have?", old),
            (
                "What is my name and what is yours?",
                f"You are {name}. I am ganesh-base.",
            ),
        ]
    else:
        assert verify_state_snapshot_turn(
            dict(kind="text", ended=True, content=pairs[1][1]),
            current_state={"colour": new},
            overwritten_old_values=[old],
        )[0]
    return dialog(pairs), tool if i % 2 else None


def filter_wiki(rows):
    for row in rows:
        title = row["title"]
        text = re.sub(r"\([^()]*[;,]\s*[;,][^()]*\)|\([;,][^()]*\)", "", row["text"])
        text = re.sub(r" +", " ", text).replace(" ,", ",").replace(" .", ".")
        if re.search(
            r'(?i)can (?:mean|refer)|may (?:mean|be:)|several meanings|following:|\bthumb\b|\bcurrently\b|^.{0,8} was born|\|\||\[|\]|\(\s*\)|\bredirects here|""|\bwhere can save|\bmay stand for',
            text,
        ):
            continue
        if title in (
            "Work",
            "Current",
            "Base",
            "Mercury",
            "Date",
            "One",
            "Two",
            "Three",
            "Spring",
            "Orange",
            "Mouse",
            "Bangalore",
        ):
            continue
        sentences = re.split(r"(?<=[.?!]) +(?=[A-Z])", text)
        short = sentences[0]
        if (
            len(short) < 34
            or len(short) > 410
            or not short.endswith(".")
            or not re.search(r"\b(is|are|was|were|has|means)\b", short)
        ):
            continue
        if not re.search(r"\b" + re.escape(title.split(" (")[0]) + r"\b", short, re.I):
            continue
        edits = {
            "Onion": "An onion is a plant whose edible bulb grows in layers.",
            "Orbit": "An orbit is the path an object follows around another body under gravity.",
            "Geometry": "Geometry is the branch of mathematics that studies shapes, sizes and positions.",
            "Alps": "The Alps are a mountain range in Europe.",
            "Polygon": "A polygon is a closed plane shape with straight sides.",
            "Kangaroo": "A kangaroo is a marsupial with powerful hind legs and a long tail.",
        }
        if title in edits:
            short = edits[title]
            sentences = [short]
        row["short"] = short
        row["lead"] = " ".join(sentences[:4])
        yield row


def inventory(seed):
    r = random.Random(seed)
    wiki = list(filter_wiki(read(DATA / "wiki.jsonl")))
    lists = defaultdict(list)
    for v in wiki:
        lists[v["topic"]].append(v)
    allrows = []
    for topic, n in dict(
        time=80, science=120, life=80, geography=100, society=60, objects=60
    ).items():
        r.shuffle(lists[topic])
        allrows.extend(lists[topic][:n])
    extras = [v for v in wiki if v not in allrows]
    r.shuffle(extras)
    allrows.extend(extras[: 500 - len(allrows)])
    assert len(allrows) == 500, len(allrows)
    r.shuffle(allrows)
    for i, row in enumerate(allrows):
        row["split"] = "train" if i < 400 else "val" if i < 450 else "reserve"
    save(DATA / "passages.jsonl", allrows)
    return allrows


def capitals():
    # Restrict to unambiguous, independently checked country/capital pairs.
    verified = dict(
        Japan="Tokyo",
        Canada="Ottawa",
        Australia="Canberra",
        Italy="Rome",
        France="Paris",
        Germany="Berlin",
        Portugal="Lisbon",
        Spain="Madrid",
        Nepal="Kathmandu",
        Bangladesh="Dhaka",
        Egypt="Cairo",
        China="Beijing",
        Greece="Athens",
        Kenya="Nairobi",
        Norway="Oslo",
        Denmark="Copenhagen",
        Chile="Santiago",
        Mexico="Mexico City",
        Brazil="Brasília",
        Argentina="Buenos Aires",
        Ireland="Dublin",
        Finland="Helsinki",
        Sweden="Stockholm",
        Belgium="Brussels",
        Austria="Vienna",
        Iceland="Reykjavík",
        India="New Delhi",
        Thailand="Bangkok",
    )
    for rec in json.loads((ROOT / "capitals.json").read_text())["results"]["bindings"]:
        name, capital = [rec[k + "Label"]["value"] for k in ("country", "capital")]
        if verified.get(name) == capital:
            yield name, capital, rec["country"]["value"]


# Original everyday transfer examples keyed to the parent's source split.
CAUSES = {
    "Evaporation": (
        "Why does washing dry even in a cool room?",
        "Liquid water leaves the cloth as water vapour. Evaporation can happen below the boiling point.",
    ),
    "Condensation": (
        "Why does a bathroom mirror fog up after a shower?",
        "Water vapour from the warm air cools on the mirror and turns into tiny liquid droplets.",
    ),
    "Gravity": (
        "Why does a dropped ball fall toward the ground?",
        "Earth pulls the ball towards its centre through gravity.",
    ),
    "Shadow": (
        "Why is it darker under a sunshade?",
        "The shade blocks much of the direct sunlight, though scattered light still reaches you.",
    ),
    "Friction": (
        "Why do wet tiles feel slippery?",
        "Water can reduce the friction between your shoes and the tiles, so they slide more easily.",
    ),
    "Reflection": (
        "Why can I see trees in a still pond?",
        "Light from the trees reflects off the smooth water and reaches your eyes.",
    ),
    "Refraction": (
        "Why can a straw in water look bent?",
        "Light changes direction as it passes from water to air. This shifts the apparent position of the submerged part.",
    ),
    "Ice": (
        "Does melting ice turn into a gas?",
        "Melting turns ice into liquid water. A change from liquid to gas is a separate process.",
    ),
    "Moon": (
        "Does the Moon produce its own visible light?",
        "The Moon looks bright because it reflects sunlight.",
    ),
    "Photosynthesis": (
        "How can a plant make food in sunlight?",
        "It uses light energy to make sugars from carbon dioxide and water through photosynthesis.",
    ),
    "Sound": (
        "Could two people talk through a vacuum without radios?",
        "No. Sound needs matter to carry vibrations. A vacuum has no such medium.",
    ),
    "Magnet": (
        "Will a magnet pick up every metal?",
        "No. Iron is strongly attracted to a magnet, while copper is not.",
    ),
    "Rain": (
        "How does rain fall from clouds?",
        "Small water droplets in clouds combine and grow until they are heavy enough to fall as rain.",
    ),
    "Light": (
        "Why do we see lightning before hearing thunder?",
        "Light travels through air much faster than sound.",
    ),
    "Seed": (
        "Why does a dry seed need water to germinate?",
        "Water allows the chemical processes needed for growth to begin.",
    ),
}


def knowledge(rows, r):
    # Each concept receives distinct tasks. No evaluation keys are read here.
    r.shuffle(rows)
    for v in rows:
        t = v["title"]
        short = v["short"]
        if t in CAUSES:
            yield dialog([CAUSES[t]]), [v["source"], "original explanation"]
        yield dialog([(f"Explain {t} briefly.", short)]), [v["source"]]
        masked = re.sub(
            r"\b" + re.escape(t.split(" (")[0]) + r"\b",
            "____",
            short,
            count=1,
            flags=re.I,
        )
        yield dialog([(f"Which topic completes this definition? {masked}", t)]), [
            v["source"]
        ]
        if len(v["lead"]) > len(short):
            yield dialog([(f"Teach me the basics of {t}.", v["lead"])]), [v["source"]]
    for _ in range(4):
        r.shuffle(rows)
        for i in range(0, len(rows) - 5, 6):
            group = rows[i : i + 6]
            choices = [v["title"] for v in group]
            r.shuffle(choices)
            pairs = []
            for j, v in enumerate(group):
                term = v["title"].split(" (")[0]
                masked = re.sub(
                    r"\b" + re.escape(term) + r"\b",
                    "___",
                    v["short"],
                    count=1,
                    flags=re.I,
                )
                if "___" not in masked:
                    continue
                question = (
                    "Match each definition to one of these terms: "
                    + ", ".join(choices)
                    + ". "
                    if not pairs
                    else "Next definition: "
                ) + masked
                pairs.append((question, v["title"]))
            if pairs:
                yield dialog(pairs), [v["source"] for v in group]
    for _ in range(8):
        r.shuffle(rows)
        for i in range(0, len(rows) - 2, 4):
            bundle = rows[i : i + 4]
            pairs = []
            for v in bundle:
                q = r.choice(
                    [
                        "Give a short definition of",
                        "Describe",
                        "What should I know about",
                        "Give an overview of",
                        "Explain the term",
                        "What can you tell me about",
                    ]
                )
                pairs.append(
                    (
                        f"{q} {v['title']}?",
                        v["lead"] if "definition" not in q else v["short"],
                    )
                )
            yield dialog(pairs), [v["source"] for v in bundle]


def evidence(books, r, val):
    r.shuffle(books)
    for i, b in enumerate(books):
        text = b["text"]
        if "<|" in text or len(TOK.encode(text)) > 1660:
            continue
        options = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+", text)
            if 65 <= len(s) <= 220 and re.fullmatch(r"[A-Z][\w ,’'\-]+\.", s)
        ]
        if not options:
            continue
        s = r.choice(options)
        head, tail = s.rsplit(" ", 1)
        if len(tail) < 4:
            continue
        q = f"Complete the sentence from the passage with the exact missing word.\n\n{text}\n\n{head} ____."
        yield dialog([(q, tail[:-1])]), [b["source"]]


def record_task(i, r, val):
    a, b = r.sample(range(10000, 99000), 2)
    item = "crate" if val else r.choice(["bag", "envelope", "carton", "parcel"])
    who, other = r.sample(
        [
            "Lin",
            "Anu",
            "Moe",
            "Dev",
            "Nell",
            "Rose",
            "Liam",
            "Vera",
            "Kim",
            "Jo",
            "Uma",
        ],
        2,
    )
    code = f"K-{a}"
    tag = f"{item} {i}"
    fact = f"{who} signed for {tag}."
    distract = f"{other} received {item} {i+2}, with code K-{b}."
    if i % 3 == 0:
        lines = [fact, f"The code on {tag} was {code}.", distract]
        ans = code
    elif i % 3 == 1:
        lines = [fact, distract]
        ans = f"The record does not give the code for {who}’s {item}."
    else:
        lines = [
            fact,
            distract,
            f"One slip says {tag} had code {code}. Another lists {tag} as K-{b+1}.",
        ]
        ans = "The slips disagree. I cannot establish a unique code."
    r.shuffle(lines)
    return dialog(
        [(" ".join(lines) + f" Which code was on the {item} received by {who}?", ans)]
    )


def lessons(rows, r):
    """Keep independent sessions separate. Build subject-specific revision rounds."""
    output = []
    pools = defaultdict(list)
    for row in rows:
        kind = row["source"]
        if kind not in (
            "knowledge",
            "evidence",
            "arithmetic",
            "applied",
            "fractions",
            "algebra",
        ) or (kind == "evidence" and row["refs"]):
            output.append(row)
            continue
        size = len(TOK.encode_chat(row["messages"])["input_ids"])
        if size >= 512:
            output.append(row)
            continue
        pools[kind].append((size, row))
    for kind, pool in pools.items():
        r.shuffle(pool)
        while pool:
            target = 1540 if r.random() < 0.28 else 675
            group = []
            total = 0
            used = set()
            for j in range(len(pool) - 1, -1, -1):
                n, row = pool[j]
                refs = set(row["refs"])
                if refs & used:
                    continue
                group.append(row)
                pool.pop(j)
                used.update(refs)
                total += n
                if total >= target:
                    break
            output.append(
                dict(
                    source=kind,
                    messages=[m for row in group for m in row["messages"]],
                    tools=None,
                    refs=sorted(used),
                )
            )
    return output


def build():
    guard()
    seed = 43691
    inventory_rows = inventory(seed)
    books = read(DATA / "books.jsonl")
    exam = read(OUT / "exam.jsonl")
    excluded = {
        s.strip().casefold()
        for x in exam
        for s in ([x["q"]] if "q" in x else [q for q, _ in x["turns"]])
    }
    seen = set()
    stats = {}
    lineage = []
    for split in ("val", "train"):
        val = split == "val"
        r = random.Random(seed + val)
        data = []
        counts = Counter()
        skipped = Counter()
        bucket = Counter()
        sizes = []
        supervised = 0

        def add(kind, msgs, tools=None, refs=()):
            nonlocal supervised
            key = tuple(
                m["content"].strip().casefold() for m in msgs if m["role"] == "user"
            )
            if key in seen or excluded.intersection(key) or len(set(key)) != len(key):
                skipped["duplicate_or_exam"] += 1
                return False
            enc = TOK.encode_chat(msgs, tools=tools)
            n = len(enc["input_ids"])
            if n > 4096 or n > limit - counts[kind]:
                skipped["length_or_budget"] += 1
                return False
            seen.add(key)
            counts[kind] += n
            supervised += sum(x != -100 for x in enc["labels"])
            bucket["short" if n < 512 else "medium" if n < 1536 else "long"] += 1
            data.append(dict(source=kind, messages=msgs, tools=tools, refs=refs))
            sizes.append(n)
            return True

        for kind, budget in dict(
            arithmetic=80000,
            algebra=120000,
            applied=120000,
            fractions=40000,
            calculator=40000,
            conversation=150000,
            knowledge=300000,
            evidence=150000,
        ).items():
            limit = budget // 8 if val else budget
            if kind == "knowledge":
                concepts = [v for v in inventory_rows if v["split"] == split]
                for name, capital, url in capitals():
                    if name in [v["title"] for v in concepts]:
                        add(
                            kind,
                            dialog(
                                [
                                    (f"Name the capital of {name}.", capital),
                                    (
                                        f"Which country has {capital} as its capital?",
                                        name,
                                    ),
                                ]
                            ),
                            refs=[url],
                        )
                for msgs, refs in knowledge(concepts, r):
                    add(kind, msgs, refs=refs)
                    if limit - counts[kind] < 80:
                        break
                if limit - counts[kind] > 500:
                    raise ValueError((kind, limit, counts))
            elif kind == "evidence":
                eligible = [
                    b
                    for b in books
                    if int(hashlib.sha256(b["source"].encode()).hexdigest(), 16) % 10
                    in ([8] if val else range(8))
                ]
                for msgs, refs in evidence(eligible, r, val):
                    add(kind, msgs, refs=refs)
                    if counts[kind] >= limit * 0.55:
                        break
                for i in range(5000):
                    if limit - counts[kind] < 100:
                        break
                    add(kind, record_task(i, r, val))
            else:
                for i in range(10000):
                    if limit - counts[kind] < (
                        245
                        if kind == "calculator"
                        else 130 if kind == "conversation" else 65
                    ):
                        break
                    msgs, tool = (
                        conversation(i, r, val)
                        if kind == "conversation"
                        else maths(kind, r, val)
                    )
                    add(kind, msgs, tool)
            print(split, kind, counts[kind], flush=True)
        target = 125000 if val else 1000000
        # Fill only the residual rounding gap with short independent arithmetic.
        kind = "arithmetic"
        limit = counts[kind] + target - sum(counts.values())
        for _ in range(3000):
            if limit - counts[kind] < 10:
                break
            add(kind, dialog([math_example(kind, r, val)]))
        data = lessons(data, r)
        sizes = [
            len(TOK.encode_chat(x["messages"], tools=x["tools"])["input_ids"])
            for x in data
        ]
        assert max(sizes) <= 4096 and sum(sizes) == sum(counts.values())
        bucket = Counter(
            "short" if n < 512 else "medium" if n < 1536 else "long" for n in sizes
        )
        r.shuffle(data)
        assert target - 50 <= sum(counts.values()) <= target
        save(DATA / "sft" / (split + ".jsonl"), data)
        stats[split] = dict(
            rows=len(data),
            tokens=sum(counts.values()),
            supervised=supervised,
            by_category=counts,
            skipped=skipped,
            lengths=bucket,
            max_length=max(sizes),
        )
        if not val:
            audit = []
            for cats in [
                ["arithmetic", "algebra", "applied", "fractions", "calculator"],
                ["knowledge"],
                ["evidence"],
                ["conversation"],
            ]:
                audit.extend(r.sample([x for x in data if x["source"] in cats], 25))
            save(OUT / "sample.jsonl", audit)
        lineage.extend(
            dict(split=split, index=j, category=x["source"], parents=x["refs"])
            for j, x in enumerate(data)
        )
    save(DATA / "groups.jsonl", lineage)
    (OUT / "audit.json").write_text(json.dumps(stats, indent=2))
    print(stats)


if __name__ == "__main__":
    build()
