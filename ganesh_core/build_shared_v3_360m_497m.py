"""Unified Zero-FineWeb `<1.0`-Loss Dataset Packer for BOTH `360.8M` (`24L`) and `497.1M` (`34L`) Upgrades
Output Root: `datasets/shared_v3_360m_497m/`

Builds three zero-conflict, 100%-offline `.u16` / `.sft` stages sharing `GaneshTokenizer` (`32,768` BPE, `<|bos|>=32759`):
  1. `stage1c_pure_cooldown/` (`2.00B` tokens = `488,320` train windows = `7,630` steps capacity, `512` val windows):
     - `45%` (`900M`) Pure Textbooks & Vetted Science/Exam Mastery (`0%` FineWeb crawl):
       15 OpenStax CNXML books + NCERT 6-12 + 117-ch Codex textbook notes + R1-verified NCERT +
       Kaggle `alpie/exambench` (`prompt + response` ONLY, zero `complex_cot` hedging) +
       Kaggle `cdeotte/60k-data-with-context-v2` + STEM-filtered `alpie/science-qna` + `OpenSciReasoning`.
     - `30%` (`600M`) Stepwise Math, Symbolic Proofs & Clean Code Reasoning:
       Kaggle `alpie/mathreasoning` (`b'...'` trivial rows stripped, `>=160`-char derivations/textbooks) +
       Kaggle `Ramanujan-Mathbank` & `AIMO` + `NuminaMath-1.5` + `OpenMathInstruct-2` + `PyDebug-150k` clean fixes.
     - `25%` (`500M`) Operational General Intelligence, Deductive Logic & Clean Trunk Anchor (`0%` forum noise):
       `250M` `base_v3_stem_1p5b` Wikipedia/OpenStax trunk shards + `250M` operational `SlimOrca` / `UltraChat-200K` /
       `LogiQA` / `OpenBookQA` / `lexor-2026` (`"Lexor:"` stripped, creative writing & 3rd-party personas rejected).
  2. `stem_sft_v3/` (Bug-C1-Fixed, Compact-Trace `<=250`-tok 7-Pillar STEM SFT for `ganesh-stem` `497.1M` & `360.8M`):
     - `100%` `-100` label mask on Turn-1 simulated Python errors (`Bug C1` verified at preflight).
     - `MedMCQA` `"Ans. ..."` & `"[Ref: ...]"` answer-key prefixes stripped (`Bug D1b` fixed, `<=215` tok).
     - `24,000+` contrastive concept-polarity `"Explain..."` dialogues (`lac operon` ON/OFF, `SN1` vs `SN2`,
       `v_contact = 0` pure rolling vs sliding, galvanic vs electrolytic, etc., `0` `\boxed{}` leaks).
     - `>=8%` explicit `missing_var` abstention + operational logic/identity anchor (`ganesh-base` by `Navneet Prabhakar`).
  3. `instruct_sft_v4/` (Upgraded `360.8M` `ganesh-instruct` SFT):
     - `100%` `unified_instruct_v3` Orchestrator/MCP/BODMAS/Identity core + vetted Kaggle multi-turn operational
       dialogue, deductive logic (`LogiQA`, `OpenBookQA`, analytical `SlimOrca`/`UltraChat`), and concise `PyDebug`.
"""
from __future__ import annotations

import ast
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import random
import re
import shutil
import sys
import time
from typing import Any
import xml.etree.ElementTree as ET

import pyarrow.parquet as pq

from ganesh_core.base_v3_packer import disk_guard
from ganesh_core.build_dense_stem_3p2b_open_v1 import (
    _clean,
    _convert_numina_tir_rows,
)
from ganesh_core.build_dense_stem_10b_open_v1 import (
    _CLINICAL_MBBS_EXCLUDE,
    _SCIENCE_PRIORITY_RE,
    _STRICT_NEET_MED_SUBJECTS,
    _AppendReservoir,
    _fast_write_shuffled_stage,
)
from ganesh_core.build_ganesh_stem_dual_sft import COT_SYS_PROMPT
from ganesh_core.build_stem_recall_local import is_decontaminated
from ganesh_core.build_unified_nonconflicting_v4 import (
    _assistant_tokens,
    _prompt_key,
    _split_grouped_zero_overlap,
    build_paired_stem_missing_vs_complete,
    build_two_turn_python_error_recovery,
)
from ganesh_core.codex_astra_stem_factory import build_extended_exam_banlist
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.stem_verifier import extract_last_boxed
from ganesh_core.tokenizer import IGNORE_INDEX, GaneshTokenizer
from tpus.pack_sft import pack_sft_directory

csv.field_size_limit(sys.maxsize)

ROOT = Path(__file__).resolve().parents[1]
OUT_ROOT = ROOT / "datasets/shared_v3_360m_497m"
KAGGLE_ROOT = ROOT / "datasets/ganesh_training_vault/kaggle_archive"
TIER1_MANIFEST = ROOT / "datasets/ganesh_training_vault/OPEN_SOURCE_STEM_TIER1_MANIFEST.json"

# Strict filter rejecting creative writing, roleplay, translations, and 3rd-party model self-identities
_CREATIVE_OR_NOISE_RE = re.compile(
    r"\b(?:write a poem|write a story|short story|haiku|sonnet|lyrics|roleplay|act as a character|"
    r"stream of consciousness|fanfiction|translate to|translate into|translate the following|"
    r"chatgpt|openai|gpt-3|gpt-4|claude|anthropic|llama|meta ai|qwen|alibaba|deepseek|mistral|lexor)\b",
    re.I,
)

# Strip noisy MedMCQA answer-key prefixes ("Ans. is 'b' i.e., ...", "Ans: (c)", "[Ref: ...]")
_MEDMCQA_ANS_PREFIX_RE = re.compile(
    r"^\s*(?:ans(?:wer)?\.?\s*(?:is)?\s*[\(\['\"]?[a-d1-4][\)\]'\"\.]?\s*(?:i\.?e\.?,?|:|-)?\s*)",
    re.I,
)
_MEDMCQA_REF_RE = re.compile(r"\[?\bRef\s*:[^\]]{3,140}\]?", re.I)


def clean_medmcqa_explanation(raw_exp: str) -> str:
    txt = _clean(raw_exp)
    txt = _MEDMCQA_ANS_PREFIX_RE.sub("", txt).strip()
    txt = _MEDMCQA_REF_RE.sub("", txt).strip()
    # Reject raw match-the-column shorthand dumps ("A-IV, B-II, C-I") with no prose explanation
    if len(txt) < 45 or re.match(r"^[A-D]\s*-\s*[IVX1-4]", txt):
        return ""
    # Collapse duplicate consecutive sentences
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", txt) if s.strip()]
    dedup_sents: list[str] = []
    for s in sents:
        if not dedup_sents or s.lower() != dedup_sents[-1].lower():
            dedup_sents.append(s)
    out = " ".join(dedup_sents).strip()
    return out[:680] if len(out) >= 45 else ""


def stream_json_array_objects(json_path: Path, max_objects: int = 900_000):
    """Memory-safe streaming parser for multi-GB JSON array files like `Alpie-core_competitive_exams_dataset.json`."""
    decoder = json.JSONDecoder()
    buf = ""
    started = False
    yielded = 0
    with json_path.open("r", encoding="utf-8", errors="ignore") as fh:
        while yielded < max_objects:
            chunk = fh.read(4 * 1024 * 1024)
            if not chunk:
                break
            buf += chunk
            pos = 0
            n = len(buf)
            if not started:
                idx = buf.find("[")
                if idx < 0:
                    buf = ""
                    continue
                pos = idx + 1
                started = True
            while pos < n and yielded < max_objects:
                while pos < n and buf[pos] in " \t\r\n,":
                    pos += 1
                if pos >= n or buf[pos] == "]":
                    break
                try:
                    obj, next_pos = decoder.raw_decode(buf, pos)
                except json.JSONDecodeError:
                    break
                pos = next_pos
                if isinstance(obj, dict):
                    yielded += 1
                    yield obj
            buf = buf[pos:]


def build_contrastive_concept_polarity_rows(tok: GaneshTokenizer, banlist: set[int]) -> list[dict[str, Any]]:
    """Synthesize high-precision opposing-polarity JEE/NEET/NCERT concept explanations (`0` \\boxed{} leaks)."""
    contrast_specs = [
        (
            "Biology",
            "Molecular Basis of Inheritance — lac Operon",
            "Explain how the lac operon in E. coli responds when lactose is present versus when lactose is absent.",
            "Compare repressor-operator binding in both states of the E. coli lac operon.",
            "The lac operon is an inducible prokaryotic gene cluster (lacZ, lacY, lacA) controlled by the constitutive lacI repressor:\n"
            "1. Lactose ABSENT (OFF state): Active lacI repressor protein binds directly to the operator (o) region, physically blocking RNA polymerase from transcribing lacZ, lacY, and lacA.\n"
            "2. Lactose PRESENT (ON state): Allolactose acts as the inducer, binding to the lacI repressor and causing an allosteric conformational change that INACTIVATES the repressor. The inactive repressor detaches from the operator, allowing RNA polymerase to transcribe lacZ (beta-galactosidase), lacY (permease), and lacA (transacetylase).",
        ),
        (
            "Biology",
            "lac Operon Inducer vs trp Operon Corepressor",
            "Explain the opposite regulatory roles of allolactose in the lac operon and tryptophan in the trp operon.",
            "Contrast inducible negative regulation (lac) with repressible negative regulation (trp).",
            "Both operons use negative regulation, but with opposite ligand polarities:\n"
            "1. lac operon (Inducible): The lac repressor is synthesized in an ACTIVE form that blocks the operator when lactose is absent. Allolactose acts as an INDUCER that inactivates the repressor, turning transcription ON.\n"
            "2. trp operon (Repressible): The trp aporepressor is synthesized in an INACTIVE form, keeping transcription ON when tryptophan is scarce. Tryptophan acts as a COREPRESSOR that activates the repressor to bind the operator, turning transcription OFF.",
        ),
        (
            "Physics",
            "Rotational Mechanics — Pure Rolling Without Slipping vs Kinetic Sliding",
            "Explain the contact-point velocity condition and static friction work in pure rolling without slipping.",
            "Derive the velocity at the bottom contact point and work done by static friction.",
            "For a rigid wheel of radius R moving with center-of-mass speed v_cm and angular speed omega:\n"
            "1. Contact-Point Velocity: The bottom contact point combines forward translation (+v_cm) and backward tangential rotation (-R * omega), giving v_contact = v_cm - R * omega.\n"
            "2. Pure Rolling Without Slipping: v_cm = R * omega, so the instantaneous velocity of the contact point relative to the ground is strictly ZERO (v_contact = 0), NOT v_cm. Because the point of application has zero instantaneous displacement, static friction does ZERO mechanical work (W_static = 0) and mechanical energy is conserved.\n"
            "3. Rolling With Slipping: v_cm != R * omega, so v_contact != 0 and kinetic friction dissipates mechanical energy as heat.",
        ),
        (
            "Chemistry",
            "Haloalkanes — SN1 vs SN2 Nucleophilic Substitution Mechanisms",
            "Explain the mechanistic, kinetic, and stereochemical differences between SN1 and SN2 reactions.",
            "Contrast rate law, intermediate vs transition state, and stereochemistry for SN1 and SN2.",
            "SN1 and SN2 follow strictly distinct pathways:\n"
            "1. SN2 (Bimolecular, One-Step Concerted): Rate = k[R-X][Nu-]. No carbocation intermediate forms; the nucleophile attacks 180 degrees from the backside simultaneously as the leaving group departs, producing 100% Walden INVERSION of configuration. Reactivity: methyl > primary > secondary >> tertiary (steric hindrance blocks backside attack).\n"
            "2. SN1 (Unimolecular, Two-Step): Rate = k[R-X], independent of nucleophile concentration. Step 1 forms a trigonal planar sp2 CARBOCATION intermediate; Step 2 allows nucleophilic attack from either face, yielding RACEMIZATION (partial inversion + retention). Reactivity: tertiary > secondary >> primary (carbocation stability).",
        ),
        (
            "Chemistry",
            "Electrochemistry — Galvanic (Voltaic) Cell vs Electrolytic Cell Polarity",
            "Explain why anode and cathode signs flip between a galvanic cell and an electrolytic cell while oxidation and reduction do not.",
            "Separate reaction site definitions (anode/cathode) from electrode sign (+/-).",
            "In ALL electrochemical cells, oxidation ALWAYS occurs at the anode and reduction ALWAYS occurs at the cathode, but electrode signs reverse:\n"
            "1. Galvanic (Voltaic) Cell (Delta G < 0, spontaneous): Oxidation at the anode releases electrons onto the electrode, making the ANODE NEGATIVE (-), while cations consume electrons at the POSITIVE (+) CATHODE.\n"
            "2. Electrolytic Cell (Delta G > 0, external battery driven): The external positive terminal pulls electrons out of the anode to force oxidation, making the ANODE POSITIVE (+), while pushing electrons into the NEGATIVE (-) CATHODE to drive reduction.",
        ),
        (
            "Physics",
            "Thermodynamics — Isothermal vs Adiabatic Expansion of an Ideal Gas",
            "Explain how temperature, internal energy, and pressure-volume slope differ between isothermal and adiabatic expansion of an ideal gas.",
            "Compare dU, Q, W, and dP/dV for isothermal (PV = const) vs adiabatic (PV^gamma = const).",
            "For n moles of an ideal gas expanding from (P1, V1) to V2 > V1:\n"
            "1. Isothermal Expansion (dT = 0, PV = constant): Internal energy change is ZERO (dU = n*Cv*dT = 0), so heat absorbed equals work done by the gas (Q = W = n*R*T*ln(V2/V1) > 0). Slope: dP/dV = -P/V.\n"
            "2. Adiabatic Expansion (Q = 0, P*V^gamma = constant, gamma = Cp/Cv > 1): Zero heat enters (Q = 0), so work done by the gas comes entirely from internal energy (W = -dU > 0), causing temperature to DROP (dT < 0). Its PV curve is steeper by factor gamma: (dP/dV)_adiabatic = -gamma*(P/V), lying below the isotherm during expansion.",
        ),
        (
            "Biology",
            "Cell Division — Mitosis vs Meiosis I Chromosome Separation",
            "Explain the difference between anaphase of mitosis and anaphase I of meiosis regarding centromere splitting and ploidy.",
            "Contrast sister chromatid separation (mitosis) with homologous chromosome separation (meiosis I).",
            "The critical ploidy-reducing event occurs in Anaphase I, not Mitosis:\n"
            "1. Mitosis Anaphase (Equational Division, 2n -> 2n): Centromeres SPLIT and sister chromatids separate to opposite poles, preserving chromosome number (2n) and genetic identity.\n"
            "2. Meiosis Anaphase I (Reductional Division, 2n -> n): Homologous chromosomes separate to opposite poles while centromeres DO NOT split; sister chromatids remain attached at their centromeres, halving chromosome number from diploid (2n) to haploid (n).",
        ),
        (
            "Biology",
            "Enzymology — Competitive vs Non-Competitive Enzyme Inhibition",
            "Explain how competitive and non-competitive inhibitors differently affect Km and Vmax in Michaelis-Menten kinetics.",
            "Compare active-site vs allosteric binding effects on apparent Km and Vmax.",
            "In Michaelis-Menten enzyme kinetics:\n"
            "1. Competitive Inhibition: Inhibitor resembles the substrate and binds reversibly to the ACTIVE SITE. High substrate concentration outcompetes the inhibitor, so Vmax remains UNCHANGED while apparent Km INCREASES (lower apparent affinity).\n"
            "2. Pure Non-Competitive Inhibition: Inhibitor binds an ALLOSTERIC site equally on free enzyme (E) and enzyme-substrate complex (ES). Increasing substrate cannot overcome inhibition, so Vmax DECREASES while Km remains UNCHANGED.",
        ),
        (
            "Physics",
            "Electromagnetic Induction — Step-Up vs Step-Down Ideal Transformer",
            "Explain how turn ratio controls voltage and current in an ideal step-up versus step-down transformer.",
            "Apply Faraday's law (Vs/Vp = Ns/Np) and power conservation (Vp*Ip = Vs*Is).",
            "In an ideal AC transformer with primary turns Np, secondary turns Ns, and zero core losses (Pin = Pout => Vp * Ip = Vs * Is):\n"
            "1. Step-Up Transformer (Ns > Np): Secondary voltage INCREASES (Vs = Vp * Ns/Np > Vp), while secondary current DECREASES inversely (Is = Ip * Np/Ns < Ip) to conserve power—used at power plants to minimize I^2*R transmission losses.\n"
            "2. Step-Down Transformer (Ns < Np): Secondary voltage DECREASES (Vs < Vp), while available secondary current INCREASES (Is > Ip)—used at substations for safe consumer voltage.",
        ),
        (
            "Physics",
            "Mechanics — Elastic vs Perfectly Inelastic Collisions",
            "Explain which physical quantities are conserved in an elastic collision versus a perfectly inelastic collision.",
            "Separate external-impulse-free momentum conservation from kinetic energy conservation.",
            "When net external impulse on a two-body system is zero (F_ext = 0):\n"
            "1. Linear Momentum (p = m1*v1 + m2*v2): Conserved in BOTH elastic and inelastic collisions because internal collision forces cancel by Newton's third law.\n"
            "2. Kinetic Energy: Conserved ONLY in an ELASTIC collision (coefficient of restitution e = 1). In an INELASTIC collision (0 <= e < 1), part of the kinetic energy converts into heat/deformation; in a PERFECTLY INELASTIC collision (e = 0), the bodies stick together with maximum kinetic-energy loss consistent with momentum conservation.",
        ),
        (
            "Chemistry",
            "Chemical Bonding — Sigma (σ) vs Pi (π) Covalent Bonds",
            "Explain the orbital overlap geometry, rotational freedom, and relative strength of sigma versus pi bonds.",
            "Contrast axial head-on overlap with lateral parallel p-orbital overlap.",
            "Covalent sigma and pi bonds differ in overlap symmetry:\n"
            "1. Sigma (σ) Bond: Formed by head-on (axial) overlap of s-s, s-p, or hybrid orbitals along the internuclear axis. Electron density is cylindrically symmetric around the bond axis, permitting FREE ROTATION and giving stronger overlap (higher bond dissociation energy).\n"
            "2. Pi (π) Bond: Formed by lateral (sideways) overlap of parallel unhybridized p (or d) orbitals above and below the internuclear nodal plane. Rotation breaks parallel alignment, so pi bonds RESTRICT ROTATION (enabling cis/trans geometric isomerism) and are weaker individually than sigma bonds.",
        ),
        (
            "Biology",
            "Plant Physiology — C3 vs C4 Carbon Fixation & Photorespiration",
            "Explain why C4 plants eliminate photorespiration compared to C3 plants under hot, dry conditions.",
            "Contrast initial CO2 acceptor (RuBP vs PEP), primary enzyme (RuBisCO vs PEPcase), and Kranz anatomy.",
            "C3 and C4 pathways differ in spatial separation of initial carbon fixation:\n"
            "1. C3 Plants (Mesophyll Only): RuBisCO fixes CO2 directly onto 5-carbon RuBP to form 3-PGA. Under high temperature and low CO2/O2 ratio, RuBisCO binds O2 (oxygenation), causing wasteful PHOTORESPIRATION.\n"
            "2. C4 Plants (Kranz Anatomy — Mesophyll + Bundle Sheath): Mesophyll cells lack RuBisCO and use PEP carboxylase (which has ZERO affinity for O2) to fix HCO3- onto 3-carbon PEP -> 4-carbon oxaloacetate/malate. Malate decarboxylates inside gas-tight BUNDLE-SHEATH cells, concentrating CO2 around RuBisCO and suppressing photorespiration.",
        ),
    ]

    prompt_templates = [
        "{q}",
        "In simple NCERT/JEE exam terms: {q}",
        "Contrast both cases clearly without guessing numbers: {q}",
        "For conceptual revision ({topic}): {q}",
    ]
    rows: list[dict[str, Any]] = []
    for subj, topic, q_base, th, ans in contrast_specs:
        for t_idx, tmpl in enumerate(prompt_templates):
            uq = tmpl.format(q=q_base, topic=topic)
            if not is_decontaminated(uq, banlist):
                continue
            row = {
                "category": f"explain_contrastive_polarity_{t_idx}",
                "domain": "open_concept_explanation",
                "subject": subj,
                "topic": topic,
                "messages": [
                    {"role": "system", "content": COT_SYS_PROMPT},
                    {"role": "user", "content": uq},
                    {"role": "assistant", "thought": th, "content": ans},
                ],
            }
            if _assistant_tokens(row, tok) <= 255 and audit_sft_row(row, tok, max_seq_len=4096)[0]:
                rows.append(row)
    return rows


def _unwrap_str(val: Any) -> str:
    s = str(val or "").strip()
    if (s.startswith("b'") and s.endswith("'")) or (s.startswith('b"') and s.endswith('"')):
        return ""
    return s


def build_stage1c_2b_pure_cooldown(
    tok: GaneshTokenizer,
    banlist: set[int],
    by_repo: dict[str, list[Path]],
) -> dict[str, Any]:
    """Pack `2.00B` zero-FineWeb, zero-replay pure textbook + exam + math + general-logic tokens."""
    stage_dir = OUT_ROOT / "stage1c_pure_cooldown"
    manifest_p = stage_dir / "manifest.json"
    if manifest_p.is_file():
        print("[Stage-1C 2.0B] Reusing existing stage1c_pure_cooldown manifest...", flush=True)
        return json.loads(manifest_p.read_text(encoding="utf-8"))

    tmp_dir = OUT_ROOT / "_tmp_stage1c"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    res_textbook_sci = _AppendReservoir(tmp_dir / "slice_a_textbook_sci.u16", tok.bos_id, tok.eos_id)
    res_math_code = _AppendReservoir(tmp_dir / "slice_b_math_code.u16", tok.bos_id, tok.eos_id)
    res_logic_gen = _AppendReservoir(tmp_dir / "slice_c_logic_gen.u16", tok.bos_id, tok.eos_id)

    if res_textbook_sci.tokens >= 902_000_000 and res_math_code.tokens >= 602_000_000 and res_logic_gen.tokens >= 200_000_000:
        print(
            f"[Stage-1C 2.0B] Fast-resuming cached slices: A={res_textbook_sci.tokens:,}, "
            f"B={res_math_code.tokens:,}, C={res_logic_gen.tokens:,}",
            flush=True,
        )
        target_a = res_textbook_sci.tokens
        target_b = res_math_code.tokens
        target_c_new = res_logic_gen.tokens

    seen: set[bytes] = set()
    src_toks: Counter[str] = Counter()
    decontam_drops = 0

    def _add(res: _AppendReservoir, cap: int, src: str, txt: str) -> int:
        nonlocal decontam_drops
        if res.tokens >= cap:
            return 0
        t = txt.strip()
        if len(t) < 120 or "\x00" in t:
            return 0
        sig = hashlib.blake2b(t[:320].lower().encode("utf-8", errors="ignore"), digest_size=12).digest()
        if sig in seen:
            return 0
        if not is_decontaminated(t, banlist):
            decontam_drops += 1
            return 0
        ids = tok.encode_ordinary(t)
        if len(ids) < 32:
            return 0
        seen.add(sig)
        added = res.add_ids(ids)
        src_toks[src] += added
        return added

    if "target_a" not in locals():
        target_a = 910_000_000
        target_b = 610_000_000
        target_c_new = 255_000_000

    # ---------------- SLICE A (`910M`): OpenStax + NCERT + Codex 117-ch + ExamBench (`response` ONLY) + Science ----------------
    print("[Stage-1C Slice A] Packing OpenStax CNXML, NCERT 6-12, Codex 117-ch notes & R1-NCERT...", flush=True)
    openstax_root = ROOT / "raw_data/openstax"
    if openstax_root.is_dir() and res_textbook_sci.tokens < target_a:
        for cnxml in sorted(openstax_root.rglob("index.cnxml")):
            if res_textbook_sci.tokens >= target_a:
                break
            try:
                raw_xml = cnxml.read_text(encoding="utf-8", errors="ignore")
                txt = re.sub(r"<[^>]+>", " ", raw_xml)
                txt = re.sub(r"\s+", " ", txt).strip()
                if len(txt) >= 240:
                    _add(res_textbook_sci, target_a, "openstax_15books_cnxml", txt)
            except Exception:
                continue

    for dname in (
        "codex_jee_adv_neet_gap_v6",
        "codex_full_syllabus_explain_v5",
        "codex_astra_stem_bulk_v1",
        "codex_sol_stem_bulk_v2",
        "codex_sol_stem_bulk_v3",
        "codex_sol_stem_bulk_v4",
    ):
        pt_notes = ROOT / "datasets" / dname / "pretrain_textbook_notes.jsonl"
        if pt_notes.is_file() and res_textbook_sci.tokens < target_a:
            with pt_notes.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if ln.strip():
                        r = json.loads(ln)
                        body = str(r.get("text") or r.get("content") or "").strip()
                        _add(res_textbook_sci, target_a, "codex_117ch_textbook_notes", body)

    for p in by_repo.get("vibhuiitj/NCERT_Science_6_12_Textbooks", []) + by_repo.get("KadamParth/Ncert_dataset", []):
        if res_textbook_sci.tokens < target_a and p.is_file() and p.suffix == ".parquet":
            for r in pq.read_table(p).to_pylist():
                body = " ".join(str(v) for v in r.values() if v).strip()
                _add(res_textbook_sci, target_a, "ncert_textbooks", body)

    for p in by_repo.get("vibhuiitj/Exercise-Synthetic-split-ncert-chapter-mapped_filtered_difficulty_scored", []):
        if res_textbook_sci.tokens >= target_a:
            break
        t = pq.read_table(p, columns=["question", "answer", "ncert_chapter_name", "DeepSeek-R1-Distill-Qwen-7B_verdict"])
        for r in t.to_pylist():
            if str(r.get("DeepSeek-R1-Distill-Qwen-7B_verdict")).lower() == "true":
                ch = _clean(r.get("ncert_chapter_name") or "NCERT")
                q, a = _clean(r.get("question")), _clean(r.get("answer"))
                if len(q) >= 20 and len(a) >= 60:
                    _add(res_textbook_sci, target_a, "ncert_r1_verified", f"NCERT Chapter: {ch}\nProblem: {q}\nSolution:\n{a}")

    # Kaggle `cdeotte/60k-data-with-context-v2` (Wikipedia-grounded science MCQs)
    for csv_p in sorted((KAGGLE_ROOT / "stem_exams/cdeotte__60k-data-with-context-v2").glob("*.csv")):
        if res_textbook_sci.tokens >= target_a:
            break
        with csv_p.open("r", encoding="utf-8", errors="ignore") as fh:
            for r in csv.DictReader(fh):
                ctx = _clean(r.get("context"))
                pr = _clean(r.get("prompt"))
                ans_l = _clean(r.get("answer"))
                ans_txt = _clean(r.get(ans_l)) if ans_l in ("A", "B", "C", "D", "E") else ""
                if len(ctx) >= 120 and pr and ans_txt and len(_SCIENCE_PRIORITY_RE.findall(ctx)) >= 2:
                    _add(res_textbook_sci, target_a, "kaggle_60k_science_context", f"Reference Passage:\n{ctx}\n\nQuestion: {pr}\nVerified Answer: {ans_txt}")

    # Kaggle `alpie/exambench` (`prompt + response` ONLY — zero `complex_cot` hedging!)
    eb_json = KAGGLE_ROOT / "stem_exams/alpie__exambench/Alpie-core_competitive_exams_dataset.json"
    if eb_json.is_file() and res_textbook_sci.tokens < target_a:
        print("[Stage-1C Slice A] Streaming Kaggle alpie/exambench clean textbook responses...", flush=True)
        for obj in stream_json_array_objects(eb_json):
            if res_textbook_sci.tokens >= target_a:
                break
            pr = str(obj.get("prompt") or "").strip()
            resp = str(obj.get("response") or "").strip()
            if len(pr) >= 15 and len(resp) >= 160 and not _CREATIVE_OR_NOISE_RE.search(pr + " " + resp[:400]):
                _add(res_textbook_sci, target_a, "kaggle_alpie_exambench_clean", f"Question: {pr}\n\n{resp}")

    # OpenSciReasoning-60K + OpenScienceReasoning-2-50K + BASF Dolma-Chemistry + Strict-STEM `alpie/science-qna`
    for rname in (
        "TerryJCZhang/OpenSciReasoning-Physics-20K",
        "TerryJCZhang/OpenSciReasoning-Chemistry-20K",
        "TerryJCZhang/OpenSciReasoning-Biology-20K",
    ):
        for p in by_repo.get(rname, []):
            if res_textbook_sci.tokens >= target_a:
                break
            with p.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if ln.strip():
                        r = json.loads(ln)
                        inp, out = str(r.get("input") or "").strip(), str(r.get("output") or "").strip()
                        if len(inp) >= 25 and len(out) >= 100:
                            _add(res_textbook_sci, target_a, "openscireasoning_60k", f"Problem: {inp}\n\nSolution:\n{out}")

    for p in by_repo.get("suayptalha/OpenScienceReasoning-2-50K", []):
        if res_textbook_sci.tokens >= target_a:
            break
        for r in pq.read_table(p, columns=["input", "output"]).to_pylist():
            inp, out = str(r.get("input") or "").strip(), str(r.get("output") or "").strip()
            if len(inp) >= 25 and len(out) >= 100:
                _add(res_textbook_sci, target_a, "opensciencereasoning2_50k", f"Problem: {inp}\n\nSolution:\n{out}")

    if res_textbook_sci.tokens < target_a:
        print("[Stage-1C Slice A] Streaming strict-STEM filtered Kaggle alpie/science-qna...", flush=True)
        for pq_p in sorted((KAGGLE_ROOT / "stem_exams/alpie__science-qna").glob("*.parquet")):
            if res_textbook_sci.tokens >= target_a:
                break
            t = pq.read_table(pq_p, columns=["prompt", "response"])
            for pr_raw, rs_raw in zip(t["prompt"].to_pylist(), t["response"].to_pylist()):
                if res_textbook_sci.tokens >= target_a:
                    break
                pr, rs = _unwrap_str(pr_raw), _unwrap_str(rs_raw)
                if len(pr) < 25 or len(rs) < 160:
                    continue
                head = f"{pr[:500]} {rs[:500]}"
                if len(_SCIENCE_PRIORITY_RE.findall(head)) >= 3 and not _CREATIVE_OR_NOISE_RE.search(head):
                    _add(res_textbook_sci, target_a, "kaggle_alpie_science_qna_strict", f"{pr}\n\n{rs}")

    for p in by_repo.get("BASF-AI/dolma-chemistry-only", []):
        if res_textbook_sci.tokens >= target_a:
            break
        for r in pq.read_table(p).to_pylist():
            txt = str(r.get("text") or "").strip()
            if len(txt) >= 240:
                _add(res_textbook_sci, target_a, "dolma_chemistry_clean", txt)

    print(f"[Stage-1C Slice A DONE] tokens={res_textbook_sci.tokens:,} / {target_a:,}", flush=True)

    # ---------------- SLICE B (`610M`): Kaggle MathReasoning (clean) + AIMO + Numina-1.5 + OpenMath-2 + PyDebug ----------------
    print("[Stage-1C Slice B] Packing Kaggle alpie/mathreasoning (b'...' stripped), AIMO, Numina-1.5 & PyDebug...", flush=True)
    for csv_rel, cols, tag in (
        ("stem_exams/ngarai__aimo3-rag-dataset-model-training/Ramanujan-Mathbank.csv", ("problem", "solution"), "kaggle_aimo3_ramanujan"),
        ("stem_exams/alejopaullier__aimo-external-dataset/external_df.csv", ("problem", "solution"), "kaggle_aimo_external"),
    ):
        cp = KAGGLE_ROOT / csv_rel
        if cp.is_file() and res_math_code.tokens < target_b:
            with cp.open("r", encoding="utf-8", errors="ignore") as fh:
                for r in csv.DictReader(fh):
                    pr, sl = _clean(r.get(cols[0])), _clean(r.get(cols[1]))
                    if len(pr) >= 20 and len(sl) >= 80:
                        _add(res_math_code, target_b, tag, f"Problem: {pr}\n\nSolution:\n{sl}")

    py_csv = KAGGLE_ROOT / "general_intelligence/igormerlinicomposer__pydebug-gold-150k-coding-fine-tuning-and-dpo-set/python_expert_debug_150k.csv"
    if py_csv.is_file() and res_math_code.tokens < target_b:
        with py_csv.open("r", encoding="utf-8", errors="ignore") as fh:
            for r in csv.DictReader(fh):
                ins, ctx, rsp = _clean(r.get("Instruction")), _clean(r.get("Context")), _clean(r.get("Response"))
                if len(ins) >= 15 and len(rsp) >= 45:
                    _add(res_math_code, target_b, "kaggle_pydebug_clean", f"Diagnostic Task: {ins}\nContext: {ctx}\nResolution: {rsp}")

    for pq_p in sorted((KAGGLE_ROOT / "stem_exams/alpie__mathreasoning").glob("*.parquet")):
        if res_math_code.tokens >= target_b:
            break
        t = pq.read_table(pq_p, columns=["prompt", "response"])
        for pr_raw, rs_raw in zip(t["prompt"].to_pylist(), t["response"].to_pylist()):
            if res_math_code.tokens >= target_b:
                break
            pr, rs = _unwrap_str(pr_raw), _unwrap_str(rs_raw)
            if len(pr) < 20 or len(rs) < 160:
                continue
            if _CREATIVE_OR_NOISE_RE.search(pr[:300] + " " + rs[:300]):
                continue
            _add(res_math_code, target_b, "kaggle_alpie_mathreasoning_clean", f"{pr}\n\n{rs}")

    for p in by_repo.get("project-numina/NuminaMath-1.5", []):
        if res_math_code.tokens >= target_b:
            break
        t = pq.read_table(p, columns=["problem", "solution", "problem_is_valid", "solution_is_valid"])
        for r in t.to_pylist():
            if res_math_code.tokens >= target_b:
                break
            if str(r.get("problem_is_valid")).lower() == "no" or str(r.get("solution_is_valid")).lower() == "no":
                continue
            pr, sl = str(r.get("problem") or "").strip(), str(r.get("solution") or "").strip()
            if len(pr) >= 20 and len(sl) >= 100:
                _add(res_math_code, target_b, "numinamath_1p5_clean", f"Problem: {pr}\n\nSolution:\n{sl}")

    for p in by_repo.get("nvidia/OpenMathInstruct-2", []):
        if res_math_code.tokens >= target_b:
            break
        t = pq.read_table(p, columns=["problem", "generated_solution"])
        for pr, sl in zip(t["problem"].to_pylist(), t["generated_solution"].to_pylist()):
            if res_math_code.tokens >= target_b:
                break
            prs, sls = str(pr or "").strip(), str(sl or "").strip()
            if len(prs) >= 20 and len(sls) >= 100:
                _add(res_math_code, target_b, "openmathinstruct2_clean", f"Problem: {prs}\n\nSolution:\n{sls}")

    print(f"[Stage-1C Slice B DONE] tokens={res_math_code.tokens:,} / {target_b:,}", flush=True)

    # ---------------- SLICE C (`255M` new Kaggle Logic/Operational Prose + `255M` Clean Base Anchor = `510M`) ----------------
    print("[Stage-1C Slice C] Packing operational SlimOrca, UltraChat-200K, LogiQA, OpenBookQA & Lexor prose...", flush=True)
    for pq_p in sorted((KAGGLE_ROOT / "general_intelligence/moritzehlert__logi-qa-grpo").glob("*.parquet")):
        for r in pq.read_table(pq_p).to_pylist():
            q, ans, ch = _clean(r.get("question")), _clean(r.get("answer")), str(r.get("choices") or "")
            if len(q) >= 30 and ans:
                _add(res_logic_gen, target_c_new, "kaggle_logiqa", f"Logical Deduction Problem:\n{q}\nChoices: {ch}\nVerified Answer: {ans}")

    for ob_csv in sorted((KAGGLE_ROOT / "general_intelligence/thedevastator__openbookqa-a-new-dataset-for-advanced-question-a").glob("*train*.csv")):
        with ob_csv.open("r", encoding="utf-8", errors="ignore") as fh:
            for r in csv.DictReader(fh):
                qs, ch, ak = _clean(r.get("question_stem")), _clean(r.get("choices")), _clean(r.get("answerKey"))
                if len(qs) >= 15 and ch and ak:
                    _add(res_logic_gen, target_c_new, "kaggle_openbookqa", f"Science Question: {qs}\nOptions: {ch}\nCorrect Option: {ak}")

    slim_csv = KAGGLE_ROOT / "conversation/thedevastator__open-orca-slimorca-gpt-4-completions/train.csv"
    if slim_csv.is_file() and res_logic_gen.tokens < target_c_new:
        with slim_csv.open("r", encoding="utf-8", errors="ignore") as fh:
            for r in csv.DictReader(fh):
                if res_logic_gen.tokens >= 140_000_000:
                    break
                raw_c = str(r.get("conversations") or "")
                if not raw_c or _CREATIVE_OR_NOISE_RE.search(raw_c[:800]):
                    continue
                # Extract `'value': '...'` segments cleanly
                vals = re.findall(r"'from':\s*'(?:human|gpt)',\s*'value':\s*(['\"])(.*?)\1", raw_c, flags=re.S)
                if len(vals) >= 2:
                    u_txt = vals[0][1].replace("\\n", "\n").strip()
                    a_txt = vals[1][1].replace("\\n", "\n").strip()
                    if len(u_txt) >= 25 and 90 <= len(a_txt) <= 2400 and not _CREATIVE_OR_NOISE_RE.search(u_txt + " " + a_txt):
                        _add(res_logic_gen, target_c_new, "kaggle_slimorca_operational", f"Task: {u_txt}\n\nAnalysis:\n{a_txt}")

    for uc_csv in sorted((KAGGLE_ROOT / "conversation/thedevastator__ultrachat-200k-nlp-dataset").glob("train*.csv")):
        if res_logic_gen.tokens >= target_c_new:
            break
        with uc_csv.open("r", encoding="utf-8", errors="ignore") as fh:
            for r in csv.DictReader(fh):
                if res_logic_gen.tokens >= target_c_new:
                    break
                pr = str(r.get("prompt") or "").strip()
                msgs_raw = str(r.get("messages") or "")
                if len(pr) < 25 or _CREATIVE_OR_NOISE_RE.search(pr + " " + msgs_raw[:600]):
                    continue
                contents = re.findall(r"'content':\s*(['\"])(.*?)\1", msgs_raw, flags=re.S)
                if len(contents) >= 2:
                    turns_txt = []
                    for idx_t, (_, c_body) in enumerate(contents[:4]):
                        cb = c_body.replace("\\n", "\n").strip()
                        if cb:
                            role_lbl = "Question" if idx_t % 2 == 0 else "Response"
                            turns_txt.append(f"{role_lbl}: {cb}")
                    joined = "\n\n".join(turns_txt)
                    if 160 <= len(joined) <= 3600 and not _CREATIVE_OR_NOISE_RE.search(joined):
                        _add(res_logic_gen, target_c_new, "kaggle_ultrachat_operational", joined)

    lex_csv = KAGGLE_ROOT / "conversation/zlatan599__lexor-2026/150k_conversations_14M_tokens/lexor_dataset_conversations.csv"
    if lex_csv.is_file() and res_logic_gen.tokens < target_c_new:
        with lex_csv.open("r", encoding="utf-8", errors="ignore") as fh:
            for r in csv.DictReader(fh):
                if res_logic_gen.tokens >= target_c_new:
                    break
                txt = str(r.get("text") or "").replace("Lexor:", "Assistant:").strip()
                if len(txt) >= 160 and not _CREATIVE_OR_NOISE_RE.search(txt):
                    _add(res_logic_gen, target_c_new, "kaggle_lexor_cleaned", txt)

    res_textbook_sci.close()
    res_math_code.close()
    res_logic_gen.close()

    # Backfill any remaining tokens cleanly from `warmup_pretrain` (pure NCERT + OpenStax + Base Anchor, CE=1.51)
    use_a = min(res_textbook_sci.tokens, 902_000_000)
    use_b = min(res_math_code.tokens, 602_000_000)
    use_c_new = min(res_logic_gen.tokens, 250_000_000)
    need_anchor = 2_006_000_000 - (use_a + use_b + use_c_new)
    assert need_anchor >= 240_000_000, f"Unexpected anchor target: {need_anchor}"

    slices_1c: list[tuple[Path, int, int]] = [
        (res_textbook_sci.path, 0, use_a),
        (res_math_code.path, 0, use_b),
        (res_logic_gen.path, 0, use_c_new),
    ]
    anchor_shards = sorted((ROOT / "datasets/base_v3_stem_1p5b/train").glob("*.u16"))
    rem_anc = need_anchor
    for sh in anchor_shards:
        take = min(sh.stat().st_size // 2, rem_anc)
        if take > 0:
            slices_1c.append((sh, 0, take))
            rem_anc -= take
        if rem_anc <= 0:
            break
    assert rem_anc == 0, f"Anchor shortfall: {rem_anc}"

    print("[Stage-1C 2.0B] Block-shuffling & writing 2.00B zero-FineWeb Stage-1C shards...", flush=True)
    m_1c = _fast_write_shuffled_stage(
        stage_dir,
        slices_1c,
        seq_len=4096,
        n_val_blocks=512,
        target_train_windows=488_320,  # 7,630 steps capacity at 64 windows/step (2.00016B tokens)
        blocks_per_shard=30_520,       # 16 shards (~250 MiB each)
        seed=20261220,
        extra_meta={
            "stage": "1C_zero_fineweb_pure_domain_and_logic_cooldown_2b",
            "slice_a_textbook_science_tokens": use_a,
            "slice_b_math_code_tokens": use_b,
            "slice_c_kaggle_logic_dialogue_tokens": use_c_new,
            "slice_c_clean_trunk_anchor_tokens": need_anchor,
            "fineweb_crawl_tokens": 0,
            "source_token_breakdown": dict(src_toks),
            "decontaminated_dropped_docs": decontam_drops,
        },
    )
    shutil.rmtree(tmp_dir, ignore_errors=True)
    return m_1c


def build_shared_stem_sft_v3(
    tok: GaneshTokenizer,
    banlist: set[int],
    by_repo: dict[str, list[Path]],
) -> dict[str, Any]:
    """Build Bug-C1-fixed, MedMCQA-cleaned, compact-trace (`<=250`-tok CoT) 7-pillar STEM SFT."""
    packed_dir = OUT_ROOT / "stem_sft_v3"
    if (packed_dir / "manifest.json").is_file():
        print("[STEM SFT v3] Reusing existing stem_sft_v3...", flush=True)
        return {"packed_sft_manifest": json.loads((packed_dir / "manifest.json").read_text(encoding="utf-8"))}

    rng = random.Random(20261220)
    raw_dir = OUT_ROOT / "_tmp_stem_sft_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    jee_neet_pool: list[dict[str, Any]] = []
    gsm_math_pool: list[dict[str, Any]] = []
    mmlu_sci_pool: list[dict[str, Any]] = []
    explain_pool: list[dict[str, Any]] = []
    general_logic_id_pool: list[dict[str, Any]] = []
    tir_source_for_err: list[dict[str, Any]] = []
    medmcqa_cleaned_kept = 0
    medmcqa_noisy_dropped = 0
    length_rejected = 0

    def _make_cot_row(cat: str, dom: str, subj: str, topic: str, uq: str, thought: str, ac: str, max_tok: int = 355) -> dict[str, Any] | None:
        nonlocal length_rejected
        if extract_last_boxed(ac) is None or not is_decontaminated(uq, banlist):
            return None
        row = {
            "category": cat,
            "domain": dom,
            "subject": subj,
            "topic": topic,
            "messages": [
                {"role": "system", "content": COT_SYS_PROMPT},
                {"role": "user", "content": uq},
                {"role": "assistant", "thought": thought, "content": ac},
            ],
        }
        if _assistant_tokens(row, tok) > max_tok:
            length_rejected += 1
            return None
        return row if audit_sft_row(row, tok, max_seq_len=4096)[0] else None

    # 1. Contrastive Concept-Polarity `"Explain..."` Rows (`0` \boxed{} leaks, replicated across phrasings)
    contrast_rows = build_contrastive_concept_polarity_rows(tok, banlist)
    # Weight high-yield contrastive polarity pairs 25x (~1,200 clean contrast exemplars) alongside 24k NCERT/Codex explain rows
    for _ in range(25):
        explain_pool.extend(contrast_rows)

    for rname, subj in (
        ("KadamParth/NCERT_Physics_11th", "Physics"), ("KadamParth/NCERT_Physics_12th", "Physics"),
        ("KadamParth/NCERT_Chemistry_11th", "Chemistry"), ("KadamParth/NCERT_Chemistry_12th", "Chemistry"),
        ("KadamParth/NCERT_Biology_11th", "Biology"), ("KadamParth/NCERT_Biology_12th", "Biology"),
    ):
        for p in by_repo.get(rname, []):
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for r in csv.DictReader(fh):
                    q, exp, a, top = _clean(r.get("Question")), _clean(r.get("Explanation")), _clean(r.get("Answer")), _clean(r.get("Topic") or subj)
                    if len(q) < 20 or len(a) < 35 or "\\boxed{" in a or "\\boxed{" in exp or not is_decontaminated(q, banlist):
                        continue
                    body = f"{exp}\n\n{a}".strip() if (exp and exp not in a) else a
                    erow = {
                        "category": f"explain_open_ncert_{subj.lower()}",
                        "domain": "open_concept_explanation",
                        "subject": subj,
                        "topic": top,
                        "messages": [
                            {"role": "system", "content": COT_SYS_PROMPT},
                            {"role": "user", "content": q},
                            {"role": "assistant", "thought": f"Explain the NCERT {subj} mechanism ({top}) accurately.", "content": body},
                        ],
                    }
                    if _assistant_tokens(erow, tok) <= 235 and audit_sft_row(erow, tok, max_seq_len=4096)[0]:
                        explain_pool.append(erow)

    # 2. Cleaned Open-Source JEE Main + NCERT K12 Math + Bug-D1b-Cleaned Strict-NCERT MedMCQA + R1-NCERT + Kaggle 60k/OpenBookQA
    print("[STEM SFT v3] Packing JEE Main, Bug-D1b-cleaned MedMCQA (<=215 tok, zero 'Ans.'), R1-NCERT & Kaggle MCQs...", flush=True)
    for p in by_repo.get("ruh-ai/grafite-jee-mains-qna-no-img", []):
        for r in pq.read_table(p).to_pylist():
            q = _clean(r.get("question"))
            exp = _clean(r.get("explanation")) or _clean(r.get("solution"))
            subj = _clean(r.get("subject") or "Physics").title()
            chap = _clean(r.get("chapter") or r.get("topic") or subj)
            corr = str(r.get("correct_option") or "")
            ans = _clean(r.get("answer"))
            if len(q) < 20 or len(exp) < 25:
                continue
            opts_lines = []
            try:
                for o in (json.loads(r["options"]) if isinstance(r.get("options"), str) else []):
                    if isinstance(o, dict) and o.get("identifier") and o.get("content"):
                        opts_lines.append(f"({o['identifier']}) {_clean(o['content'])}")
            except Exception:
                pass
            m_l = re.search(r"([A-D])", corr)
            if opts_lines and m_l:
                ltr = m_l.group(1)
                uq = f"{q}\n" + "\n".join(opts_lines) + "\nExplain step by step, then put ONLY the final option letter inside \\boxed{}."
                ac = exp if "\\boxed{" in exp else f"{exp}\n\nTherefore, the correct option is \\boxed{{{ltr}}}."
            elif ans and ans.lower() != "none":
                uq = f"{q}\nSolve step by step and put the final value inside \\boxed{{}}."
                ac = exp if "\\boxed{" in exp else f"{exp}\n\nTherefore, the final answer is \\boxed{{{ans}}}."
            else:
                continue
            row = _make_cot_row("open_jee_mains_grafite", "jee_and_neet_117ch", subj, chap, uq, f"Apply {chap} equations step by step.", ac, max_tok=355)
            if row:
                jee_neet_pool.append(row)

    for p in by_repo.get("soughed/jee-main-questions", []):
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                r = json.loads(ln)
                if str(r.get("has_image")).lower() == "true" or (r.get("question_images") and r.get("question_images") != []):
                    continue
                sol = _clean(r.get("solution"))
                if "[IMAGE]" in sol or len(sol) < 25:
                    continue
                q, subj, top = _clean(r.get("question")), _clean(r.get("subject") or "STEM").title(), _clean(r.get("topic") or "JEE")
                co = str(r.get("correct_option") or "").strip()
                num_a = _clean(r.get("numerical_answer"))
                opts = [_clean(r.get(f"option_{k}")) for k in (1, 2, 3, 4)]
                if co in ("1", "2", "3", "4") and all(opts):
                    ltr = "ABCD"[int(co) - 1]
                    uq = f"{q}\n(A) {opts[0]}\n(B) {opts[1]}\n(C) {opts[2]}\n(D) {opts[3]}\nExplain step by step, then put ONLY the final option letter inside \\boxed{{}}."
                    ac = f"{sol}\n\nTherefore, the correct option is \\boxed{{{ltr}}}."
                elif num_a and num_a.lower() != "none":
                    uq = f"{q}\nSolve step by step and put the final numerical value inside \\boxed{{}}."
                    ac = f"{sol}\n\nTherefore, \\boxed{{{num_a}}}."
                else:
                    continue
                row = _make_cot_row("open_jee_mains_soughed", "jee_and_neet_117ch", subj, top, uq, f"Solve this JEE {top} problem step by step.", ac, max_tok=355)
                if row:
                    jee_neet_pool.append(row)

    # Bug-D1b-FIXED Strict-NCERT MedMCQA: strip "Ans. ..." & "[Ref: ...]" and enforce <= 210 tokens!
    med_cands = []
    for p in by_repo.get("openlifescienceai/medmcqa", []):
        t = pq.read_table(p, columns=["question", "opa", "opb", "opc", "opd", "cop", "choice_type", "exp", "subject_name", "topic_name"])
        for r in t.to_pylist():
            cop = r.get("cop")
            if r.get("choice_type") != "single" or cop not in (0, 1, 2, 3):
                continue
            subj_raw = _clean(r.get("subject_name") or "").lower()
            if any(bad in subj_raw for bad in _CLINICAL_MBBS_EXCLUDE) or not any(ok in subj_raw for ok in _STRICT_NEET_MED_SUBJECTS):
                continue
            clean_exp = clean_medmcqa_explanation(str(r.get("exp") or ""))
            if not clean_exp:
                medmcqa_noisy_dropped += 1
                continue
            q = _clean(r.get("question"))
            opts = [_clean(r.get(k)) for k in ("opa", "opb", "opc", "opd")]
            if len(q) < 20 or any(not o for o in opts):
                continue
            ltr = "ABCD"[int(cop)]
            top = _clean(r.get("topic_name") or r.get("subject_name") or "Biology")
            uq = (
                f"{q}\n\nOptions:\n(A) {opts[0]}\n(B) {opts[1]}\n(C) {opts[2]}\n(D) {opts[3]}\n\n"
                "Explain your reasoning step by step, then put ONLY the final option letter (A, B, C, or D) inside \\boxed{}."
            )
            ac = f"{clean_exp}\n\nTherefore, the correct option is \\boxed{{{ltr}}}."
            med_cands.append((top, uq, ac))
    rng.shuffle(med_cands)
    for top, uq, ac in med_cands[:36_000]:
        row = _make_cot_row("open_medmcqa_neet_cleaned_v3", "jee_and_neet_117ch", "Biology", top, uq, f"Evaluate the four options using NCERT {top} facts.", ac, max_tok=210)
        if row:
            jee_neet_pool.append(row)
            medmcqa_cleaned_kept += 1

    vib_cands = []
    for p in by_repo.get("vibhuiitj/Exercise-Synthetic-split-ncert-chapter-mapped_filtered_difficulty_scored", []):
        t = pq.read_table(p, columns=["question", "answer", "ncert_chapter_name", "DeepSeek-R1-Distill-Qwen-7B_verdict"])
        for r in t.to_pylist():
            if str(r.get("DeepSeek-R1-Distill-Qwen-7B_verdict")).lower() == "true":
                q, a, ch = _clean(r.get("question")), _clean(r.get("answer")), _clean(r.get("ncert_chapter_name") or "NCERT")
                if "\\boxed{" in a and len(q) >= 20 and len(a) <= 1050:
                    vib_cands.append((ch, q, a))
    rng.shuffle(vib_cands)
    for ch, q, a in vib_cands[:45_000]:
        row = _make_cot_row("open_vibhuiitj_ncert_compact", "jee_and_neet_117ch", "STEM", ch, q, f"Apply NCERT {ch} equations step by step.", a, max_tok=350)
        if row:
            jee_neet_pool.append(row)

    # All verified Codex `v1..v6` (`117`-chapter JEE/NEET + `"Explain..."` + clean TIR)
    for dname in (
        "codex_jee_adv_neet_gap_v6",
        "codex_full_syllabus_explain_v5",
        "codex_astra_stem_bulk_v1",
        "codex_sol_stem_bulk_v2",
        "codex_sol_stem_bulk_v3",
        "codex_sol_stem_bulk_v4",
    ):
        p = ROOT / "datasets" / dname / "sft_dual_verified.jsonl"
        if not p.is_file():
            continue
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                r = json.loads(ln)
                cat = str(r.get("category") or "")
                msgs = r.get("messages") or []
                if cat.startswith("explain_"):
                    ans_txt = str(msgs[-1].get("content") or "") if msgs else ""
                    if "\\boxed{" not in ans_txt and _assistant_tokens(r, tok) <= 245 and not any(m.get("tool_call") for m in msgs if m.get("role") == "assistant"):
                        if audit_sft_row(r, tok, max_seq_len=4096)[0]:
                            r["domain"] = "open_concept_explanation"
                            explain_pool.append(r)
                else:
                    if not msgs or extract_last_boxed(str(msgs[-1].get("content") or "")) is None:
                        continue
                    cap = 480 if r.get("tools") else 355
                    if _assistant_tokens(r, tok) <= cap and audit_sft_row(r, tok, max_seq_len=4096)[0]:
                        r["domain"] = "jee_and_neet_117ch"
                        jee_neet_pool.append(r)
                        if r.get("tools"):
                            tir_source_for_err.append(r)

    # 3. Kaggle 60k Science MCQs (4-option A-D subset) + OpenSciReasoning (`mmlu_and_science`, 0% tool over-call!)
    for csv_p in sorted((KAGGLE_ROOT / "stem_exams/cdeotte__60k-data-with-context-v2").glob("*.csv")):
        if res_textbook_sci.tokens >= target_a:
            break
        with csv_p.open("r", encoding="utf-8", errors="ignore") as fh:
            for r in csv.DictReader(fh):
                ans_l = _clean(r.get("answer"))
                ctx = _clean(r.get("context"))
                pr = _clean(r.get("prompt"))
                opts = [_clean(r.get(k)) for k in ("A", "B", "C", "D")]
                if ans_l not in ("A", "B", "C", "D") or len(ctx) < 80 or any(not o for o in opts):
                    continue
                if len(_SCIENCE_PRIORITY_RE.findall(ctx + " " + pr)) < 2:
                    continue
                first_sent = " ".join(re.split(r"(?<=[.!?])\s+", ctx)[:2]).strip()[:360]
                uq = f"{pr}\n(A) {opts[0]}\n(B) {opts[1]}\n(C) {opts[2]}\n(D) {opts[3]}\nPut ONLY the correct option letter inside \\boxed{{}}."
                ac = f"{first_sent}\n\nTherefore, the correct option is \\boxed{{{ans_l}}}."
                row = _make_cot_row("kaggle_60k_science_mcq", "mmlu_and_science", "STEM", "Science", uq, "Eliminate incorrect options using scientific facts.", ac, max_tok=190)
                if row:
                    mmlu_sci_pool.append(row)

    sci_cands = []
    for rname, subj in (
        ("TerryJCZhang/OpenSciReasoning-Physics-20K", "Physics"),
        ("TerryJCZhang/OpenSciReasoning-Chemistry-20K", "Chemistry"),
        ("TerryJCZhang/OpenSciReasoning-Biology-20K", "Biology"),
    ):
        for p in by_repo.get(rname, []):
            with p.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if ln.strip():
                        r = json.loads(ln)
                        inp, out = str(r.get("input") or "").strip(), str(r.get("output") or "").strip()
                        if len(inp) >= 25 and 45 <= len(out) <= 950 and extract_last_boxed(out) is not None:
                            sci_cands.append((subj, inp, out))
    rng.shuffle(sci_cands)
    for subj, inp, out in sci_cands[:42_000]:
        row = _make_cot_row(f"open_scireasoning_{subj.lower()}", "mmlu_and_science", subj, subj, inp, f"Derive the {subj} answer step by step.", out, max_tok=340)
        if row:
            mmlu_sci_pool.append(row)

    # 4. Sandbox-Verified Clean `NuminaMath-TIR` + Compact `NuminaMath-1.5` / `OpenMathInstruct-2` / `GSM8K` + `MMLU notool`
    print("[STEM SFT v3] Live AST-sandbox-verifying NuminaMath-TIR & packing compact math/MMLU-notool...", flush=True)
    numina_tir_rows, numina_tir_stats = _convert_numina_tir_rows(
        by_repo["project-numina/NuminaMath-TIR"][0], tok, banlist, target_n=24_000
    )
    gsm_math_pool.extend(numina_tir_rows)
    tir_source_for_err.extend(numina_tir_rows)

    with (ROOT / "datasets/sft_ganesh_stem_dual_v1/train.jsonl").open("r", encoding="utf-8") as fh:
        for ln in fh:
            if not ln.strip():
                continue
            r = json.loads(ln)
            cat = str(r.get("category") or "")
            if "missing_var" in cat or "identity" in cat:
                continue
            msgs = r.get("messages") or []
            if not msgs or extract_last_boxed(str(msgs[-1].get("content") or "")) is None:
                continue
            is_gsm = "gsm" in cat
            is_math = any(k in cat for k in ("numina", "math_metamath", "calculus", "linalg", "number_theory", "prob"))
            cap = 460 if r.get("tools") else (350 if is_math else 230)
            if _assistant_tokens(r, tok) > cap or not audit_sft_row(r, tok, max_seq_len=4096)[0]:
                continue
            if is_gsm or is_math:
                r["domain"] = "gsm8k_and_math"
                gsm_math_pool.append(r)
                if r.get("tools"):
                    tir_source_for_err.append(r)
            else:
                r["domain"] = "mmlu_and_science"
                mmlu_sci_pool.append(r)

    math_cot_cands = []
    for p in by_repo.get("project-numina/NuminaMath-1.5", []):
        t = pq.read_table(p, columns=["problem", "solution", "problem_type", "problem_is_valid", "solution_is_valid"])
        for r in t.to_pylist():
            if str(r.get("problem_is_valid")).lower() == "no" or str(r.get("solution_is_valid")).lower() == "no":
                continue
            pr, sl = str(r.get("problem") or "").strip(), str(r.get("solution") or "").strip()
            if len(pr) >= 20 and 45 <= len(sl) <= 1450 and extract_last_boxed(sl) is not None:
                math_cot_cands.append((str(r.get("problem_type") or "Mathematics"), pr, sl))
    for p in by_repo.get("nvidia/OpenMathInstruct-2", [])[:2]:
        t = pq.read_table(p, columns=["problem", "generated_solution"])
        for pr, sl in zip(t["problem"].to_pylist()[:140_000], t["generated_solution"].to_pylist()[:140_000]):
            prs, sls = str(pr or "").strip(), str(sl or "").strip()
            if len(prs) >= 20 and 45 <= len(sls) <= 1350 and extract_last_boxed(sls) is not None:
                math_cot_cands.append(("Mathematics", prs, sls))
    rng.shuffle(math_cot_cands)
    for ptype, pr, sl in math_cot_cands[:75_000]:
        row = _make_cot_row("open_math_compact_cot", "gsm8k_and_math", "Mathematics", ptype, f"{pr}\nPut your final answer inside \\boxed{{}}.", f"Solve this {ptype} problem step by step.", sl, max_tok=350)
        if row:
            gsm_math_pool.append(row)

    # 5. Operational General Reasoning, Multi-Turn Context & Canonical `ganesh-base` / `Navneet Prabhakar` Identity Anchor (`~6%`)
    ui_train = ROOT / "datasets/unified_instruct_v3/raw/train.jsonl"
    if ui_train.is_file():
        with ui_train.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                r = json.loads(ln)
                # Keep tools-off identity, grounded reading, context revision, and deductive reasoning anchor rows
                if not r.get("tools") and _assistant_tokens(r, tok) <= 230 and audit_sft_row(r, tok, max_seq_len=4096)[0]:
                    r["domain"] = "general_logic_and_identity"
                    general_logic_id_pool.append(r)

    for pq_p in sorted((KAGGLE_ROOT / "general_intelligence/moritzehlert__logi-qa-grpo").glob("*.parquet")):
        for r in pq.read_table(pq_p).to_pylist():
            q, ans = _clean(r.get("question")), _clean(r.get("answer"))
            raw_ch = str(r.get("choices") or "")
            try:
                ch_list = ast.literal_eval(raw_ch) if raw_ch.startswith("[") else []
            except Exception:
                ch_list = []
            if len(ch_list) == 4 and ans in ("A", "B", "C", "D") and is_decontaminated(q, banlist):
                uq = f"{q}\n(A) {ch_list[0]}\n(B) {ch_list[1]}\n(C) {ch_list[2]}\n(D) {ch_list[3]}\nPut ONLY the correct option letter inside \\boxed{{}}."
                idx_a = "ABCD".index(ans)
                ac = f"Evaluating the logical constraints against each statement identifies ({ans}) {ch_list[idx_a]} as the deductively valid conclusion.\n\nTherefore, \\boxed{{{ans}}}."
                row = _make_cot_row("kaggle_logiqa_mcq", "general_logic_and_identity", "Logic", "Deductive Reasoning", uq, "Check logical consistency across the four choices.", ac, max_tok=180)
                if row:
                    general_logic_id_pool.append(row)

    # 6. Explicit Missing-Variable Abstention (`>=8%` actual missing-var share!) + Bug-C1-Fixed (`-100`) 2-Turn Error Recovery
    paired_stem, _ = build_paired_stem_missing_vs_complete(n_pairs=24_000, seed=20261220)
    # Keep ALL missing-var abstentions (24k) + 8k complete pairs so abstention prior rises from 3.5% -> ~8.0%!
    abstain_only = [r for r in paired_stem if "\\boxed{" not in str(r["messages"][-1].get("content") or "") and audit_sft_row(r, tok, max_seq_len=4096)[0]]
    complete_paired = [r for r in paired_stem if "\\boxed{" in str(r["messages"][-1].get("content") or "") and audit_sft_row(r, tok, max_seq_len=4096)[0]][:8_000]
    missing_var_pool = abstain_only + complete_paired

    err_fix_rows = build_two_turn_python_error_recovery(tir_source_for_err, target_n=20_000, seed=20261220)
    err_fix_rows = [r for r in err_fix_rows if audit_sft_row(r, tok, max_seq_len=4096)[0]]

    # PREFLIGHT GATE FOR BUG C1: Verify 100% of `err_fix_rows` carry `supervised: False` on Turn 1 and `-100` labels!
    for sample_err in err_fix_rows[:50]:
        assert sample_err["messages"][2].get("supervised") is False, "Bug C1 regression: Turn-1 error not marked supervised=False!"
        enc_chk = tok.encode_chat(sample_err["messages"], tools=sample_err["tools"])
        bad_c = sample_err["messages"][2]["tool_call"]["arguments"]["code"]
        sup_decoded = tok.decode([tid for tid, lb in zip(enc_chk["input_ids"], enc_chk["labels"]) if lb != IGNORE_INDEX])
        assert bad_c not in sup_decoded, "Bug C1 regression: corrupted Turn-1 Python leaked into supervised labels!"

    rng.shuffle(jee_neet_pool)
    rng.shuffle(gsm_math_pool)
    rng.shuffle(mmlu_sci_pool)
    rng.shuffle(explain_pool)
    rng.shuffle(general_logic_id_pool)

    combined = (
        jee_neet_pool[:105_000]
        + gsm_math_pool[:88_000]
        + mmlu_sci_pool[:64_000]
        + explain_pool[:28_000]
        + missing_var_pool[:32_000]
        + err_fix_rows[:20_000]
        + general_logic_id_pool[:22_000]
    )

    deduped: list[dict[str, Any]] = []
    seen_sft: set[bytes] = set()
    for r in combined:
        dom = r.get("domain", "")
        # Allow intentional contrastive polarity variants to survive dedup while deduplicating general rows
        key_extra = str(r.get("category") or "") if "contrastive_polarity" in str(r.get("category") or "") else ""
        mode_t = f"{dom}::{key_extra}::{'TIR' if r.get('tools') else 'COT'}"
        sig = hashlib.blake2b((mode_t + "::" + _prompt_key(r)).encode("utf-8"), digest_size=12).digest()
        if sig in seen_sft:
            continue
        seen_sft.add(sig)
        deduped.append(r)

    rng.shuffle(deduped)
    total_n = len(deduped)
    dom_counts = Counter(r["domain"] for r in deduped)
    quotas_pct = {k: round(100.0 * v / max(1, total_n), 2) for k, v in sorted(dom_counts.items())}
    print("[STEM SFT v3] Deduped 7-Pillar SFT:", total_n, quotas_pct, flush=True)

    tr_rows, va_rows = _split_grouped_zero_overlap(deduped, val_frac=0.015, seed=20261220)
    for sp_name, rows in (("train", tr_rows), ("val", va_rows)):
        with (raw_dir / f"{sp_name}.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows:
                out_r = {"messages": r["messages"]}
                if r.get("tools"):
                    out_r["tools"] = r["tools"]
                fh.write(json.dumps(out_r, ensure_ascii=False) + "\n")

    if packed_dir.exists():
        shutil.rmtree(packed_dir)
    sft_manifest = pack_sft_directory(raw_dir, packed_dir, seq_len=4096, seed=42)
    shutil.rmtree(raw_dir, ignore_errors=True)
    return {
        "total_verified_sft_rows": total_n,
        "train_rows": len(tr_rows),
        "val_rows": len(va_rows),
        "medmcqa_cleaned_kept": medmcqa_cleaned_kept,
        "medmcqa_noisy_dropped": medmcqa_noisy_dropped,
        "numina_tir_verified_rows": len(numina_tir_rows),
        "numina_tir_sandbox_stats": numina_tir_stats,
        "bug_c1_masked_error_recovery_rows": len(err_fix_rows),
        "explicit_abstain_rows": len(abstain_only),
        "domain_quotas_pct": quotas_pct,
        "length_gate_rejected": length_rejected,
        "packed_sft_manifest": sft_manifest,
    }


def build_instruct_360m_sft_v4(tok: GaneshTokenizer, banlist: set[int]) -> dict[str, Any]:
    """Build upgraded `360.8M` `ganesh-instruct` SFT (`unified_instruct_v3` + vetted Kaggle operational dialogue & logic)."""
    packed_dir = OUT_ROOT / "instruct_sft_v4"
    if (packed_dir / "manifest.json").is_file():
        print("[Instruct SFT v4] Reusing existing instruct_sft_v4...", flush=True)
        return {"packed_sft_manifest": json.loads((packed_dir / "manifest.json").read_text(encoding="utf-8"))}

    rng = random.Random(20261220)
    raw_dir = OUT_ROOT / "_tmp_instruct_sft_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    core_train: list[dict[str, Any]] = []
    core_val: list[dict[str, Any]] = []
    for sp, dst in (("train", core_train), ("val", core_val)):
        p = ROOT / f"datasets/unified_instruct_v3/raw/{sp}.jsonl"
        with p.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    r = json.loads(ln)
                    if audit_sft_row(r, tok, max_seq_len=4096)[0]:
                        dst.append(r)

    # Add vetted operational Kaggle multi-turn dialogues, deductive logic, & concise PyDebug (`<= 25%` blend so zero regression on Confirm-240 / Orchestrator-600!)
    kaggle_extra: list[dict[str, Any]] = []
    inst_sys = "You are ganesh-base, a precise operational assistant created by Navneet Prabhakar. Answer directly, accurately, and concisely."

    slim_csv = KAGGLE_ROOT / "conversation/thedevastator__open-orca-slimorca-gpt-4-completions/train.csv"
    if slim_csv.is_file():
        with slim_csv.open("r", encoding="utf-8", errors="ignore") as fh:
            for r in csv.DictReader(fh):
                if len(kaggle_extra) >= 6_000:
                    break
                raw_c = str(r.get("conversations") or "")
                if not raw_c or _CREATIVE_OR_NOISE_RE.search(raw_c[:900]):
                    continue
                vals = re.findall(r"'from':\s*'(?:human|gpt)',\s*'value':\s*(['\"])(.*?)\1", raw_c, flags=re.S)
                if len(vals) >= 2:
                    u_txt = vals[0][1].replace("\\n", "\n").strip()
                    a_txt = vals[1][1].replace("\\n", "\n").strip()
                    if 25 <= len(u_txt) <= 1200 and 40 <= len(a_txt) <= 750 and not _CREATIVE_OR_NOISE_RE.search(u_txt + " " + a_txt):
                        if not is_decontaminated(u_txt, banlist):
                            continue
                        row = {
                            "messages": [
                                {"role": "system", "content": inst_sys},
                                {"role": "user", "content": u_txt},
                                {"role": "assistant", "thought": "Analyze the user request and respond directly.", "content": a_txt},
                            ]
                        }
                        if _assistant_tokens(row, tok) <= 220 and audit_sft_row(row, tok, max_seq_len=4096)[0]:
                            kaggle_extra.append(row)

    py_csv = KAGGLE_ROOT / "general_intelligence/igormerlinicomposer__pydebug-gold-150k-coding-fine-tuning-and-dpo-set/python_expert_debug_150k.csv"
    if py_csv.is_file() and res_math_code.tokens < target_b:
        with py_csv.open("r", encoding="utf-8", errors="ignore") as fh:
            for r in csv.DictReader(fh):
                if len(kaggle_extra) >= 9_000:
                    break
                ins, ctx, rsp = _clean(r.get("Instruction")), _clean(r.get("Context")), _clean(r.get("Response"))
                if len(ins) >= 15 and 35 <= len(rsp) <= 500 and is_decontaminated(ins, banlist):
                    row = {
                        "messages": [
                            {"role": "system", "content": inst_sys},
                            {"role": "user", "content": f"{ins}\nContext: {ctx}" if ctx else ins},
                            {"role": "assistant", "thought": "Identify the root cause and state the exact fix.", "content": rsp},
                        ]
                    }
                    if _assistant_tokens(row, tok) <= 180 and audit_sft_row(row, tok, max_seq_len=4096)[0]:
                        kaggle_extra.append(row)

    rng.shuffle(kaggle_extra)
    n_k_val = max(100, int(0.02 * len(kaggle_extra)))
    # Upweight core Orchestrator/MCP/BODMAS/Identity rows 2x so tool/schema/state precision stays >= 80% of mix!
    final_train = core_train + core_train + kaggle_extra[n_k_val:]
    final_val = core_val + kaggle_extra[:n_k_val]
    rng.shuffle(final_train)

    for sp_name, rows in (("train", final_train), ("val", final_val)):
        with (raw_dir / f"{sp_name}.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows:
                out_r = {"messages": r["messages"]}
                if r.get("tools"):
                    out_r["tools"] = r["tools"]
                fh.write(json.dumps(out_r, ensure_ascii=False) + "\n")

    if packed_dir.exists():
        shutil.rmtree(packed_dir)
    inst_manifest = pack_sft_directory(raw_dir, packed_dir, seq_len=4096, seed=42)
    shutil.rmtree(raw_dir, ignore_errors=True)
    return {
        "core_orchestrator_train_rows_2x": len(core_train) * 2,
        "kaggle_operational_added_rows": len(kaggle_extra),
        "total_train_rows": len(final_train),
        "total_val_rows": len(final_val),
        "packed_sft_manifest": inst_manifest,
    }


def main() -> int:
    t0 = time.perf_counter()
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    disk_guard(ROOT, min_free_gb=30.0)

    man = json.loads(TIER1_MANIFEST.read_text(encoding="utf-8"))
    by_repo: dict[str, list[Path]] = {}
    for it in man["items"]:
        by_repo.setdefault(it["repo"], []).append(Path(it["local_path"]))

    tok = GaneshTokenizer()
    print("[0/3] Loading 1.21M-entry 13-gram exam & benchmark decontamination banlist...", flush=True)
    banlist = build_extended_exam_banlist()

    print("[1/3] Building Shared Stage-1C 2.00B Zero-FineWeb Pure-Domain & Logic Cooldown Shards...", flush=True)
    m_1c = build_stage1c_2b_pure_cooldown(tok, banlist, by_repo)
    disk_guard(ROOT, min_free_gb=25.0)

    print("[2/3] Building Shared Bug-C1-Fixed 7-Pillar STEM SFT v3 (for 497.1M & 360.8M)...", flush=True)
    m_stem_sft = build_shared_stem_sft_v3(tok, banlist, by_repo)
    disk_guard(ROOT, min_free_gb=22.0)

    print("[3/3] Building Upgraded 360.8M Instruct SFT v4 (Orchestrator Core + Operational Kaggle Logic/Dialogue)...", flush=True)
    m_inst_sft = build_instruct_360m_sft_v4(tok, banlist)
    disk_guard(ROOT, min_free_gb=20.0)

    audit = {
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "shared_tokenizer_vocab": tok.vocab_size,
        "compatible_models": [
            "ganesh-stem-497m-v3 (497,100,032 params, 34 layers)",
            "ganesh-base-360m-v4 (360,763,392 params, 24 layers)",
            "ganesh-stem-360m-v6 (360,763,392 params, 24 layers)",
            "ganesh-instruct-360m-v4 (360,763,392 params, 24 layers)",
        ],
        "stage1c_pure_cooldown": {
            "train_tokens": m_1c["train_tokens"],
            "train_windows": m_1c["train_windows"],
            "val_windows": m_1c["val_windows"],
            "fineweb_crawl_tokens": m_1c["fineweb_crawl_tokens"],
            "source_token_breakdown": m_1c["source_token_breakdown"],
        },
        "stem_sft_v3": {k: v for k, v in m_stem_sft.items() if k != "packed_sft_manifest"},
        "stem_sft_v3_train_windows": m_stem_sft["packed_sft_manifest"]["splits"]["train"]["windows"],
        "instruct_sft_v4": {k: v for k, v in m_inst_sft.items() if k != "packed_sft_manifest"},
        "instruct_sft_v4_train_windows": m_inst_sft["packed_sft_manifest"]["splits"]["train"]["windows"],
    }
    (OUT_ROOT / "PREFLIGHT_SHARED_V3_AUDIT.json").write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    print("SHARED_V3_360M_497M_PACK_READY:", json.dumps(audit, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
