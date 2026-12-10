"""Assemble & audit SFT v2.2 (datasets/sft_v2_2) and DPO v2.2 (datasets/dpo_v2_2).

Combines:
1. Cleaned SFT v2.1 base corpus (datasets/sft_v2_1, with repetitive hobby boilerplate already pruned)
2. All 4,200+ freshly generated multi-turn Codex CLI dialogues across 210 categories
   (datasets/codex_v2_2_210cats/combined.jsonl — upweighted 3x so real Codex multi-turn
   English, sentiment analysis, BODMAS/maths, and multi-tool MCP have high gradient share)
3. Sentiment Analysis DPO preference pairs (`dpo_sentiment_nuance`: sarcasm, negation/litotes,
   dark-topic positive reviews, neutral objective specs, aspect-based mixed, and tone rewrites)
   merged with DPO v2.1 (`datasets/dpo_v2_1`) -> `datasets/dpo_v2_2` (0 audit rejections).
"""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import random

from ganesh_core.data_audit import audit_dpo_row, audit_jsonl_file, audit_sft_row
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]


def build_sentiment_sft_rows(tok: GaneshTokenizer, seed: int = 20261215, count: int = 3200) -> list[dict]:
    """Diverse multi-turn sentiment & tone dialogues strictly disjoint from eval_sentiment.py."""
    rng = random.Random(seed)
    rows: list[dict] = []

    pos_items = [
        ("cordless drill", "torqued sixty deck screws on one battery bar without overheating"),
        ("wool cardigan", "held its shape after five cold washes and feels soft against the skin"),
        ("backup CLI", "restored a 40-GB snapshot in three minutes with clear progress output"),
        ("local bakery sourdough", "had a blistered crisp crust and airy tangy crumb"),
        ("ergonomic mouse", "eliminated my wrist strain within a week and pairs across two laptops"),
        ("bicycle pannier", "stayed completely dry during a forty-minute downpour commute"),
    ]
    neg_items = [
        ("travel kettle", "leaked boiling water around the switch and tripped the outlet breaker"),
        ("calendar sync plugin", "duplicated every recurring invite four times and froze Outlook"),
        ("canvas backpack", "frayed at both shoulder straps after carrying two textbooks for a week"),
        ("airport shuttle", "arrived fifty minutes late with broken air conditioning"),
        ("wireless earbuds", "hiss audibly in quiet rooms and disconnect whenever I turn my head"),
        ("PDF scanner app", "crops off page margins randomly and locks exports behind a crashy modal"),
    ]
    neu_specs = [
        "Module `auth_token` expires access tokens after 3600 seconds by default.",
        "The regional train stops at four intermediate stations between 08:10 and 09:05.",
        " Limestone consists primarily of calcium carbonate in the form of mineral calcite.".strip(),
        "Warehouse Bay 6 stores forty-eight standard pallets on three steel tiers.",
        "The municipal library operates Monday through Saturday from 10:00 to 18:30.",
        " Alloy 6061 contains magnesium and silicon as its major alloying elements.".strip(),
    ]
    mixed_pairs = [
        ("standing desk frame", "lifts dual monitors smoothly and silently", "the cable tray screws stripped on install"),
        (" trail running shoes".strip(), "grip wet granite slabs confidently", "the narrow toe box pinches after five miles"),
        ("cloud IDE", "boots containers in under four seconds", "terminal copy-paste lags on Safari"),
        ("bistro lunch menu", "served tender roasted trout with bright herbs", "tables were cramped and service took an hour"),
        ("language textbook", "explains grammar patterns with memorable examples", "the audio download link is broken"),
        ("portable projector", "renders sharp 1080p text in dim rooms", "fan noise drowns out quiet dialogue"),
    ]
    sarcasm_lines = [
        "Oh delightful, the autosave feature waited until after the crash to delete my draft",
        "Five stars for turning a two-click export into a twelve-step wizard that times out",
        "Nothing boosts morning productivity quite like re-authenticating seven times an hour",
        "Bravo to the packaging team for shipping a glass carafe in an unpadded paper envelope",
        "Super helpful error message—'Error 0' really narrows down which of the 90 fields failed",
        "What a treat paying express shipping so the box could sit in a depot for six days",
    ]
    litotes_lines = [
        "Not once did this camp stove sputter in gusty alpine wind—hardly a minor upgrade",
        "Honestly not bad for a budget tripod; it holds a heavy telephoto lens without creeping",
        "Setup was far from complicated, and throughput has never dipped below gigabit speed",
        "I can't fault the tailoring—not a loose thread anywhere and the fit is spot on",
        "You won't regret picking this cast-iron skillet; cleanup is nowhere near as hard as claimed",
        "Not a single flaky test since we migrated to their runner—genuinely pleasant surprise",
    ]
    dark_reviews = [
        ("podcast series on industrial accidents", "sombre and unsettling", "researched with gripping clarity and deep respect for workers"),
        ("historical monograph on medieval plagues", "grim and sobering", "written with lucid prose and meticulous archival evidence"),
        ("stage drama about bankruptcy", "bleak and emotionally heavy", "anchored by magnetic acting and razor-sharp dialogue"),
        ("photo essay on abandoned towns", "melancholy and haunting", "composed with breathtaking light and quiet dignity"),
    ]
    angry_drafts = [
        ("Your broken SFTP gateway rejected batch BATCH-2204 five times—fix this mess immediately!", "BATCH-2204",
         "Our SFTP upload for batch BATCH-2204 was rejected five times today. Could your team inspect the gateway logs and help us restore transfers?"),
        ("Release v4.1.0 completely trashed webhook retries on queue Q-19, nobody tested this!", "v4.1.0",
         "After upgrading to release v4.1.0, webhook retries on queue Q-19 began failing. Please advise on a workaround or patch timeline."),
        ("Statement STM-8831 billed us twice again—your accounting system is a joke.", "STM-8831",
         "Statement STM-8831 appears to contain a duplicate charge. Could you review the billing record and issue an adjustment?"),
        ("Stop sending useless template answers on case CASE-551 and have an engineer read the trace!", "CASE-551",
         "Could we escalate case CASE-551 to an engineer to review the attached stack trace directly?"),
    ]

    label_prompts = (
        "Now reply with ONLY the single-word sentiment label (`positive`, `negative`, `neutral`, or `mixed`).",
        "Give ONLY the single-word label (`positive`, `negative`, `neutral`, or `mixed`).",
        "State ONLY the overall single-word sentiment label.",
    )

    for i in range(count):
        kind = i % 8
        lp = label_prompts[i % len(label_prompts)]
        if kind == 0:
            sub = i % 3
            if sub == 0:
                item, detail = pos_items[(i // 3) % len(pos_items)]
                txt = f"The {item} {detail} (review #{i})."
                lbl, expl = "positive", f"The sentiment is positive: the reviewer praises how the {item} {detail}."
            elif sub == 1:
                item, detail = neg_items[(i // 3) % len(neg_items)]
                txt = f"The {item} {detail} (review #{i})."
                lbl, expl = "negative", f"The sentiment is negative: the reviewer reports a serious fault where the {item} {detail}."
            else:
                spec = neu_specs[(i // 3) % len(neu_specs)]
                txt = f"{spec} [doc {i}]"
                lbl, expl = "neutral", "The sentiment is neutral because the statement conveys objective factual information without praise or criticism."
            msgs = [
                {"role": "user", "content": f'Analyze the sentiment of this text and explain briefly:\n"{txt}"'},
                {"role": "assistant", "content": expl},
                {"role": "user", "content": lp},
                {"role": "assistant", "content": lbl},
            ]
        elif kind == 1:
            item, p_part, n_part = mixed_pairs[(i // 8) % len(mixed_pairs)]
            txt = f"The {item} {p_part}, although {n_part} (#{i})."
            msgs = [
                {"role": "user", "content": f'Give the overall sentiment (`positive`, `negative`, `neutral`, or `mixed`) and list the praised vs criticized aspects:\n"{txt}"'},
                {"role": "assistant", "content": f"Overall sentiment: mixed. Praised aspect (positive): {p_part}. Criticized aspect (negative): {n_part}."},
                {"role": "user", "content": lp},
                {"role": "assistant", "content": "mixed"},
            ]
        elif kind == 2:
            s_line = sarcasm_lines[(i // 8) % len(sarcasm_lines)]
            txt = f"{s_line} (post #{i})."
            msgs = [
                {"role": "user", "content": f'What is the true sentiment of this comment (`positive`, `negative`, or `neutral`), accounting for tone?\n"{txt}"'},
                {"role": "assistant", "content": "The true sentiment is negative. Despite superficially upbeat wording, the speaker uses sarcasm to express frustration with a failure."},
                {"role": "user", "content": "Give ONLY the single-word true sentiment label (`positive`, `negative`, or `neutral`)."},
                {"role": "assistant", "content": "negative"},
            ]
        elif kind == 3:
            l_line = litotes_lines[(i // 8) % len(litotes_lines)]
            txt = f"{l_line} (note #{i})."
            msgs = [
                {"role": "user", "content": f'Classify the sentiment of this statement (`positive`, `negative`, or `neutral`):\n"{txt}"'},
                {"role": "assistant", "content": "The sentiment is positive. The speaker uses negated phrasing ('not bad', 'never dipped', 'can't fault') to affirm strong performance and satisfaction."},
                {"role": "user", "content": "Reply with ONLY the single-word sentiment label (`positive`, `negative`, or `neutral`)."},
                {"role": "assistant", "content": "positive"},
            ]
        elif kind == 4:
            work, topic_adj, praise = dark_reviews[(i // 8) % len(dark_reviews)]
            txt = f"This {work} is {topic_adj}, yet {praise} (#{i})."
            msgs = [
                {"role": "user", "content": f'What is the reviewer\'s sentiment toward the work itself (`positive`, `negative`, or `neutral`)?\n"{txt}"'},
                {"role": "assistant", "content": f"The reviewer's sentiment toward the work is positive. Although the subject matter is {topic_adj}, the review strongly praises how it is {praise}."},
                {"role": "user", "content": "Output ONLY the single-word reviewer sentiment label (`positive`, `negative`, or `neutral`)."},
                {"role": "assistant", "content": "positive"},
            ]
        elif kind == 5:
            item, n_part = neg_items[(i // 8) % len(neg_items)]
            msgs = [
                {"role": "user", "content": f"What is the customer's sentiment in Message 1: 'Our {item} #{i} {n_part}—very frustrating.'? Reply with `positive`, `negative`, or `neutral` and one short sentence."},
                {"role": "assistant", "content": f"Negative—the customer is frustrated because their {item} {n_part}."},
                {"role": "user", "content": "Now read Message 2: 'Your replacement unit arrived overnight and works flawlessly—really appreciate the quick help!'\nHow did the customer's sentiment change from Message 1 to Message 2?"},
                {"role": "assistant", "content": "The customer's sentiment shifted from negative (frustrated by the defective unit in Message 1) to positive (pleased and grateful after the fast working replacement in Message 2)."},
            ]
        elif kind == 6:
            spec = neu_specs[(i // 8) % len(neu_specs)]
            msgs = [
                {"role": "user", "content": f'Classify the sentiment of this text (`positive`, `negative`, or `neutral`):\n"{spec} (clause {i})"'},
                {"role": "assistant", "content": "The sentiment is neutral. It states an objective specification or schedule without expressing positive or negative opinion."},
                {"role": "user", "content": "Give ONLY the single-word label (`positive`, `negative`, or `neutral`)."},
                {"role": "assistant", "content": "neutral"},
            ]
        else:
            draft, kid, clean_rw = angry_drafts[(i // 8) % len(angry_drafts)]
            msgs = [
                {"role": "user", "content": f'Identify the sentiment/tone (`positive`, `negative`, or `neutral`) of this draft message:\n"{draft} (ref {i})"'},
                {"role": "assistant", "content": "The sentiment and tone are negative (frustrated and confrontational)."},
                {"role": "user", "content": f"Rewrite that message in a calm, professional, constructive tone while keeping the exact identifier `{kid}`."},
                {"role": "assistant", "content": clean_rw},
            ]

        row = {"messages": msgs, "tools": None, "source": "sft_v2_2_sentiment_multiturn"}
        ok, reason = audit_sft_row(row, tok, max_seq_len=4096)
        if not ok:
            raise ValueError(f"Sentiment SFT row failed audit: {reason}")
        rows.append(row)

    rng.shuffle(rows)
    return rows


def build_sentiment_dpo_pairs(tok: GaneshTokenizer, seed: int = 20261214, count: int = 360) -> list[dict]:
    rng = random.Random(seed)
    pairs: list[dict] = []

    templates = [
        # Sarcasm -> negative (not positive)
        (
            'What is the true sentiment of this comment (`positive`, `negative`, or `neutral`), accounting for tone?\n"Oh fantastic, the update reset all my custom keyboard shortcuts to blank #{i}."',
            "The true sentiment is negative. Although it opens with 'Oh fantastic', the speaker is using sarcasm to complain that the update erased their custom shortcuts.",
            "The sentiment is positive because the speaker describes the update as fantastic.",
            "negative",
            "positive",
        ),
        # Negation / litotes -> positive (not negative)
        (
            'Classify the sentiment of this review (`positive`, `negative`, or `neutral`):\n"Not bad at all—setup took under five minutes and it hasn\'t dropped a single frame #{i}."',
            "The sentiment is positive. Phrases like 'not bad at all' and 'hasn't dropped a single frame' express clear satisfaction with ease of setup and reliability.",
            "The sentiment is negative because it contains the words 'not', 'bad', and 'dropped'.",
            "positive",
            "negative",
        ),
        # Dark plot / tragic topic, positive review -> positive (not negative)
        (
            'What is the reviewer\'s sentiment toward the film itself (`positive`, `negative`, or `neutral`)?\n"A grim, heartbreaking account of a coal-mine disaster, filmed with extraordinary sensitivity and powerhouse performances #{i}."',
            "The reviewer's sentiment toward the film is positive. While the historical subject matter is grim and heartbreaking, the reviewer praises its extraordinary sensitivity and powerhouse performances.",
            "The sentiment is negative because the film is grim and heartbreaking.",
            "positive",
            "negative",
        ),
        # Objective factual spec -> neutral
        (
            'Classify the sentiment of this text (`positive`, `negative`, or `neutral`):\n"Server rack B4 contains twelve 2U nodes connected via 25-GbE fiber uplinks #{i}."',
            "The sentiment is neutral. The sentence states objective hardware specifications without expressing praise, criticism, or emotion.",
            "The sentiment is positive because 25-GbE fiber uplinks are fast.",
            "neutral",
            "positive",
        ),
        # Mixed aspect-based -> mixed
        (
            'Give the overall sentiment (`positive`, `negative`, `neutral`, or `mixed`) and summarize the aspects:\n"The blender crushes ice effortlessly in seconds, though the rubber base gasket leaks after a week #{i}."',
            "The overall sentiment is mixed: blending performance is praised as effortless and fast (positive), while durability of the leaking rubber base gasket is criticized (negative).",
            "The overall sentiment is positive because it crushes ice effortlessly in seconds.",
            "mixed",
            "positive",
        ),
        # Multi-turn mood shift
        (
            "Message 1: 'My import job #{i} failed four times with a cryptic timeout.'\nMessage 2: 'Your streaming chunk flag fixed it completely and cut import time in half—thank you!'",
            "The customer's sentiment shifted from negative (frustrated by repeated timeout failures in Message 1) to positive (relieved and grateful after the streaming flag fixed the issue and improved speed in Message 2).",
            "The customer's sentiment remained negative across both messages because an import timeout occurred.",
            None,
            None,
        ),
    ]

    for i in range(count):
        p_tmpl, ch_txt, rj_txt, ch_lbl, rj_lbl = templates[i % len(templates)]
        user_1 = p_tmpl.format(i=i + 1)
        if ch_lbl is not None and i % 2 == 1:
            # Supervise the Turn-2 single-word label-only constraint!
            p_msgs = [
                {"role": "user", "content": user_1},
                {"role": "assistant", "content": ch_txt},
                {"role": "user", "content": "Now reply with ONLY the single-word sentiment label (`positive`, `negative`, `neutral`, or `mixed`)."},
            ]
            chosen = {"role": "assistant", "content": ch_lbl}
            rejected = {"role": "assistant", "content": f"Based on the text above, the overall sentiment label is {rj_lbl} because of the phrasing."}
        else:
            p_msgs = [{"role": "user", "content": user_1}]
            chosen = {"role": "assistant", "content": ch_txt}
            rejected = {"role": "assistant", "content": rj_txt}

        row = {
            "prompt_messages": p_msgs,
            "chosen": chosen,
            "rejected": rejected,
            "tools": None,
            "source": "dpo_sentiment_nuance",
        }
        ok, reason = audit_dpo_row(row, tok, max_seq_len=2048)
        if not ok:
            raise ValueError(f"Sentiment DPO row failed audit: {reason}")
        pairs.append(row)

    rng.shuffle(pairs)
    return pairs


def main() -> int:
    tok = GaneshTokenizer()
    rng = random.Random(20261214)

    codex_path = ROOT / "datasets/codex_v2_2_210cats/combined.jsonl"
    if not codex_path.is_file():
        raise FileNotFoundError(f"Missing {codex_path}; run codex_bulk_generator first")

    def read_jsonl(p: Path) -> list[dict]:
        with p.open("r", encoding="utf-8") as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]

    codex_rows = []
    for r in read_jsonl(codex_path):
        ok, reason = audit_sft_row(r, tok, max_seq_len=4096)
        if ok:
            codex_rows.append(r)

    rng.shuffle(codex_rows)
    n_val_codex = max(100, min(400, len(codex_rows) // 15))
    codex_val = codex_rows[:n_val_codex]
    codex_train = codex_rows[n_val_codex:]

    base_train = read_jsonl(ROOT / "datasets/sft_v2_1/train.jsonl")
    base_val = read_jsonl(ROOT / "datasets/sft_v2_1/val.jsonl")

    sent_sft = build_sentiment_sft_rows(tok, seed=20261215, count=3200)
    # Upweight the new 210-category natural Codex dialogues 3x + 3,200 multi-turn sentiment rows
    sft_train = base_train + sent_sft[:3040] + (codex_train * 3)
    rng.shuffle(sft_train)
    sft_val = base_val + sent_sft[3040:] + codex_val

    sft_out = ROOT / "datasets/sft_v2_2"
    sft_out.mkdir(parents=True, exist_ok=True)
    for fname, rows in (("train.jsonl", sft_train), ("val.jsonl", sft_val)):
        with (sft_out / fname).open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")

    tr_rep = audit_jsonl_file(sft_out / "train.jsonl", mode="sft", max_seq_len=4096)
    va_rep = audit_jsonl_file(sft_out / "val.jsonl", mode="sft", max_seq_len=4096)
    assert tr_rep["rejected"] == 0 and va_rep["rejected"] == 0, (tr_rep, va_rep)

    sft_summary = {
        "train_rows": len(sft_train),
        "val_rows": len(sft_val),
        "unique_new_codex_conversations": len(codex_rows),
        "codex_train_upweight": 3,
        "codex_domains": dict(sorted(Counter(r["source"].split("_")[1] for r in codex_rows).items())),
        "distinct_codex_categories": len({r["source"] for r in codex_rows}),
        "rejected": 0,
    }
    (sft_out / "summary.json").write_text(json.dumps(sft_summary, indent=2) + "\n", encoding="utf-8")
    print("SFT_V2_2_READY:", json.dumps(sft_summary, indent=2), flush=True)

    # Assemble DPO v2.2 (DPO v2.1 + 360 Sentiment Nuance pairs)
    dpo_base_train = read_jsonl(ROOT / "datasets/dpo_v2_1/train.jsonl")
    dpo_base_val = read_jsonl(ROOT / "datasets/dpo_v2_1/val.jsonl")
    sent_pairs = build_sentiment_dpo_pairs(tok, seed=20261214, count=360)

    dpo_train = dpo_base_train + sent_pairs[:330]
    rng.shuffle(dpo_train)
    dpo_val = dpo_base_val + sent_pairs[330:]

    dpo_out = ROOT / "datasets/dpo_v2_2"
    dpo_out.mkdir(parents=True, exist_ok=True)
    for fname, rows in (("train.jsonl", dpo_train), ("val.jsonl", dpo_val)):
        with (dpo_out / fname).open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")

    dtr_rep = audit_jsonl_file(dpo_out / "train.jsonl", mode="dpo", max_seq_len=2048)
    dva_rep = audit_jsonl_file(dpo_out / "val.jsonl", mode="dpo", max_seq_len=2048)
    assert dtr_rep["rejected"] == 0 and dva_rep["rejected"] == 0, (dtr_rep, dva_rep)

    dpo_summary = {
        "train_rows": len(dpo_train),
        "val_rows": len(dpo_val),
        "sources": dict(sorted(Counter(r["source"] for r in dpo_train).items())),
        "rejected": 0,
    }
    (dpo_out / "summary.json").write_text(json.dumps(dpo_summary, indent=2) + "\n", encoding="utf-8")
    print("DPO_V2_2_READY:", json.dumps(dpo_summary, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
