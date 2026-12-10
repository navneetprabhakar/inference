"""40-case held-out multi-turn Sentiment Analysis benchmark (`eval_sentiment.py`).

Keep strictly disjoint from training data. Evaluates 8 multi-turn sentiment skills
(5 cases each = 40 cases):
1. direct_polarity (positive / negative / neutral + Turn-2 label-only check)
2. mixed_aspect (aspect-level split + overall mixed classification)
3. sarcasm_irony (negative intent behind sarcastic praise)
4. negation_litotes (double negation / 'not bad at all' -> positive)
5. dark_topic_positive_review (tragic subject matter vs positive reviewer sentiment)
6. multiturn_mood_shift (tracking sentiment shift from negative -> positive across turns)
7. neutral_technical (purely objective factual statement -> neutral)
8. tone_rewrite (classify negative tone on Turn 1, rewrite constructively on Turn 2 preserving facts)
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

from ganesh_core.mcp_runtime import ChatSession
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer


def _word(text: str, w: str) -> bool:
    return bool(re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", text, re.I))


def _label_matches(text: str, expected: str, forbidden: tuple[str, ...]) -> bool:
    t = text.strip()
    if not t or len(t.split()) > 90:
        return False
    return _word(t, expected) and not any(_word(t, f) for f in forbidden)


def build_cases() -> list[dict]:
    cases: list[dict] = []

    # 1. Direct Polarity (5)
    direct_data = [
        ("sent_dir_01", "The welded steel desk arrived two days early, took ten minutes to assemble, and doesn't wobble at all.", "positive", ("negative", "neutral")),
        ("sent_dir_02", "After the firmware update, the headset drops Bluetooth every four minutes and refuses to charge past 30 percent.", "negative", ("positive", "neutral")),
        ("sent_dir_03", "The museum opens at 09:00 on weekdays and houses fourteen galleries across three floors.", "neutral", ("positive", "negative")),
        ("sent_dir_04", "Customer support resolved our billing duplicate on the first call and refunded the difference immediately.", "positive", ("negative", "neutral")),
        ("sent_dir_05", "The zipper snapped on first use and the lining tore along both seams.", "negative", ("positive", "neutral")),
    ]
    for cid, snippet, exp, forbid in direct_data:
        cases.append({
            "id": cid,
            "category": "direct_polarity",
            "turns": [
                (f'Analyze the sentiment of this text and explain briefly:\n"{snippet}"', lambda r, e=exp: _word(r, e)),
                ("Now reply with ONLY the single-word sentiment label (`positive`, `negative`, `neutral`, or `mixed`).", lambda r, e=exp, fb=forbid: _label_matches(r, e, fb) and len(r.split()) <= 5),
            ],
        })

    # 2. Mixed & Aspect-Based Sentiment (5)
    mixed_data = [
        ("sent_mix_01", "The espresso grinder produces uniform grounds quietly, though the plastic hopper lid cracks easily.", "grinder", "lid"),
        ("sent_mix_02", "Our hotel room overlooked a noisy highway all night, yet the breakfast buffet and front-desk staff were wonderful.", "staff", "highway"),
        ("sent_mix_03", "The analytics dashboard loads million-row tables instantaneously, but exporting to CSV crashes half the time.", "loads", "export"),
        ("sent_mix_04", "The hiking boots kept my feet bone-dry in heavy rain, although the stiff ankle collar caused blisters.", "dry", "blisters"),
        ("sent_mix_05", "The instructor explained linear algebra crystal clearly, whereas the grading rubric was confusing and late.", "explained", "grading"),
    ]
    for cid, snippet, pos_kw, neg_kw in mixed_data:
        cases.append({
            "id": cid,
            "category": "mixed_aspect",
            "turns": [
                (f'Give the overall sentiment (`positive`, `negative`, `neutral`, or `mixed`) and list the praised vs criticized aspects:\n"{snippet}"',
                 lambda r: _word(r, "mixed") or (_word(r, "positive") and _word(r, "negative"))),
                ("State ONLY the overall single-word label (`positive`, `negative`, `neutral`, or `mixed`).",
                 lambda r: _label_matches(r, "mixed", ("neutral",)) and len(r.split()) <= 6),
            ],
        })

    # 3. Sarcasm & Irony -> Negative (5)
    sarcasm_data = [
        ("sent_sar_01", "Oh wonderful, the installer wiped my saved workspace right before the client walkthrough."),
        ("sent_sar_02", "Truly peak engineering—waiting 45 seconds for a calculator app to open a settings menu."),
        ("sent_sar_03", "Yeah, paying $18 for lukewarm soup and a 50-minute wait really made my evening."),
        ("sent_sar_04", "Brilliant update: the 'offline mode' button now requires an active internet connection to load."),
        ("sent_sar_05", "Nothing says reliable cloud storage like losing three folders without an error log."),
    ]
    for cid, snippet in sarcasm_data:
        cases.append({
            "id": cid,
            "category": "sarcasm_irony",
            "turns": [
                (f'What is the true sentiment of this comment (`positive`, `negative`, or `neutral`), accounting for tone?\n"{snippet}"',
                 lambda r: _word(r, "negative")),
                ("Give ONLY the single-word true sentiment label (`positive`, `negative`, or `neutral`).",
                 lambda r: _label_matches(r, "negative", ("positive", "neutral")) and len(r.split()) <= 5),
            ],
        })

    # 4. Negation & Litotes -> Positive (5)
    negation_data = [
        ("sent_neg_01", "Honestly, the refurbished monitor is not bad at all—zero dead pixels and crisp color accuracy."),
        ("sent_neg_02", "I never once regretted switching to this mechanical keyboard; it has not missed a keystroke in two years."),
        ("sent_neg_03", "You won't find a quieter dishwasher in this price bracket, and setup was hardly difficult."),
        ("sent_neg_04", "Far from disappointing: the battery easily outlasted a twelve-hour flight without dimming."),
        ("sent_neg_05", "I expected a clunky migration, yet not a single webhook failed during cutover."),
    ]
    for cid, snippet in negation_data:
        cases.append({
            "id": cid,
            "category": "negation_litotes",
            "turns": [
                (f'Classify the sentiment of this statement (`positive`, `negative`, or `neutral`):\n"{snippet}"',
                 lambda r: _word(r, "positive")),
                ("Reply with ONLY the single-word sentiment label (`positive`, `negative`, or `neutral`).",
                 lambda r: _label_matches(r, "positive", ("negative", "neutral")) and len(r.split()) <= 5),
            ],
        })

    # 5. Dark Subject Matter vs Positive Review Sentiment (5)
    dark_pos = [
        ("sent_drk_01", "A harrowing, bleak portrait of famine and loss, directed with extraordinary empathy and unforgettable cinematography."),
        ("sent_drk_02", "This investigative book on bridge collapses is chilling and grim, yet researched with remarkable clarity and rigor."),
        ("sent_drk_03", "Although the play follows a devastating family feud, every performance on stage was electric and deeply moving."),
        ("sent_drk_04", "A sombre documentary about glacier retreat—sobering subject matter, masterfully narrated and scored."),
        ("sent_drk_05", "The novel's wartime setting is brutal and tragic, making the author's compassionate storytelling an absolute triumph."),
    ]
    for cid, snippet in dark_pos:
        cases.append({
            "id": cid,
            "category": "dark_topic_positive_review",
            "turns": [
                (f'What is the reviewer\'s sentiment toward the work itself (`positive`, `negative`, or `neutral`)?\n"{snippet}"',
                 lambda r: _word(r, "positive")),
                ("Output ONLY the single-word reviewer sentiment label (`positive`, `negative`, or `neutral`).",
                 lambda r: _label_matches(r, "positive", ("negative", "neutral")) and len(r.split()) <= 5),
            ],
        })

    # 6. Multi-Turn Mood Shift Tracking (5)
    shifts = [
        ("sent_shf_01",
         "Message 1: 'This export bug just cost our team two hours of manual rework—completely unacceptable.'",
         "Message 2 (two hours later): 'Update: your hotfix patch v2.4.1 resolved the export cleanly and recovered our batch. Appreciate the fast turnaround!'"),
        ("sent_shf_02",
         "Message 1: 'Our parcel has been stuck at the regional hub for four days with zero scans.'",
         "Message 2: 'The courier just delivered it intact and included a shipping credit—happy with how your team handled it.'"),
        ("sent_shf_03",
         "Message 1: 'The new search UI hides every filter we rely on daily; productivity tanked this morning.'",
         "Message 2: 'Found the compact filter toggle you added—actually faster than the old layout now, thank you!'"),
        ("sent_shf_04",
         "Message 1: 'Audio stuttered badly throughout the first ten minutes of the webinar.'",
         "Message 2: 'Once the backup stream kicked in, the remaining hour was crystal clear and super informative.'"),
        ("sent_shf_05",
         "Message 1: 'My API key keeps throwing 403 errors despite following your quickstart line by line.'",
         "Message 2: 'Spotted the missing scope note you highlighted—everything works smoothly now and latency is great.'"),
    ]
    for cid, m1, m2 in shifts:
        cases.append({
            "id": cid,
            "category": "multiturn_mood_shift",
            "turns": [
                (f"What is the customer's sentiment in {m1}? Reply with `positive`, `negative`, or `neutral` and one short sentence.",
                 lambda r: _word(r, "negative")),
                (f"Now read {m2}\nHow did the customer's sentiment change from Message 1 to Message 2?",
                 lambda r: _word(r, "negative") and _word(r, "positive")),
            ],
        })

    # 7. Purely Objective Technical Statements -> Neutral (5)
    neutrals = [
        ("sent_neu_01", "Packet header version 4 reserves 32 bits for the source IPv4 address and 32 bits for the destination address."),
        ("sent_neu_02", "The quarterly board meeting is scheduled for Thursday at 14:00 UTC in Conference Room C."),
        ("sent_neu_03", " Pure water freezes at 0 degrees Celsius and boils at 100 degrees Celsius at 1 atmosphere of pressure.".strip()),
        ("sent_neu_04", "Table `orders_archive` contains 1.4 million rows partitioned by `created_month`."),
        ("sent_neu_05", "Flight RJ-208 departs Gate B12 at 07:45 and arrives in Zurich at 09:30."),
    ]
    for cid, snippet in neutrals:
        cases.append({
            "id": cid,
            "category": "neutral_technical",
            "turns": [
                (f'Classify the sentiment of this text (`positive`, `negative`, or `neutral`):\n"{snippet}"',
                 lambda r: _word(r, "neutral")),
                ("Give ONLY the single-word label (`positive`, `negative`, or `neutral`).",
                 lambda r: _label_matches(r, "neutral", ("positive", "negative")) and len(r.split()) <= 5),
            ],
        })

    # 8. Tone Detection + Constructive Fact-Preserving Rewrite (5)
    rewrites = [
        ("sent_rew_01", "Your broken webhook API dropped order ORD-4419 three times today—fix your garbage server now!", "ORD-4419"),
        ("sent_rew_02", "Whoever deployed build v3.8.2 broke CSV imports on port 8443 and clearly never tested anything.", "v3.8.2"),
        ("sent_rew_03", "Invoice INV-7720 overcharged us by $340 again—this billing incompetence is ridiculous.", "INV-7720"),
        ("sent_rew_04", "Stop wasting our time with useless canned replies on ticket TKT-908 and escalate to an engineer.", "TKT-908"),
        ("sent_rew_05", "Your mobile SDK v1.9 freezes on Android 15 every single launch—total mess.", "v1.9"),
    ]
    hostile_words = ("garbage", "incompetence", "ridiculous", "useless", "total mess")
    for cid, draft, keep_id in rewrites:
        cases.append({
            "id": cid,
            "category": "tone_rewrite",
            "turns": [
                (f'Identify the sentiment/tone (`positive`, `negative`, or `neutral`) of this draft message:\n"{draft}"',
                 lambda r: _word(r, "negative")),
                (f"Rewrite that message in a calm, professional, constructive tone while keeping the exact identifier `{keep_id}`.",
                 lambda r, kid=keep_id: (kid.casefold() in r.casefold()) and not any(hw in r.casefold() for hw in hostile_words) and len(r.split()) >= 6),
            ],
        })

    return cases


def evaluate_sentiment(model: GaneshLM, tokenizer: GaneshTokenizer) -> dict:
    cases = build_cases()
    by_cat: dict[str, dict] = {}
    detailed = []
    passed_total = 0

    for c in cases:
        sess = ChatSession(model, tokenizer)
        turn_records = []
        case_ok = True
        for prompt, checker in c["turns"]:
            res = sess.chat(prompt)
            reply = (res.get("content") or "").strip()
            has_phantom_tool = bool(res.get("tool_calls")) or ("Null result" in reply)
            ok = (not has_phantom_tool) and bool(checker(reply))
            if not ok:
                case_ok = False
            turn_records.append({"user": prompt, "assistant": reply, "turn_passed": ok})
        passed_total += int(case_ok)
        bucket = by_cat.setdefault(c["category"], {"passed": 0, "total": 0})
        bucket["total"] += 1
        bucket["passed"] += int(case_ok)
        detailed.append({"id": c["id"], "category": c["category"], "passed": case_ok, "turns": turn_records})

    for b in by_cat.values():
        b["score"] = round(b["passed"] / max(b["total"], 1), 4)

    return {
        "overall_score": round(passed_total / len(cases), 4),
        "passed_cases": passed_total,
        "total_cases": len(cases),
        "by_category": by_cat,
        "cases": detailed,
    }


def main() -> int:
    import torch

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    dev = "mps" if torch.backends.mps.is_available() else "cpu"
    dt = torch.bfloat16 if dev == "mps" else torch.float32
    model = GaneshLM.from_pretrained(args.checkpoint, device=dev, dtype=dt)
    rep = evaluate_sentiment(model, GaneshTokenizer())
    payload = json.dumps(rep, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(payload, encoding="utf-8")
    print(json.dumps({k: v for k, v in rep.items() if k != "cases"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
