"""Run one isolated, resumable, packed MPS epoch and evaluate the best development checkpoint."""

import json, math, sys
from pathlib import Path
from dataclasses import asdict
from ganesh_core.knowledge_data import DATA, OUT, TOK, guard, read
from ganesh_core.knowledge_eval import BASE, run
from ganesh_core.trainer import (
    TrainConfig,
    PackedSFTDataset,
    SFTConversationDataset,
    run_training,
)

DEST = Path("checkpoints/knowledge_pilot")


def setup(resume=None):
    guard()
    audit = json.loads((OUT / "audit.json").read_text())
    assert len(read(OUT / "exam.jsonl")) == 550
    for label in ["base", "surgical"]:
        assert {x["id"] for x in read(OUT / (label + ".jsonl"))} == set(range(550))
    root = DATA / "sft"
    seq = 256 * math.ceil(max(v["max_length"] for v in audit.values()) / 256)
    assert seq <= 4096
    parents = []
    for split in ["val", "train"]:
        path = root / (split + ".jsonl")
        raw = SFTConversationDataset(path, TOK, seq)
        assert not raw.skipped_rows and sum(raw.lengths) == audit[split]["tokens"]
        rows = read(path)
        parents.append(
            {
                ref
                for row in rows
                for ref in row["refs"]
                if ref.startswith(("http", "raw_data"))
            }
        )
        packs = PackedSFTDataset(raw, seq)
        if split == "val":
            eval_batches = len(packs)
    assert not parents[0] & parents[1]
    steps = len(packs)
    existing = sorted(DEST.glob("step-*"))
    if existing and not resume:
        raise RuntimeError("Use --resume to reuse this run")
    cfg = TrainConfig(
        mode="sft",
        device="mps",
        data_dir=str(root),
        output_dir=str(DEST),
        init_from=None if resume else BASE,
        resume_from=resume,
        seq_len=seq,
        pack_sft=True,
        gradient_checkpointing=True,
        batch_size=1,
        grad_accum_steps=1,
        learning_rate=1.5e-5,
        warmup_steps=15,
        schedule="cosine",
        max_steps=steps,
        eval_every=max(1, steps // 4),
        eval_batches=eval_batches,
        save_every=steps + 1,
        rolling_keep=1,
        milestone_steps=(round(steps * 0.25), round(steps * 0.5)),
        telemetry_file=str(OUT / "telemetry.json"),
        telemetry_every=1,
        stage_name="knowledge_pilot",
        target_tokens=sum(raw.lengths),
    )
    return cfg


if __name__ == "__main__":
    resume = str(sorted(DEST.glob("step-*"))[-1]) if "--resume" in sys.argv else None
    cfg = setup(resume)
    print(asdict(cfg), flush=True)
    if "--check" in sys.argv:
        sys.exit()
    (OUT / "config.json").write_text(json.dumps(asdict(cfg), indent=2))
    result = run_training(cfg)
    assert result["tokens_seen"] == cfg.target_tokens
    best = next(DEST.glob("step-*-best"))
    (OUT / "result.json").write_text(
        json.dumps(dict(result, selected=str(best)), indent=2)
    )
    print(result, best, flush=True)
    run(best, "candidate")
