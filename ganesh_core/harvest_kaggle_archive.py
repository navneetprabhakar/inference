"""Harvest permissively licensed Kaggle datasets into `datasets/ganesh_training_vault/kaggle_archive/`.

Uses unauthenticated IPv4-forced `curl -4 -sSL` against the public Kaggle Dataset API,
enforces a 20 GiB local free-disk floor, extracts zip archives cleanly (removing zips),
and records provenance + license metadata in `KAGGLE_ARCHIVE_MANIFEST.json`.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import zipfile

ROOT = Path(__file__).resolve().parents[1]
OUT_ROOT = ROOT / "datasets/ganesh_training_vault/kaggle_archive"
MANIFEST_PATH = ROOT / "datasets/ganesh_training_vault/KAGGLE_ARCHIVE_MANIFEST.json"
MIN_FREE_GB = 20.0

DATASETS: list[tuple[str, str, str, str]] = [
    # (category, ref, license, description)
    # 1. STEM, Competitive Exams & Olympiads
    ("stem_exams", "damerajee/jee-question-json-format", "CC0-1.0", "JEE & NEET MCQ bank (JSON)"),
    ("stem_exams", "mrutyunjaybiswal/iitjee-neet-aims-students-questions-data", "CC0-1.0", "IIT-JEE/NEET/AIIMS student questions"),
    ("stem_exams", "alejopaullier/aimo-external-dataset", "MIT", "AIMO external competition math"),
    ("stem_exams", "kishanvavdara/aimo-olympiadbench-math-dataset", "MIT", "AIMO OlympiadBench math"),
    ("stem_exams", "ngarai/aimo3-rag-dataset-model-training", "Apache-2.0", "AIMO3 RAG math corpus"),
    ("stem_exams", "cdeotte/60k-data-with-context-v2", "CC0-1.0", "60k Wikipedia-grounded Science MCQs"),
    ("stem_exams", "baidalinadilzhan/problems-and-solutions-interantional-phos", "MIT", "IPhO Physics Olympiad problems + solutions"),
    ("stem_exams", "alpie/exambench", "Apache-2.0", "600M-token competitive exam reasoning corpus"),
    ("stem_exams", "alpie/mathreasoning", "Apache-2.0", "Large-scale math CoT reasoning corpus"),
    ("stem_exams", "alpie/science-qna", "Apache-2.0", "5.63M science Q&A exam corpus"),
    # 2. General Multi-Turn Conversation & Instruction SFT
    ("conversation", "thedevastator/dailydialog-unlock-the-conversation-potential-in", "CC0-1.0", "DailyDialog natural multi-turn dialogue"),
    ("conversation", "thedevastator/large-scale-preference-dataset", "CC0-1.0", "Chosen/rejected preference pairs (DPO)"),
    ("conversation", "thedevastator/open-orca-slimorca-gpt-4-completions", "CC0-1.0", "SlimOrca instruction & reasoning"),
    ("conversation", "thedevastator/ultrachat-200k-nlp-dataset", "CC0-1.0", "UltraChat 200K multi-turn dialogues"),
    ("conversation", "zlatan599/lexor-2026", "MIT", "1B-token curated LLM pretrain corpus"),
    # 3. General Intelligence, Deductive Logic & Tool Use
    ("general_intelligence", "beatsprom/agentic-tool-use-and-multi-api-orchestration-2026", "CC-BY-4.0", "10k multi-API function-calling SFT/DPO"),
    ("general_intelligence", "igormerlinicomposer/pydebug-gold-150k-coding-fine-tuning-and-dpo-set", "CC0-1.0", "PyDebug Python bug-fix SFT/DPO"),
    ("general_intelligence", "karnakbaevarthur/logic-for-each-arc-task", "Apache-2.0", "ARC-AGI logic rules per task"),
    ("general_intelligence", "beraterolelk/arc-agi-5000-synthetic-reasoning-tasks", "CC0-1.0", "5k synthetic ARC-AGI tasks"),
    ("general_intelligence", "moritzehlert/logi-qa-grpo", "Apache-2.0", "LogiQA GRPO reasoning"),
    ("general_intelligence", "moritzehlert/reasoning-sft", "Apache-2.0", "General reasoning SFT"),
    ("general_intelligence", "thedevastator/open-source-logical-reasoning-dataset", "CC0-1.0", "Logical deduction CoT"),
    ("general_intelligence", "thedevastator/openbookqa-a-new-dataset-for-advanced-question-a", "CC0-1.0", "OpenBookQA multi-step science & commonsense reasoning"),
]


def _free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / (1024 ** 3)


def _dir_stats(directory: Path) -> tuple[int, int]:
    files = 0
    total_bytes = 0
    for p in directory.rglob("*"):
        if p.is_file():
            files += 1
            total_bytes += p.stat().st_size
    return files, total_bytes


def main() -> int:
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    manifest: dict = {"updated_at": "", "datasets": []}
    if MANIFEST_PATH.is_file():
        try:
            manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    done_by_ref = {
        e["ref"]: e
        for e in manifest.get("datasets", [])
        if e.get("status") == "ok" and Path(e.get("local_dir", "")).is_dir()
    }

    results = []
    t0 = time.monotonic()
    ok_count = 0
    fail_count = 0

    for idx, (cat, ref, lic, desc) in enumerate(DATASETS, 1):
        folder_name = ref.replace("/", "__")
        dest_dir = OUT_ROOT / cat / folder_name
        if ref in done_by_ref and _dir_stats(dest_dir)[0] > 0:
            print(f"[{idx:02d}/{len(DATASETS)}] SKIP (already archived): {ref}", flush=True)
            results.append(done_by_ref[ref])
            ok_count += 1
            continue

        free_now = _free_gb(ROOT)
        if free_now < MIN_FREE_GB:
            print(f"[{idx:02d}/{len(DATASETS)}] STOP: free disk {free_now:.1f} GiB < {MIN_FREE_GB} GiB floor", flush=True)
            results.append({"category": cat, "ref": ref, "license": lic, "status": "skipped_disk_floor"})
            fail_count += 1
            continue

        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        zip_path = dest_dir.parent / f".tmp_{folder_name}.zip"
        url = f"https://www.kaggle.com/api/v1/datasets/download/{ref}"
        print(f"[{idx:02d}/{len(DATASETS)}] Downloading {ref} ({lic}, free={free_now:.1f} GiB)...", flush=True)
        t_one = time.monotonic()
        try:
            cp = subprocess.run(
                ["curl", "-4", "-sSL", "--fail", "--retry", "3", "--retry-delay", "3", "--max-time", "1800", "-o", str(zip_path), url],
                capture_output=True,
                text=True,
            )
            if cp.returncode != 0 or not zip_path.is_file() or zip_path.stat().st_size == 0:
                err = (cp.stderr or "empty download").strip()[:200]
                print(f"    FAIL ({cp.returncode}): {err}", flush=True)
                zip_path.unlink(missing_ok=True)
                results.append({"category": cat, "ref": ref, "license": lic, "description": desc, "status": "failed", "error": err})
                fail_count += 1
                continue

            zip_bytes = zip_path.stat().st_size
            with zipfile.ZipFile(zip_path, "r") as zf:
                if dest_dir.exists():
                    shutil.rmtree(dest_dir)
                dest_dir.mkdir(parents=True, exist_ok=True)
                zf.extractall(dest_dir)
            zip_path.unlink(missing_ok=True)

            n_files, ext_bytes = _dir_stats(dest_dir)
            dt = round(time.monotonic() - t_one, 1)
            print(f"    OK in {dt}s: zip={zip_bytes/1e6:.1f}MB -> {n_files} files ({ext_bytes/1e6:.1f}MB extracted)", flush=True)
            entry = {
                "category": cat,
                "ref": ref,
                "license": lic,
                "description": desc,
                "status": "ok",
                "local_dir": str(dest_dir),
                "zip_bytes": zip_bytes,
                "extracted_files": n_files,
                "extracted_bytes": ext_bytes,
                "elapsed_sec": dt,
            }
            results.append(entry)
            ok_count += 1
        except Exception as exc:
            zip_path.unlink(missing_ok=True)
            print(f"    ERROR: {exc}", flush=True)
            results.append({"category": cat, "ref": ref, "license": lic, "description": desc, "status": "failed", "error": str(exc)[:200]})
            fail_count += 1

        # Persist manifest after every dataset so partial progress is durable
        MANIFEST_PATH.write_text(
            json.dumps(
                {
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "archive_root": str(OUT_ROOT),
                    "total_ok": ok_count,
                    "total_failed": fail_count,
                    "datasets": results,
                },
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )

    tot_bytes = sum(r.get("extracted_bytes", 0) for r in results if r.get("status") == "ok")
    print(f"KAGGLE_ARCHIVE_DONE: ok={ok_count}/{len(DATASETS)} failed={fail_count} extracted={tot_bytes/1e9:.3f}GB elapsed={time.monotonic()-t0:.1f}s free={_free_gb(ROOT):.1f}GiB", flush=True)
    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
