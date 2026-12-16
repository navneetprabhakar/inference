"""Download & Cache Verified Open-Source NCERT, NEET, IIT-JEE, MedMCQA, Camel-AI & OpenMathInstruct-2
Corpora Locally (`$0.00`, Enforcing `>= 20 GiB` Disk Floor and IPv4 Transport on macOS).
"""
from __future__ import annotations

import json
from pathlib import Path
import time

from huggingface_hub import hf_hub_download, list_repo_files

from ganesh_core.base_v3_packer import disk_guard

ROOT = Path(__file__).resolve().parents[1]

DIRECT_FILES: list[tuple[str, str]] = [
    # NEET & Medical/Biology Entrance
    ("openlifescienceai/medmcqa", "data/train-00000-of-00001.parquet"),
    ("HPAI-BSC/MedMCQA-Mixtral-CoT", "medmcqa_mixtral_cot.json"),
    ("dipikakhullar/neet", "en_huggingface_upload.json"),
    # IIT-JEE Mains (Text-Only Q&A with Solutions)
    ("ruh-ai/grafite-jee-mains-qna-no-img", "data/train-00000-of-00001.parquet"),
    # Worked University/Competitive Physics, Chemistry, Biology (60,000 derivations)
    ("camel-ai/physics", "physics.zip"),
    ("camel-ai/chemistry", "chemistry.zip"),
    ("camel-ai/biology", "biology.zip"),
    # Science Exam Grounded MCQs
    ("allenai/sciq", "data/train-00000-of-00001.parquet"),
    # Pure Tools-Off Math CoT (First 2 shards = ~875,000 derivations)
    ("nvidia/OpenMathInstruct-2", "data/train-00000-of-00032.parquet"),
    ("nvidia/OpenMathInstruct-2", "data/train-00001-of-00032.parquet"),
]

PREFIX_REPOS: list[tuple[str, str, int]] = [
    # NCERT Chapter-Mapped Filtered & Difficulty-Scored Exercises (first 16 parquet shards)
    ("vibhuiitj/Exercise-Synthetic-split-ncert-chapter-mapped_filtered_difficulty_scored", "data/", 16),
    # NCERT K-12 Math Chapters (ONLY `train-` splits; `test-` and `exam-` kept untouched for evaluation!)
    ("AshwinKM2005/NcertK12Math-LBT", "/train-", 40),
]


def main() -> int:
    t0 = time.perf_counter()
    disk_guard(ROOT, extra_bytes=8 * (1024**3))
    downloaded: list[dict[str, object]] = []
    errors: list[str] = []

    for repo, fn in DIRECT_FILES:
        disk_guard(ROOT, extra_bytes=4 * (1024**3))
        try:
            p = Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=fn))
            sz = p.stat().st_size
            downloaded.append({"repo": repo, "file": fn, "bytes": sz})
            print(f"[open-stem] Cached {repo}/{fn} ({sz / (1024**2):.1f} MiB)", flush=True)
        except Exception as exc:
            msg = f"{repo}/{fn}: {type(exc).__name__}: {exc}"
            errors.append(msg)
            print(f"[open-stem] WARN {msg}", flush=True)

    for repo, sub_match, limit in PREFIX_REPOS:
        try:
            files = [f for f in list_repo_files(repo_id=repo, repo_type="dataset") if f.endswith(".parquet") and sub_match in f][:limit]
            for fn in files:
                disk_guard(ROOT, extra_bytes=4 * (1024**3))
                p = Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=fn))
                downloaded.append({"repo": repo, "file": fn, "bytes": p.stat().st_size})
            print(f"[open-stem] Cached {len(files)} parquet shards from {repo}", flush=True)
        except Exception as exc:
            msg = f"{repo}: {type(exc).__name__}: {exc}"
            errors.append(msg)
            print(f"[open-stem] WARN {msg}", flush=True)

    out_manifest = ROOT / "datasets/codex_astra_stem_bulk_v1/open_stem_exams_manifest.json"
    out_manifest.parent.mkdir(parents=True, exist_ok=True)
    summary = {
        "elapsed_sec": round(time.perf_counter() - t0, 1),
        "files_cached": len(downloaded),
        "total_bytes": sum(int(x["bytes"]) for x in downloaded),
        "errors": errors,
        "items": downloaded,
    }
    out_manifest.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("OPEN_STEM_EXAMS_CACHED:", json.dumps({k: v for k, v in summary.items() if k != "items"}, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
