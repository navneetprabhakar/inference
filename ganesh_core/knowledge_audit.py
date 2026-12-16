"""Record exact matches and cross-split Jaccard similarity on five-word shingles."""

import json, re
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path("datasets/knowledge")
OUT = Path("runs/knowledge")


def read(path):
    with path.open() as f:
        for line in f:
            yield json.loads(line)


def inputs(row):
    return tuple(
        " ".join(str(m.get("content", "")).casefold().split())
        for m in row.get("messages", [])
        if m.get("role") == "user"
    )


def shingles(prompts):
    words = re.findall(r"\w+|[-+*/=]", " ".join(prompts))
    return set(zip(*(words[k:] for k in range(5))))


def audit():
    split = {s: list(read(ROOT / "sft" / (s + ".jsonl"))) for s in ["train", "val"]}
    train, val = ([inputs(row) for row in split[s]] for s in ["train", "val"])
    tst = {
        " ".join(q.lower().split())
        for row in read(OUT / "exam.jsonl")
        for q in ([row["q"]] if "q" in row else [t[0] for t in row["turns"]])
    }
    collision = set(train) & set(val)
    near = []
    index = defaultdict(list)
    dev = list(map(shingles, val))
    for j, grams in enumerate(dev):
        for g in grams:
            index[g].append(j)
    for i, p in enumerate(train):
        grams = shingles(p)
        for j, n in Counter(j for g in grams for j in index.get(g, ())).items():
            score = n / (len(grams) + len(dev[j]) - n)
            if score >= 0.8:
                near.append((i, j, round(score, 3)))
    prior = {}
    for folder in Path("datasets").glob("sft*/train.jsonl"):
        seen = set()
        for row in read(folder):
            seen.update(tst.intersection(inputs(row)))
        prior[str(folder)] = sorted(seen)
    sources = Counter(
        (
            "OpenStax"
            if src.startswith("raw_data")
            else (
                "Wikidata"
                if "wikidata.org" in src
                else "Wikipedia" if "wikipedia.org" in src else "original"
            )
        )
        for row in split["train"]
        for src in set(row["refs"])
    )
    result = dict(
        source_mentions=sources,
        exact_conversation_overlap=len(collision),
        near=near,
        exam_overlap=sorted(tst.intersection(q for p in train for q in p)),
        prior=prior,
    )
    (OUT / "leakage.json").write_text(json.dumps(result, indent=2))
    print(len(collision), len(near), result["exam_overlap"], sources)
    assert not collision and not result["exam_overlap"]


if __name__ == "__main__":
    audit()
