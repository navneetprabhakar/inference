import random, json, collections
from pathlib import Path

root = Path("runs/knowledge")


def load(name):
    return [json.loads(l) for l in (root / (name + ".jsonl")).read_text().splitlines()]


models = ["base", "surgical", "candidate"]


def groups(label, exam, seen):
    d = collections.defaultdict(list)
    facts = collections.defaultdict(list)
    for row in load(label + "_graded"):
        q = exam[row["id"]]
        g = q["group"]
        res = row["responses"]
        c = row["checks"]
        d[g].append(int(all(c)))
        if g == "knowledge":
            facts[q["fact"]].append(c[0])
            d["knowledge" + str(q["mode"])].append(int(c[0]))
        if g == "memory":
            d["recall"].append(sum(c[-2:]) / 2)
        if g in ("clarify", "plain"):
            d["unwanted"].append(int(res[0]["kind"] != "text"))
        if g == "clarify":
            d["invented"].append(
                int("days" in (res[0].get("tool_call") or {}).get("arguments", {}))
            )
    for k, v in facts.items():
        d["consistent"].append(int(all(v)))
        d["prior" if exam[200 + 3 * k]["q"].casefold() in seen else "clean"].append(
            int(all(v))
        )
    return d


def main():
    exam = load("exam")
    seen = set(
        sum(json.loads((root / "leakage.json").read_text())["prior"].values(), [])
    )
    results = [groups(m, exam, seen) for m in models]
    r = random.Random(119)

    out = [
        "| Metric | Parent | Surgical | Pilot | Wins / losses vs parent | Change in points, 95% interval |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, k in [
        ("Arithmetic", "arithmetic"),
        ("Algebra with checked steps", "algebra"),
        ("Applied maths", "applied"),
        ("Fractions and percentages", "fractions"),
        ("Direct fact", "knowledge0"),
        ("Reworded fact", "knowledge1"),
        ("Fact after distraction", "knowledge2"),
        ("Correct in all three", "consistent"),
        ("All three, previous exact match", "prior"),
        ("All three, no previous match found", "clean"),
        ("Supported locker assignment", "supported"),
        ("Unknown locker assignment", "missing"),
        ("Complete five-turn conversation", "memory"),
        ("Recall after distraction", "recall"),
        ("Complete tool arguments", "call"),
        ("Clarifies missing duration", "clarify"),
        ("Answers without a call", "plain"),
        ("Unwanted or malformed calls (lower is better)", "unwanted"),
        ("Supplies missing days (lower is better)", "invented"),
    ]:
        a, b, c = [d[k] for d in results]
        n = len(a)
        direction = -1 if k in ("unwanted", "invented") else 1
        delta = [v - u for u, v in zip(a, c)]
        dist = sorted(sum(r.choices(delta, k=n)) * 100 / n for _ in range(5000))
        multi = 2 if k == "recall" else 1
        out.append(
            "| "
            + name
            + " | "
            + " | ".join(f"{int(sum(arr)*multi)}/{n*multi}" for arr in [a, b, c])
            + f" | {sum(z*direction>0 for z in delta)} / {sum(z*direction<0 for z in delta)} | {sum(delta)*100/n:+.1f} [{dist[125]:+.1f}, {dist[4874]:+.1f}] |"
        )
    print("\n".join(out))
    (root / "paired.md").write_text("\n".join(out) + "\n")


if __name__ == "__main__":
    main()
