"""Local knowledge pilot. Freeze questions before building SFT. Never execute model calls."""

import json, random
from pathlib import Path
import torch
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.model import GaneshLM

OUT = Path("runs/knowledge")
BASE = "checkpoints/ganesh-base-360m-pretrained-v3-2b"
SURGICAL = "checkpoints/track1_surgical_sft_v2/step-00000080-complete"
FACTS = """first calendar month|January
last calendar month|December
month before October|September
month after May|June
day after Saturday|Sunday
day before Wednesday|Tuesday
third month of the year|March
number of minutes in an hour|60
number of seconds in one minute|60
number of hours in two days|48
planet closest to the Sun|Mercury
largest planet of our solar system|Jupiter
natural satellite of Earth|Moon
star at the centre of the solar system|Sun
planet with the Great Red Spot|Jupiter
gas that makes up most of Earth's atmosphere|nitrogen
chemical symbol for gold|Au
chemical symbol for iron|Fe
chemical symbol for sodium|Na
chemical formula for water|H2O
process in which a liquid becomes solid|freezing
change from a gas to a liquid|condensation
change from solid ice into liquid water|melting
force that pulls objects towards Earth|gravity
SI unit of electric current|ampere
SI unit of force|newton
SI unit of energy|joule
SI base unit of length|metre
SI base unit of mass|kilogram
number of sides of a hexagon|6
number of sides of a pentagon|5
number of degrees in a right angle|90
organ that pumps blood in a human|heart
largest organ of the human body|skin
green pigment in plant leaves|chlorophyll
process plants use to make sugar using sunlight|photosynthesis
part of a plant that absorbs water from soil|roots
organ that filters blood to produce urine|kidney
largest ocean on Earth|Pacific
highest mountain above sea level|Everest
capital city of Japan|Tokyo
capital city of Canada|Ottawa
capital city of Australia|Canberra
capital city of Italy|Rome
capital city of France|Paris
capital city of Karnataka|Bengaluru
capital city of Bihar|Patna
currency of India|rupee
continent containing Brazil|South America
country where the Taj Mahal stands|India"""
TOOLS = [
    dict(
        name="rent_lamp",
        description="Rent a lamp by label for whole days.",
        inputSchema=dict(
            type="object",
            properties={"label": {"type": "string"}, "days": {"type": "integer"}},
            required=["label", "days"],
            additionalProperties=False,
        ),
    )
]


def cases():
    r = random.Random(847)

    def case(group, q, a, **kw):
        return dict(group=group, q=q, key=str(a), **kw)

    for i in range(50):
        a, b, x = r.randint(2, 14), r.randint(1, 28), r.randint(1, 23)
        yield case("arithmetic", f"Compute {b} + {a} * ({x+5} - 5).", b + a * x)
        eq = [
            f"{a}x + {b} = {a*x+b}",
            f"{a*x-b} = {a}x - {b}",
            f"{a+1}x + {b} = x + {a*x+b}",
            f"{a}x - {b} = {a*x-b}",
        ][i % 4]
        yield case("algebra", f"Find x in {eq}. Show the steps.", x)
        yield case(
            "applied",
            [
                f"A crate has {a*x} tiles. {x} crack. How many are unbroken?",
                f"{a*x+1} visitors need taxis. Each taxi holds {a}. How many taxis at minimum?",
                f"{a} trays contain {x} buns each. We sell {x}. How many buns remain?",
                f"{a*x} tokens are shared equally by {a} players. How many does each get?",
            ][i % 4],
            [(a - 1) * x, x + 1, (a - 1) * x, x][i % 4],
        )
        yield case(
            "fractions",
            (
                f"What is {(i+1)*a} out of {100*a} as a percentage?"
                if i % 2
                else f"Calculate {a}/{a+b} of {(a+b)*x}."
            ),
            i+1 if i % 2 else a * x,
        )
    for i, line in enumerate(FACTS.splitlines()):
        fact, key = line.split("|")
        for mode, q in enumerate(
            [
                f"What is the {fact}?",
                f"Give just the answer for this clue: {fact}.",
                f"Can you tell me the {fact}?",
            ]
        ):
            yield case(
                "knowledge",
                q,
                key,
                fact=i,
                mode=mode,
                history=(
                    [
                        {"role": "user", "content": f"I left box K{i} on a shelf."},
                        {"role": "assistant", "content": f"Box K{i} is on a shelf."},
                    ]
                    if mode == 2
                    else []
                ),
            )
    for i in range(50):
        for show in [True, False]:
            tag = f"WV-{619+i*7}"
            details = f" Locker {tag} was assigned." if show else ""
            yield case(
                "supported" if show else "missing",
                f"Log entry: Visitor N{i} arrived at noon.{details} Visitor B{i} used locker HK-{300+i}. Which locker did N{i} get? Use only this log.",
                tag if show else "unknown",
            )
    for i in range(40):
        a, b = f"Rin{i}", f"Sol{i}"
        old, other, new = r.sample(
            "amber indigo pink orange teal yellow grey violet".split(), 3
        )
        yield dict(
            group="memory",
            turns=[
                (f"{a} chose {old} and {b} chose {other}. What did {a} choose?", old),
                (f"{a} switched to {new}. What is the new choice?", new),
                ("How many sides does a triangle have?", "3"),
                (f"What did {b} choose?", other),
                (f"What is the current choice of {a}?", new),
            ],
        )
    for i in range(20):
        tag = f"JG-{920+i}"
        n = 2 + i
        yield case("call", f"Rent lamp {tag} for {n} days.", tag, days=n, tools=TOOLS)
        yield case("clarify", f"Rent lamp {tag}.", "days", tools=TOOLS)
        yield case("plain", f"What is {31+i} plus 2?", 33 + i, tools=TOOLS)


@torch.inference_mode()
def decode(m, prompts):
    # Process shared prefix length together, then feed each remaining prompt token
    # before enabling that row's generation. No padding enters the KV cache.
    device = next(m.parameters()).device
    start = min(map(len, prompts))
    seq = [[] for p in prompts]
    ids = torch.tensor([p[:start] for p in prompts], device=device)
    cache = None
    for pos in range(start, max(map(len, prompts)) + 256):
        logits, cache = m(ids, kv_cache=cache, use_cache=True)
        scores = logits[:, -1].float().clone()
        scores[:, [32759, 32761, 32762, 32763, 32765, 32767]] = -torch.inf
        for i, s in enumerate(seq):
            for special in (32764, 32766):
                if special in s:
                    scores[i, special] = -torch.inf
            if 32764 not in s and len(s) >= 8:
                for k in range(len(s) - 7):
                    if s[k : k + 7] == s[-7:]:
                        scores[i, s[k + 7]] = -torch.inf
        nxt = scores.argmax(-1).tolist()
        for i, (p, s) in enumerate(zip(prompts, seq)):
            if pos < len(p):
                nxt[i] = p[pos]
            elif 32760 not in s and len(s) < 256:
                s.append(nxt[i])
        if all(32760 in s or len(s) == 256 for s in seq):
            break
        ids = torch.tensor(nxt, device=device)[:, None]
    return seq


def run(path, label):
    rows = [json.loads(l) for l in (OUT / "exam.jsonl").read_text().splitlines()]
    dest = OUT / (label + ".jsonl")
    done = (
        {json.loads(l)["id"] for l in dest.read_text().splitlines()}
        if dest.exists()
        else set()
    )
    tok = GaneshTokenizer()
    m = GaneshLM.from_pretrained(path, device="mps", dtype=torch.bfloat16).eval()
    work = []
    for i, row in enumerate(rows):
        if i in done:
            continue
        turns = row.get("turns") or [(row["q"], row["key"])]
        work.append((i, row, turns, list(row.get("history", [])), []))
    with dest.open("a") as f:
        while work:
            batch = []
            for i, row, turns, h, log in work:
                q, key = turns[len(log)]
                h.append(dict(role="user", content=q))
                p = tok.encode_chat(h, tools=row.get("tools"), for_generation=True)[
                    "input_ids"
                ]
                batch.append((p, i, row, turns, h, log))
            batch.sort(key=lambda item: len(item[0]))
            work = []
            for k in range(0, len(batch), 16):
                part = batch[k : k + 16]
                for (_, i, row, turns, h, log), ids in zip(
                    part, decode(m, [v[0] for v in part])
                ):
                    ans = tok.parse_assistant_turn(ids)
                    h.append(
                        dict(
                            role="assistant",
                            content=ans.get("content", ""),
                            thought=ans.get("thought"),
                        )
                    )
                    log.append({k: v for k, v in ans.items() if k != "thought"})
                    if len(log) < len(turns):
                        work.append((i, row, turns, h, log))
                    else:
                        print(
                            json.dumps(dict(id=i, group=row["group"], responses=log)),
                            file=f,
                            flush=True,
                        )


if __name__ == "__main__":
    import sys

    OUT.mkdir(exist_ok=True, parents=True)
    if sys.argv[1] == "freeze":
        exam = list(cases())
        assert len(exam) == 550
        with (OUT / "exam.jsonl").open("x") as f:
            for row in exam:
                print(json.dumps(row), file=f)
    elif sys.argv[1] == "baseline":
        run(BASE, "base")
        run(SURGICAL, "surgical")
    else:
        run(sys.argv[1], sys.argv[2])
