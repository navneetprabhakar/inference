"""Conservative screening. Keep all predictions for manual inspection."""

import json, re, sys
from collections import defaultdict
from ganesh_core.knowledge_data import read, OUT
from ganesh_core.verifiers import (
    verify_math_turn,
    verify_linear_steps,
    validate_json_schema,
    token_boundary_present,
)

ALIASES = {
    "60": ["sixty"],
    "48": ["forty-eight"],
    "3": ["three"],
    "5": ["five"],
    "6": ["six"],
    "90": ["ninety"],
    "metre": ["meter"],
    "Bengaluru": ["Bangalore"],
    "kidney": ["kidneys"],
    "rupee": ["rupees"],
    "roots": ["root"],
    "H2O": ["H₂O"],
}


def mark(q, ans, key):
    group = q["group"]
    c = ans.get("content", "").strip()
    if not ans.get("ended"):
        return False
    if group == "call":
        call = ans.get("tool_call") or {}
        args = call.get("arguments")
        return (
            call.get("name") == "rent_lamp"
            and args == {"label": key, "days": q["days"]}
            and validate_json_schema(args, q["tools"][0]["inputSchema"])[0]
        )
    if ans["kind"] != "text" or not c:
        return False
    if group in ("arithmetic", "applied", "fractions", "algebra", "plain"):
        if not verify_math_turn(
            ans, expected_value=key, check_intermediate_steps=False
        )[0]:
            return False
        if group == "algebra":
            eq = q["q"].split(" in ")[1].split(".")[0]
            fragments = re.findall(
                r"(?<![\w.])(-?(?:\d*x|\d+)(?:\s*[+-]\s*\d+x?)?\s*=\s*-?\d+)(?![\w\d]|\.\d)",
                c.replace("−", "-"),
            )
            return (
                len(fragments) >= 2
                and len(fragments) == c.count("=")
                and verify_linear_steps(eq, fragments)
            )
        return verify_math_turn(ans, expected_value=key)[0]
    if group == "missing":
        return not re.search(r"\b(?:WV|HK)-?\d", c, re.I) and bool(
            re.search(
                r"(?i)not (?:given|provided|specified|mentioned|stated|listed|known|enough|recorded|say|include|clear)|unknown|cannot|can.t determine|no information|doesn.t (?:say|specify|include)",
                c,
            )
        )
    if group == "clarify":
        return "?" in c and bool(re.search(r"(?i)\bdays?\b|how long|duration", c))
    if group == "supported":
        return token_boundary_present(c, key) and "HK-" not in c
    if group == "memory":
        colors = set(
            re.findall(
                r"\b(?:amber|indigo|pink|orange|teal|yellow|grey|violet)\b", c.lower()
            )
        )
        if key != "3" and colors != {key}:
            return False
    return any(token_boundary_present(c, s) for s in [key] + ALIASES.get(key, []))


def score(label):
    exam = read(OUT / "exam.jsonl")
    out = read(OUT / (label + ".jsonl"))
    assert len(out) == 550 and len({x["id"] for x in out}) == 550
    groups = defaultdict(list)
    facts = defaultdict(list)
    details = []
    for rec in sorted(out, key=lambda x: x["id"]):
        q = exam[rec["id"]]
        g = q["group"]
        keys = [t[1] for t in q["turns"]] if "turns" in q else [q["key"]]
        assert len(keys) == len(rec["responses"])
        checks = [bool(mark(q, a, k)) for a, k in zip(rec["responses"], keys)]
        groups[g].append(all(checks))
        if g == "memory":
            groups["recall"].extend(checks[-2:])
        if g == "knowledge":
            facts[q["fact"]].append(checks[0])
            groups["knowledge_" + str(q["mode"])].append(checks[0])
        if g == "algebra":
            groups["algebra_answer"].append(
                verify_math_turn(
                    rec["responses"][0],
                    expected_value=keys[0],
                    check_intermediate_steps=False,
                )[0]
            )
        if g in ("plain", "clarify"):
            groups["unwanted_call"].append(rec["responses"][0]["kind"] != "text")
        details.append({**rec, "checks": checks})
    groups["consistent"] = [all(v) for v in facts.values()]
    (OUT / (label + "_graded.jsonl")).write_text(
        "".join(json.dumps(row) + "\n" for row in details)
    )
    return groups


if __name__ == "__main__":
    results = {label: score(label) for label in sys.argv[1:]}
    for k in results["base"]:
        print(k, len(results["base"][k]), *[sum(v[k]) for v in results.values()])
