"""Tier-1 Vetted Open-Source STEM, NCERT, IIT-JEE, NEET & Olympiad Harvester (`$0.00` Local).

Downloads and schema-audits permissively licensed (`MIT`, `Apache-2.0`, `CC-BY-4.0`) open-source
corpora before any Codex CLI gap-filling (`~$250` remaining credits) or external API usage:

  1. NCERT Textbooks & Chapter-Mapped Exercises:
     - `KadamParth/Ncert_dataset` + `NCERT_{Physics,Chemistry,Biology}_{11th,12th}` + `NCERT_Science_{6..10}th` (MIT)
     - `AshwinKM2005/NcertK12Math-LBT` (29 Class 11-12 Math chapters, cached)
     - `vibhuiitj/Exercise-Synthetic-split-ncert-chapter-mapped_filtered_difficulty_scored` (16 shards, cached)
  2. Indian Competitive Entrance Exams (`IIT-JEE Main/Advanced`, `NEET-UG`, `AIIMS`):
     - `openlifescienceai/medmcqa` (182,822 AIIMS/NEET MCQs + explanations, Apache-2.0, cached)
     - `HPAI-BSC/MedMCQA-Mixtral-CoT` (NEET/Medical CoT, cached)
     - `dipikakhullar/neet` (cached) + `Kshitij-PES/NEET_Dataset` (Apache-2.0) + `sweatSmile/neet-biology-qa` (MIT)
     - `BruthaCool/neetjee` (NEET + JEE subject-tagged bank, Apache-2.0)
     - `ruh-ai/grafite-jee-mains-qna-no-img` (cached) + `PhysicsWallahAI/JEE-Main-2025-Math` (Apache-2.0)
     - `soughed/jee-main-questions` (train splits only, CC-BY-4.0)
     - `propar2750/jee-advanced` (text-only subset strictly 13-gram decontaminated vs JEEBench, MIT)
  3. High-Density Physics, Chemistry, Biology & Competition Math Reasoning + Textbooks:
     - `TerryJCZhang/OpenSciReasoning-{Physics,Chemistry,Biology}-20K` (60k audited derivations, CC-BY-4.0)
     - `suayptalha/OpenScienceReasoning-2-50K` (50k science reasoning, CC-BY-4.0)
     - `project-numina/NuminaMath-1.5` (896k competition math CoT, Apache-2.0)
     - `project-numina/NuminaMath-TIR` (72.4k Python Tool-Integrated Reasoning trajectories, Apache-2.0)
     - `nvidia/OpenMathInstruct-2` (shards 00000..00003)
     - `HuggingFaceTB/cosmopedia-100k` (STEM textbook filter, Apache-2.0)
     - Local `13` OpenStax CNXML/MathML STEM textbooks (`datasets/ganesh_training_vault/base_raw_corpora/openstax`)
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import json
from pathlib import Path
import sys
import time
from typing import Any

from huggingface_hub import hf_hub_download
import pyarrow.parquet as pq

from ganesh_core.base_v3_packer import disk_guard

ROOT = Path(__file__).resolve().parents[1]
OUT_MANIFEST = ROOT / "datasets/ganesh_training_vault/OPEN_SOURCE_STEM_TIER1_MANIFEST.json"

NEW_TIER1_FILES: tuple[tuple[str, str, str], ...] = (
    # Complete NCERT Class 6-12 Cleaned Textbooks (MIT)
    ("KadamParth/Ncert_dataset", "NCERT_Dataset.csv", "mit"),
    ("KadamParth/NCERT_Physics_11th", "Physics_11th_Cleaned.csv", "mit"),
    ("KadamParth/NCERT_Physics_12th", "Physics_12th_Cleaned.csv", "mit"),
    ("KadamParth/NCERT_Chemistry_11th", "Chemsitry_11th_Cleaned.csv", "mit"),
    ("KadamParth/NCERT_Chemistry_12th", "Chemsitry_12th_Cleaned.csv", "mit"),
    ("KadamParth/NCERT_Biology_11th", "Biology_11th_Cleaned.csv", "mit"),
    ("KadamParth/NCERT_Biology_12th", "Biology_12th_Cleaned.csv", "mit"),
    ("KadamParth/NCERT_Science_9th", "Science_9th_Cleaned.csv", "mit"),
    ("KadamParth/NCERT_Science_10th", "Science_10th_Cleaned.csv", "mit"),
    # Real IIT-JEE & NEET Open-Source Prep Banks
    ("PhysicsWallahAI/JEE-Main-2025-Math", "main2025-jan.jsonl", "apache-2.0"),
    ("PhysicsWallahAI/JEE-Main-2025-Math", "main2025-apr.jsonl", "apache-2.0"),
    ("soughed/jee-main-questions", "physics/train.jsonl", "cc-by-4.0"),
    ("soughed/jee-main-questions", "chemistry/train.jsonl", "cc-by-4.0"),
    ("soughed/jee-main-questions", "mathematics/train.jsonl", "cc-by-4.0"),
    ("propar2750/jee-advanced", "jsonl/questions.jsonl", "mit"),
    ("BruthaCool/neetjee", "subjects-questions.csv", "apache-2.0"),
    ("Kshitij-PES/NEET_Dataset", "dataset.json", "apache-2.0"),
    ("sweatSmile/neet-biology-qa", "data/train-00000-of-00001.parquet", "mit"),
    # Audited Physics, Chemistry & Biology Exam/Olympiad Reasoning (CC-BY-4.0)
    ("TerryJCZhang/OpenSciReasoning-Physics-20K", "data/train.jsonl", "cc-by-4.0"),
    ("TerryJCZhang/OpenSciReasoning-Chemistry-20K", "data/train.jsonl", "cc-by-4.0"),
    ("TerryJCZhang/OpenSciReasoning-Biology-20K", "data/train.jsonl", "cc-by-4.0"),
    ("suayptalha/OpenScienceReasoning-2-50K", "data/train-00000-of-00003.parquet", "cc-by-4.0"),
    ("suayptalha/OpenScienceReasoning-2-50K", "data/train-00001-of-00003.parquet", "cc-by-4.0"),
    ("suayptalha/OpenScienceReasoning-2-50K", "data/train-00002-of-00003.parquet", "cc-by-4.0"),
    # Competition Math CoT + Python TIR + STEM Textbooks (Apache-2.0)
    ("project-numina/NuminaMath-1.5", "data/train-00000-of-00003.parquet", "apache-2.0"),
    ("project-numina/NuminaMath-1.5", "data/train-00001-of-00003.parquet", "apache-2.0"),
    ("project-numina/NuminaMath-1.5", "data/train-00002-of-00003.parquet", "apache-2.0"),
    ("project-numina/NuminaMath-TIR", "data/train-00000-of-00001.parquet", "apache-2.0"),
    ("nvidia/OpenMathInstruct-2", "data/train-00002-of-00032.parquet", "nvidia-open"),
    ("nvidia/OpenMathInstruct-2", "data/train-00003-of-00032.parquet", "nvidia-open"),
    ("HuggingFaceTB/cosmopedia-100k", "data/train-00000-of-00002.parquet", "apache-2.0"),
    ("HuggingFaceTB/cosmopedia-100k", "data/train-00001-of-00002.parquet", "apache-2.0"),
)


def _inspect_file(path: Path) -> dict[str, Any]:
    csv.field_size_limit(sys.maxsize)
    suf = path.suffix.lower()
    if suf == ".parquet":
        pf = pq.ParquetFile(path)
        cols = pf.schema.names
        rows = pf.metadata.num_rows
        return {"rows": rows, "columns": cols[:16]}
    if suf == ".jsonl":
        rows = 0
        cols: list[str] = []
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                if rows == 0:
                    try:
                        obj = json.loads(ln)
                        if isinstance(obj, dict):
                            cols = list(obj.keys())[:16]
                    except Exception:
                        pass
                rows += 1
        return {"rows": rows, "columns": cols}
    if suf == ".csv":
        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, [])
            rows = sum(1 for _ in reader)
        return {"rows": rows, "columns": header[:16]}
    if suf == ".json":
        obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(obj, list):
            cols = list(obj[0].keys())[:16] if obj and isinstance(obj[0], dict) else []
            return {"rows": len(obj), "columns": cols}
        if isinstance(obj, dict):
            return {"rows": len(obj), "columns": list(obj.keys())[:16]}
    return {"rows": -1, "columns": []}


def _download_one(repo: str, filename: str, lic: str) -> dict[str, Any]:
    try:
        p = Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename, local_files_only=True))
    except Exception:
        p = Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=filename))
    meta = _inspect_file(p)
    print(f"[harvest] OK {repo}/{filename} ({p.stat().st_size / (1024**2):.1f} MiB, rows={meta['rows']}, cols={meta['columns'][:6]})", flush=True)
    return {
        "repo": repo,
        "file": filename,
        "license": lic,
        "local_path": str(p),
        "bytes": p.stat().st_size,
        **meta,
    }


def main() -> int:
    t0 = time.perf_counter()
    disk_guard(ROOT, min_free_gb=30.0)
    existing_man_p = ROOT / "datasets/codex_astra_stem_bulk_v1/open_stem_exams_manifest.json"
    existing_items = json.loads(existing_man_p.read_text(encoding="utf-8"))["items"] if existing_man_p.is_file() else []

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    # 1. Inspect already-cached open_stem_exams_manifest items (incl. previously unparsed medmcqa & dipikakhullar/neet)
    for it in existing_items:
        try:
            res = _download_one(it["repo"], it["file"], "cached-vetted")
            results.append(res)
        except Exception as exc:
            errors.append({"repo": it["repo"], "file": it["file"], "error": str(exc)})

    # 2. Download & schema-audit all new Tier-1 open-source datasets in 4 parallel streams
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(_download_one, r, f, l): (r, f) for r, f, l in NEW_TIER1_FILES}
        for fut in as_completed(futs):
            r, f = futs[fut]
            try:
                results.append(fut.result())
            except Exception as exc:
                print(f"[harvest] ERR {r}/{f}: {exc}", flush=True)
                errors.append({"repo": r, "file": f, "error": str(exc)})

    disk_guard(ROOT, min_free_gb=20.0)
    total_bytes = sum(int(x.get("bytes", 0)) for x in results)
    total_rows = sum(max(0, int(x.get("rows", 0))) for x in results)
    summary = {
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "files_harvested": len(results),
        "total_gib": round(total_bytes / (1024**3), 3),
        "total_raw_rows": total_rows,
        "errors": errors,
        "items": sorted(results, key=lambda x: (x["repo"], x["file"])),
    }
    OUT_MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    OUT_MANIFEST.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "items"}, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
