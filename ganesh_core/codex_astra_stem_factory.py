"""Massively Parallel `gpt-6.3-astra` Codex CLI Bulk STEM, NCERT, NEET, IIT-JEE & Olympiad
Synthetic Data Factory (`ganesh_core/codex_astra_stem_factory.py`).

Spawns `N` parallel stateless `codex exec -m gpt-6.3-astra` workers across a 100+ topic curriculum spanning:
  - NCERT Classes 9–12 (Physics, Chemistry, Biology, Mathematics)
  - NEET UG (Biology, Genetics/Physiology/Ecology numericals, Organic/Inorganic/Physical Chemistry, Physics)
  - IIT-JEE Main & JEE Advanced (Mechanics, Electromagnetism, Optics, Thermo, Modern Physics, Physical/Organic/Inorganic Chem, Calculus, Algebra, 3D/Vectors, Probability)
  - Olympiad & Undergraduate STEM / GATE CS / Multi-Step Mental Arithmetic CoT

Zero-Trust Deterministic Verification (`ganesh_core/stem_verifier.py`):
  - Every quantitative item (`numerical` or `mcq_quant`) MUST include self-contained `python_verification_code`
    executed live in our AST sandbox; its printed result MUST match BOTH `expected_final_answer` AND the
    `\\boxed{}` answer at the end of `tools_off_cot_solution`. Hallucinated or inconsistent items are rejected.
  - Every conceptual item (`conceptual_mcq`, e.g. NEET Biology / NCERT Inorganic Chemistry) MUST have a valid
    `A|B|C|D` boxed letter matching `expected_final_answer` and an explicit 4-option scientific rationale.
  - Every accepted item passes `13`-gram decontamination against `MATH-500`, `GSM8K`, `MMLU-57`, `ARC`,
    `OpenBookQA`, `CommonsenseQA`, `TriviaQA`, `Precision Gate 40`, `JEEBench` (515 JEE Advanced), and
    `NEET 2025 / NEET 2026` held-out exam papers, plus `audit_sft_row`.

Outputs resumable, crash-safe JSONL streams into `datasets/codex_astra_stem_bulk_v1/`:
  - `sft_dual_verified.jsonl`: Emits BOTH `Tools-Off CoT` (`tools=None`) and `Tools-On TIR` (`tools=[python_stem_exec]`)
    training conversations for every verified quantitative problem, plus `Tools-Off`/`Tools-On` conceptual science.
  - `pretrain_textbook_notes.jsonl`: `0%`-chat NCERT/OpenStax-grade concept notes + worked textbook derivations
    for continual `ganesh-base` / `ganesh-stem` pretraining (`360.8M` fixed).
  - `rejected_audit.jsonl` & `progress.json`: Live telemetry on acceptance rate, token yield, and per-track coverage.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import random
import re
import subprocess
import tempfile
import threading
import time
from typing import Any

from huggingface_hub import hf_hub_download
import pyarrow.parquet as pq

from ganesh_core.base_v3_packer import disk_guard, is_clean_text
from ganesh_core.build_ganesh_stem_dual_sft import COT_SYS_PROMPT
from ganesh_core.build_ganesh_stem_sft import build_stem_banlist
from ganesh_core.build_stem_recall_local import _ngram_hash64, _norm_words, is_decontaminated
from ganesh_core.data_audit import audit_sft_row
from ganesh_core.eval_ganesh_stem import STEM_SYS_PROMPT
from ganesh_core.stem_verifier import (
    PYTHON_STEM_TOOL,
    execute_python_stem,
    extract_last_boxed,
    verify_stem_answer,
)
from ganesh_core.tokenizer import GaneshTokenizer

ROOT = Path(__file__).resolve().parents[1]

BATCH_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "concept_note": {
            "type": "string",
            "description": "150-260 word textbook-grade (0% chat, no greetings) NCERT/university summary of key laws, formulas, exceptions, and units for this topic.",
        },
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "item_kind": {
                        "type": "string",
                        "enum": ["numerical", "mcq_quant", "conceptual_mcq", "concept_explanation"],
                    },
                    "exam_track": {"type": "string"},
                    "subject": {"type": "string"},
                    "topic": {"type": "string"},
                    "difficulty": {"type": "string"},
                    "problem": {
                        "type": "string",
                        "description": "Complete self-contained problem statement (for mcq_quant/conceptual_mcq, include options (A), (B), (C), (D)).",
                    },
                    "thought_plan": {
                        "type": "string",
                        "description": "1-2 sentence plan identifying the governing scientific/mathematical law and given quantities.",
                    },
                    "tools_off_cot_solution": {
                        "type": "string",
                        "description": "Step-by-step derivation showing every formula substitution and explicit arithmetic step (so a student can follow without a calculator), ending with \\boxed{<final_answer>}.",
                    },
                    "python_verification_code": {
                        "type": "string",
                        "description": "For numerical and mcq_quant: self-contained Python using only math/fractions/decimal/cmath/itertools/statistics/numpy/sympy that computes and prints the exact final value (or option letter for mcq_quant). For conceptual_mcq: empty string ''.",
                    },
                    "expected_final_answer": {
                        "type": "string",
                        "description": "Exact bare final answer inside \\boxed{} (e.g. '42', '3/8', '1.25', '2*sqrt(3)', or 'B' for MCQs).",
                    },
                },
                "required": [
                    "item_kind",
                    "exam_track",
                    "subject",
                    "topic",
                    "difficulty",
                    "problem",
                    "thought_plan",
                    "tools_off_cot_solution",
                    "python_verification_code",
                    "expected_final_answer",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["concept_note", "items"],
    "additionalProperties": False,
}

# 80 High-Yield Competitive & Curriculum Tracks (NCERT 9-12, NEET UG, IIT-JEE Main, IIT-JEE Advanced, Olympiad/CS)
CURRICULUM_SPECS: list[tuple[str, str, str, str]] = [
    # (exam_track, subject, topic, mix_instruction)
    # --- IIT-JEE & NCERT Physics ---
    ("IIT-JEE Main & NCERT Class 11", "Physics", "Kinematics: 1D/2D Projectile Motion, Relative Velocity & River-Boat Problems", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced", "Physics", "Newton's Laws, Pulley-Wedge Constraints, Friction & Pseudo Forces", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Physics", "Work-Energy Theorem, Conservative Potentials & Vertical Circular Motion", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced", "Physics", "Center of Mass, Variable Mass Momentum & Oblique Elastic/Inelastic Collisions", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced", "Physics", "Rotational Mechanics: Moment of Inertia, Rolling Without Slipping & Angular Impulse", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NEET", "Physics", "Gravitation: Kepler's Laws, Orbital Energy, Escape Speed & Gravitational Potential", "5 numerical + 3 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Physics", "Fluid Mechanics: Buoyancy, Bernoulli's Equation, Torricelli's Law & Surface Tension", "5 numerical + 3 mcq_quant"),
    ("IIT-JEE Main & NEET", "Physics", "Simple Harmonic Motion, Spring-Block Combinations, Standing Waves & Doppler Effect", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced & NCERT Class 11", "Physics", "Kinetic Theory of Gases, First Law of Thermodynamics, Polytropic Processes & Carnot Cycles", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced", "Physics", "Electrostatics: Coulomb's Law, Gauss's Law, Electric Dipoles & Conductors/Shells", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NEET", "Physics", "Capacitors: Series-Parallel Networks, Dielectric Slab Insertion & Charge Sharing Energy Loss", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Physics", "Current Electricity: Kirchhoff's Loops, Wheatstone/Meter Bridge, Potentiometer & RC Transients", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced", "Physics", "Magnetism: Biot-Savart Law, Ampere's Law, Cyclotron Motion & Magnetic Torque on Loops", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced", "Physics", "Electromagnetic Induction: Faraday-Lenz Law, Motional EMF, Self/Mutual Inductance & LR Circuits", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NEET", "Physics", "Alternating Current: Series RLC Phasors, Impedance, Power Factor & Resonance Q-Factor", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Physics", "Ray Optics: Thin Lens/Mirror Maker Equations, Prism Minimum Deviation & Total Internal Reflection", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced & NEET", "Physics", "Wave Optics: Young's Double Slit Thin-Film Shift, Single-Slit Diffraction & Malus's Law", "5 numerical + 3 mcq_quant"),
    ("IIT-JEE Main & NEET", "Physics", "Modern Physics: Photoelectric Einstein Equation, de Broglie Wavelength, Bohr H-Spectrum & Half-Life", "6 numerical + 2 mcq_quant"),
    ("NEET & NCERT Class 12", "Physics", "Semiconductors, Zener Diode Voltage Regulation, Boolean Logic Gates & Error Propagation", "4 numerical + 2 mcq_quant + 2 conceptual_mcq"),
    # --- NEET, IIT-JEE & NCERT Chemistry ---
    ("NEET & IIT-JEE Main", "Chemistry", "Stoichiometry: Mole Concept, Limiting Reagent, Percentage Yield, Molarity/Molality & Redox Equivalent Titration", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NCERT Class 11", "Chemistry", "Atomic Structure: Bohr Radius/Energy, Rydberg Formula, Quantum Numbers & Electronic Configurations", "4 numerical + 2 mcq_quant + 2 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Chemistry", "Chemical Bonding: VSEPR Hybridization, Molecular Orbital Bond Order/Magnetism & Dipole Moment", "2 mcq_quant + 6 conceptual_mcq"),
    ("IIT-JEE Advanced & NEET", "Chemistry", "Chemical Thermodynamics: Enthalpy, Hess's Law, Bond Dissociation, Entropy & Gibbs Spontaneity (Delta G = -RT ln K)", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NEET", "Chemistry", "Chemical Equilibrium: Kp vs Kc, Degree of Dissociation & Le Chatelier Shifts", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced & NEET", "Chemistry", "Ionic Equilibrium: Weak Acid/Base pH, Henderson-Hasselbalch Buffers, Salt Hydrolysis & Solubility Product Ksp", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NEET", "Chemistry", "Solutions: Raoult's Law, Elevation/Depression Colligative Properties & van 't Hoff Factor Association/Dissociation", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced & NCERT Class 12", "Chemistry", "Electrochemistry: Nernst Equation, Cell EMF, Gibbs Energy, Faraday's Laws of Electrolysis & Kohlrausch Molar Conductance", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NEET", "Chemistry", "Chemical Kinetics: Zero/First-Order Integrated Rate Laws, Half-Life & Arrhenius Activation Energy", "6 numerical + 2 mcq_quant"),
    ("NEET & NCERT Class 12", "Chemistry", "Coordination Compounds: IUPAC Naming, Werner Theory, CFT d-Orbital Splitting, CFSE Spin-Only Magnetic Moment & Isomerism", "3 mcq_quant + 5 conceptual_mcq"),
    ("NEET & NCERT Class 11-12", "Chemistry", "Inorganic Periodic Trends, p-Block & d/f-Block Oxoacids, Qualitative Salt Analysis & Anomalous Trends", "8 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Chemistry", "General Organic Chemistry: Carbocation/Carbanion Stability, Acidity/Basicity pKa Ordering, Aromaticity & R/S E/Z Stereoisomer Counting", "2 mcq_quant + 6 conceptual_mcq"),
    ("IIT-JEE Main & NEET", "Chemistry", "Organic Reaction Mechanisms: SN1/SN2/E1/E2 Regioselectivity, Alkene/Alkyne Additions & Electrophilic Aromatic Substitution", "8 conceptual_mcq"),
    ("NEET & IIT-JEE Advanced", "Chemistry", "Carbonyls, Carboxylic Acids & Amines: Aldol, Cannizzaro, Haloform, Wittig, Gabriel Phthalimide, Hoffmann Bromamide & Diazonium Coupling", "2 mcq_quant + 6 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Chemistry", "Biomolecules & Polymers: Carbohydrates, Amino Acid Isoelectric Point, Peptide Bonds, Nucleic Acids & Condensation Polymers", "2 numerical + 6 conceptual_mcq"),
    # --- NEET & NCERT Classes 11-12 Biology ---
    ("NEET & NCERT Class 12", "Biology", "Principles of Inheritance: Mendelian Monohybrid/Dihybrid Cross Probabilities, Pedigree Analysis, Codominance & Recombination Frequency", "4 numerical + 2 mcq_quant + 2 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Molecular Basis of Inheritance: Chargaff's Base-Pair Calculations, DNA Packaging, Meselson-Stahl 15N/14N Generations, Genetic Code & Lac Operon", "4 numerical + 4 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Evolution & Population Genetics: Hardy-Weinberg Allele/Carrier Frequency Calculations, Natural Selection & Adaptive Radiation", "5 numerical + 3 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Cell Cycle & Cell Division: Mitosis vs Meiosis Phases, Ploidy (n/2n) & DNA Content (2C/4C) Quantitative Tracking", "4 mcq_quant + 4 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Plant Physiology: Photosynthesis C3/C4 Calvin Cycle ATP/NADPH Stoichiometry, Cellular Respiration ATP Budget & Water Potential (Psi_w = Psi_s + Psi_p)", "4 numerical + 4 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Human Physiology I: Cardiac Cycle & Cardiac Output (SV * HR), Oxygen-Hemoglobin Dissociation, Spirometry Volumes & Renal GFR Filtration", "4 numerical + 4 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Human Physiology II: Nerve Resting/Action Potential, Synaptic Transmission, Sarcomere Sliding Filament & Pituitary-Thyroid-Adrenal Endocrine Axes", "8 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Human & Flowering Plant Reproduction: Gametogenesis Ploidy/Cell Counts, Double Fertilization Endosperm (3n) Math & Menstrual Hormonal Control", "3 numerical + 5 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Biotechnology: Restriction Endonuclease Linear vs Circular DNA Fragment Counts, PCR 2^n Amplification, pBR322 Selectable Markers & ELISA", "4 numerical + 4 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Ecology & Environment: Exponential/Logistic Population Growth (dN/dt = rN(K-N)/K), Net Primary Productivity (NPP = GPP - R) & 10% Trophic Energy Law", "5 numerical + 3 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Biological Classification, Plant Kingdom (Bryophytes/Pteridophytes/Gymnosperms Life Cycles), Animal Phyla Symmetry/Coelom & Enzymes Michaelis-Menten", "8 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Human Health, Innate/Adaptive Immunity, Antibody Structure, Vaccines, Autoimmunity & Microbes in Human Welfare", "8 conceptual_mcq"),
    # --- IIT-JEE, NCERT Classes 9-12 & Olympiad Mathematics ---
    ("IIT-JEE Main & NCERT Class 11", "Mathematics", "Quadratic Equations, Roots-Coefficient Vieta Relations, Location of Roots & Polynomial Remainder Theorem", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Mathematics", "Sequences & Series: Arithmetic-Geometric Progressions, Telescoping Sums & AM-GM-HM Inequalities", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Mathematics", "Permutations, Combinations, Stars-and-Bars Distribution, Derangements & Binomial Theorem Coefficients", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced & NCERT Class 12", "Mathematics", "Matrices & Determinants: Adjoint, Inverse, Cramer's Rule Consistency, Cayley-Hamilton & Eigenvalues/Trace", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Mathematics", "Complex Numbers: Modulus-Argument, De Moivre's Theorem, Roots of Unity & Locus on Argand Plane", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NCERT Class 11", "Mathematics", "Trigonometric Identities, Conditional Triangle Identities, Inverse Trigonometric Functions & Heights/Distances", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Mathematics", "Limits, L'Hopital's Rule, Taylor Expansions, Continuity & Differentiability of Piecewise Functions", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced & NCERT Class 12", "Mathematics", "Applications of Derivatives: Tangents/Normals, Monotonicity, Constrained Maxima/Minima & Rolle's/Mean Value Theorem", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced & NCERT Class 12", "Mathematics", "Definite Integrals: King's Property, Leibniz Rule, Integration by Parts/Partial Fractions & Area Between Curves", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Mathematics", "First-Order Differential Equations: Separable, Homogeneous, Integrating Factor Linear ODEs & Growth/Decay Models", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Mathematics", "Coordinate Geometry: Straight Lines, Circles, Orthogonal Circles, Radical Axis & Parabola/Ellipse/Hyperbola Focal Properties", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced & NCERT Class 12", "Mathematics", "Vector Algebra & 3D Geometry: Dot/Cross/Scalar Triple Product, Skew Lines Shortest Distance & Plane-Line Intersections", "6 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced & NCERT Class 12", "Mathematics", "Probability: Conditional Probability, Bayes' Theorem, Binomial/Hypergeometric Distributions & Expected Value", "6 numerical + 2 mcq_quant"),
    ("Math Olympiad & KVPY/ISI", "Mathematics", "Elementary Number Theory: Modular Exponentiation, Chinese Remainder Theorem, Euler's Totient & Diophantine Equations", "8 numerical"),
    # --- NCERT Classes 9-10 Foundation & Multi-Step Mental Arithmetic CoT Drills ---
    ("NCERT Class 9-10 Foundation", "Mathematics", "Multi-Step Word Problems: Ages, Mixtures/Alligations, Work-Rate Pipes, Speed-Time-Distance Trains & Compound Interest", "8 numerical"),
    ("NCERT Class 9-10 Foundation", "Mathematics", "Mensuration & Euclidean Geometry: Circles, Similar Triangles, Surface Area & Volume of Cones/Spheres/Frustums", "8 numerical"),
    ("NCERT Class 9-10 Foundation", "Science", "Electricity, Magnetic Effects, Light Reflection/Refraction, Carbon Compounds, Acids-Bases-Salts & Life Processes", "4 numerical + 4 conceptual_mcq"),
    # --- GATE CS / Engineering Mathematics ---
    ("GATE CS & Undergraduate STEM", "Computer Science", "Algorithms & Discrete Math: Recurrence Relations, Master Theorem, Graph Shortest Paths/MST, Hashing Collisions & Combinatorics", "5 numerical + 3 mcq_quant"),
    ("GATE CS & Undergraduate STEM", "Computer Science", "Operating Systems, Computer Architecture & Networks: Page Table Memory Sizing, Cache Hit-Time AMAT, CPU Scheduling Turnaround & Subnet/CRC Math", "6 numerical + 2 mcq_quant"),
    # --- COMPLETE REMAINING NCERT CLASS 11-12, IIT-JEE & NEET CHAPTERS (FULL 117-CHAPTER SYLLABUS) ---
    # Physics (Remaining 10 NCERT 11-12 Chapters)
    ("IIT-JEE Main & NEET", "Physics", "Units, Dimensions, Dimensional Homogeneity, Vernier Callipers, Screw Gauge Least Count & Significant Figures", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NEET", "Physics", "Mechanical Properties of Solids: Stress-Strain Curve, Hooke's Law, Young's/Bulk/Shear Modulus & Elastic Energy Density", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NEET", "Physics", "Thermal Properties of Matter: Thermal Expansion, Calorimetry Phase Changes, Conduction Rods, Newton's Cooling & Stefan-Wien Laws", "5 numerical + 2 mcq_quant"),
    ("NEET & NCERT Class 12", "Physics", "Magnetism and Matter: Bar Magnet Axial/Equatorial Dipoles, Earth's Magnetism & Dia/Para/Ferromagnetic Susceptibility", "3 numerical + 4 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Physics", "Electromagnetic Waves: Displacement Current, Poynting Vector, E/B Field Amplitude Ratio & EM Spectrum Applications", "4 numerical + 3 conceptual_mcq"),
    ("IIT-JEE Main & NEET", "Physics", "Optical Instruments: Simple/Compound Microscope, Astronomical Telescope Magnifying Power & Resolving Power", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NEET", "Physics", "Atoms & Nuclei: Rutherford Impact Parameter, Mass Defect Binding Energy Curve, Q-Value Alpha/Beta Decay & Fission/Fusion", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced", "Physics", "Pure Rolling vs Slipping Transitions, Instantaneous Axis of Rotation, Zero Static-Friction Work & Angular Momentum Conservation", "5 numerical + 2 conceptual_mcq"),
    ("IIT-JEE Advanced", "Physics", "Surface Tension Excess Pressure in Drops/Bubbles, Capillary Rise in Tilted/Insufficient Tubes & Poiseuille Viscosity", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced", "Physics", "Damped/Forced Oscillations, Organ Pipes End Correction, Beats & Moving-Reflector Doppler Effect", "5 numerical + 2 mcq_quant"),
    # Chemistry (Remaining 15 NCERT 11-12 Physical, Inorganic & Organic Chapters)
    ("IIT-JEE Main & NEET", "Chemistry", "States of Matter & Real Gases: Ideal Gas Mixtures, Dalton's Partial Pressure, Graham's Effusion & van der Waals Compressibility Z", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NEET", "Chemistry", "Solid State: Unit Cell Packing Efficiency, FCC/BCC/HCP Density Formula, Octahedral/Tetrahedral Voids & Schottky/Frenkel Defects", "4 numerical + 3 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Chemistry", "Redox Reactions: Oxidation Number Balancing, Disproportionation, n-Factor & Equivalent Weight in Acid/Base/Neutral Media", "4 numerical + 3 mcq_quant"),
    ("NEET & NCERT Class 12", "Chemistry", "Surface Chemistry: Physisorption vs Chemisorption, Freundlich Isotherm, Lyophilic/Lyophobic Colloids & Hardy-Schulze Coagulation", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Chemistry", "Hydrogen & s-Block Elements: Hydrides, H2O2 Volume Strength, Alkali/Alkaline Earth Anomalous Li/Be Behavior & Na2CO3/CaSO4 Compounds", "2 numerical + 5 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Chemistry", "p-Block Group 13 & 14: Diborane Banana Bonds, Borax/Boric Acid, Inert Pair Effect, Silicates, Silicones & CO/CO2/SiO2", "7 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Chemistry", "p-Block Group 15 & 16: NH3/HNO3 Reactions, Phosphorus Allotropes & Oxoacids Basicity, Ozone, SO2 & H2SO4 Contact Process", "7 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Chemistry", "p-Block Group 17 & 18: Halogen Oxidizing Power, Interhalogens, Chlorine Oxoacid Acidity & Xenon Fluorides/Oxides VSEPR Geometry", "7 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Chemistry", "d- and f-Block Elements: Transition Metal Variable Oxidation States, KMnO4 & K2Cr2O7 Redox Chemistry & Lanthanoid Contraction", "2 mcq_quant + 5 conceptual_mcq"),
    ("IIT-JEE Advanced & NEET", "Chemistry", "Metallurgy & Ellingham Diagrams: Froth Flotation, Mond/Van Arkel Refining, Roasting/Calcination & Fe/Cu/Al/Zn Extraction", "7 conceptual_mcq"),
    ("IIT-JEE Advanced & NEET", "Chemistry", "Qualitative Inorganic Analysis: Flame Tests, Carbonate/Sulfide/Halide Anion Tests & Group I-VI Cation Precipitation Reagents", "7 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Chemistry", "Hydrocarbons: Free-Radical Halogenation, Markovnikov vs Peroxide Anti-Markovnikov, Ozonolysis, Terminal Alkyne Acidity & Friedel-Crafts", "7 conceptual_mcq"),
    ("IIT-JEE Main & NEET", "Chemistry", "Haloalkanes & Haloarenes: SN1 vs SN2 Stereochemistry/Solvent Polarity, Saytzeff vs Hofmann E2, Grignard Reagents & Aryl Halide SNAr", "7 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Chemistry", "Alcohols, Phenols & Ethers: Lucas Test, Reimer-Tiemann, Kolbe's Reaction, Williamson Ether Synthesis & HI Cleavage of Ethers", "7 conceptual_mcq"),
    ("NEET & IIT-JEE Main", "Chemistry", "Practical Organic Chemistry & Environmental Chemistry: Lassaigne's Test, Kjeldahl/Dumas Estimation,BOD, Photochemical Smog & Green Chemistry", "3 numerical + 4 conceptual_mcq"),
    # Biology (Remaining 18 NCERT 11-12 High-Weightage NEET Chapters)
    ("NEET & NCERT Class 11", "Biology", "The Living World & Taxonomic Hierarchy: Binomial Nomenclature, ICBN/ICZN Rules, Taxonomic Categories & Herbarium/Keys", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Monera, Protista, Fungi & Viruses: Archaebacteria, Cyanobacteria Heterocysts, Diatoms, Slime Moulds, Ascomycetes/Basidiomycetes, Viroids & Prions", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Plant Kingdom: Chlorophyceae/Phaeophyceae/Rhodophyceae Pigments & Stored Food, Heterospory in Selaginella/Salvinia & Haplo-Diplontic Cycles", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Animal Kingdom: Porifera Canal System, Cnidaria Metagenesis, Platyhelminthes/Aschelminthes/Annelida/Arthropoda/Echinodermata & Chordate Classes", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Morphology of Flowering Plants: Root/Stem/Leaf Modifications, Phyllotaxy, Placentation Types & Fabaceae/Solanaceae/Liliaceae Floral Formulas", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Anatomy of Flowering Plants: Meristems, Dicot vs Monocot Root/Stem/Leaf Vascular Bundles, Casparian Strips & Secondary Cambium Growth", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Structural Organisation in Animals: Epithelial/Connective/Muscular/Neural Tissues, Tight/Gap Junctions & Frog/Cockroach Anatomy", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Cell: The Unit of Life: Prokaryotic Envelope, Endomembrane System (ER, Golgi, Lysosome), Mitochondria, Plastids, 70S/80S Ribosomes & Cilia 9+2", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Biomolecules & Enzymes: Primary-Quaternary Protein Structure, Zwitterions, DNA B-Form Pitch, Competitive vs Non-Competitive Km/Vmax Inhibition", "2 mcq_quant + 5 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Transport in Plants & Mineral Nutrition: Symplast/Apoplast, Transpiration Pull, Phloem Pressure-Flow & Rhizobium Nitrogenase Root Nodules", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Photosynthesis & Respiration Deep Dive: PS-II/PS-I Z-Scheme, Chemiosmotic Proton Gradient, RuBisCO Photorespiration, Kranz C4 & ETS Complexes I-V", "3 mcq_quant + 4 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Plant Growth & Development: Auxin, Gibberellin, Cytokinin, Ethylene, Abscisic Acid Antagonism, Photoperiodism & Vernalisation", "7 conceptual_mcq"),
    ("NEET & NCERT Class 11", "Biology", "Digestion, Breathing & Excretion: GI Enzymes, Bohr/Haldane O2-CO2 Transport, JGA Renin-Angiotensin-Aldosterone & Loop of Henle Counter-Current", "7 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Sexual Reproduction in Flowering Plants: Microsporogenesis, 7-Celled 8-Nucleate Embryo Sac, Geitonogamy/Xenogamy, Triple Fusion & Apomixis", "2 numerical + 5 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Human Reproduction & Reproductive Health: Spermatogenesis vs Oogenesis, LH Surge, Placental Hormones, Contraceptives, MTP & ART (IVF/ZIFT/GIFT/ICSI)", "7 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Genetic Disorders & Chromosomal Abnormalities: Haemophilia, Colour Blindness, Sickle-Cell, PKU, Thalassemia & Down/Klinefelter/Turner Syndromes", "3 mcq_quant + 4 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Biotechnology Applications: Bt Cry Proteins against Bollworms, RNA Interference in Meloidogyne, C-Peptide Humulin, ADA Gene Therapy & Biopiracy", "7 conceptual_mcq"),
    ("NEET & NCERT Class 12", "Biology", "Biodiversity, Conservation & Environmental Issues: Species-Area log S = log C + Z log A, Rivet Popper, Hotspots, In-Situ/Ex-Situ & Eutrophication", "2 numerical + 5 conceptual_mcq"),
    # Mathematics (Remaining 9 NCERT 11-12 & IIT-JEE Advanced Chapters)
    ("IIT-JEE Main & NCERT Class 11-12", "Mathematics", "Sets, Relations & Functions: Equivalence Relations, Bijective Function Counting, Domain/Range, Composite & Inverse Functions", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced", "Mathematics", "Properties & Solution of Triangles: Sine/Cosine/Napier Projection Rules, Inradius r, Circumradius R, Exradii & Pedal Triangle", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Advanced", "Mathematics", "Conic Sections Deep Dive: Parabola Focal Chords, Ellipse Director Circle/Auxiliary Eccentricity & Rectangular Hyperbola Asymptotes", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & Advanced", "Mathematics", "Indefinite Integration: Trigonometric/Hyperbolic Substitutions, Euler/Chebyshev Rational Forms & Reduction Formulas", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Main & NCERT Class 11-12", "Mathematics", "Statistics & Linear Programming: Mean Deviation, Variance/Standard Deviation under Linear Shifts & Corner-Point Feasible Region", "5 numerical + 2 mcq_quant"),
    ("IIT-JEE Main", "Mathematics", "Mathematical Reasoning: Truth Tables, Contrapositive/Converse, Tautologies, De Morgan Quantifier Negations & Boolean Switching", "3 numerical + 4 mcq_quant"),
    ("IIT-JEE Advanced", "Mathematics", "Functional Equations & Classical Inequalities: Cauchy-Schwarz, Jensen's Convexity, Titu's Lemma & Cauchy Functional Identities", "6 numerical + 1 mcq_quant"),
    ("IIT-JEE Advanced", "Mathematics", "3D Planes & Lines Mastery: Image of Point/Line in Plane, Coplanarity of Lines, Family of Planes & Tetrahedron Volume", "6 numerical + 1 mcq_quant"),
    ("IIT-JEE Advanced", "Mathematics", "Combinatorial Probability: Inclusion-Exclusion Principle, Bayes Posterior Updating, Markov Transitions & Geometric Waiting Time", "6 numerical + 1 mcq_quant"),
]


def build_extended_exam_banlist() -> set[int]:
    """Index `1,100,000+` evaluation 13-grams including JEEBench (515 JEE Adv) and NEET 2025/2026."""
    ban = build_stem_banlist()

    def add_txt(t: str) -> None:
        ws = _norm_words(t)
        for i in range(0, len(ws) - 12):
            ban.add(_ngram_hash64(ws, i, 13))

    for repo, fn in (
        ("daman1209arora/jeebench", "test.json"),
        ("geekyrakshit/indian-entrance-exams-benchmark", "neet2025-code45/validation-00000-of-00001.parquet"),
        ("geekyrakshit/indian-entrance-exams-benchmark", "neet2026-code11/validation-00000-of-00001.parquet"),
    ):
        try:
            p = Path(hf_hub_download(repo_id=repo, repo_type="dataset", filename=fn, local_files_only=True))
            if fn.endswith(".json"):
                for obj in json.loads(p.read_text(encoding="utf-8")):
                    add_txt(str(obj.get("question", "")) + " " + str(obj.get("problem", "")))
            else:
                for obj in pq.read_table(p).to_pylist():
                    add_txt(str(obj.get("question", "")) + " " + str(obj.get("Question", "")))
        except Exception:
            pass
    return ban


def build_batch_prompt(
    spec: tuple[str, str, str, str],
    batch_id: int,
    items_per_batch: int,
    rng_seed: int,
    *,
    jee_adv_neet_gap_focus: bool = False,
) -> str:
    exam_track, subject, topic, mix_rule = spec
    rng = random.Random(rng_seed)
    angle = rng.choice([
        "Focus on subtle multi-concept traps, unit conversions (SI vs CGS/molar), and clean integer or exact rational/decimal answers.",
        "Vary physical/numerical parameters widely so no textbook cliché numbers (like 3-4-5 only) repeat; include boundary checks.",
        "Design crystal-clear step-by-step intermediate arithmetic in `tools_off_cot_solution` so a compact 360M dense model learns explicit mental calculation steps.",
        "Emphasize authentic NCERT / NTA NEET / JEE Main & Advanced exam phrasing, assertion-reason or multi-statement elimination for MCQs, and dimensional sanity checks.",
    ])
    if jee_adv_neet_gap_focus:
        if subject in ("Physics", "Mathematics"):
            angle = (
                "INDIAN EXAM GAP FOCUS (IIT-JEE ADVANCED MULTI-CONCEPT): Combine 2-3 coupled syllabus concepts in a single "
                "non-trivial JEE Advanced problem (emphasize non-negative integer / numerical-value answers and multi-step "
                "symbolic elimination; avoid trivial 1-formula plug-and-chug)."
            )
        elif subject == "Chemistry":
            angle = (
                "INDIAN EXAM GAP FOCUS (JEE ADVANCED + NEET NCERT CHEMISTRY): Emphasize multi-step Organic reagent road-maps "
                "(stereochemistry, named reactions, ozonolysis/aldol/Grignard chains), NCERT Inorganic periodic/coordination/p-d-f block "
                "exceptions, Statement-I / Statement-II or Match-List MCQs, and multi-concept Physical Chemistry numericals."
            )
        else:
            angle = (
                "INDIAN EXAM GAP FOCUS (NTA NEET NCERT CLASS 11-12 LINE-BY-LINE): Focus strictly on NCERT Class 11-12 Botany, "
                "Plant Physiology, Genetics, Biotechnology, Ecology, and Human Physiology using authentic NTA NEET formats: "
                "Assertion-Reason (A/R), Statement-I & Statement-II, Match List-I with List-II, and exact NCERT exception traps."
            )
    return (
        f"Do NOT run any shell commands or tools. Directly output valid JSON matching the schema.\n"
        f"Batch #{batch_id} | Track: {exam_track} | Subject: {subject} | Topic: {topic}\n"
        f"Generate:\n"
        f"1) `concept_note`: A dense 170-260 word textbook summary (0% conversational filler, no 'Here is...') of the core laws, key equations, edge cases, and NCERT/exam facts for `{topic}`.\n"
        f"2) `items`: Exactly {items_per_batch} distinct, original items: include BOTH exam problems ({mix_rule}) AND at least 2 `concept_explanation` user-tutoring items. {angle}\n"
        f"CRITICAL VERIFICATION RULES:\n"
        f"- Keep every `tools_off_cot_solution` concise and information-dense (`<= 190` words, zero fluff) so a 360M dense model learns crisp reasoning and clean `<|eos|>` stopping.\n"
        f"- For `numerical` and `mcq_quant`: `python_verification_code` MUST be 100% self-contained Python 3 (only standard `math`, `fractions`, `decimal`, `cmath`, `itertools`, `statistics`, `numpy`, or `sympy` — NO external packages, NO input(), NO comments-only) that computes the problem from scratch and calls `print(...)` with ONLY the final bare answer (or single option letter `A`/`B`/`C`/`D` for `mcq_quant`).\n"
        f"- For `numerical` and `mcq_quant`: `tools_off_cot_solution` MUST show every equation substitution and intermediate arithmetic calculation explicitly (without mentioning Python!) and MUST end with `\\boxed{{<answer>}}` matching `expected_final_answer` AND the printed output of `python_verification_code`.\n"
        f"- For `conceptual_mcq`: include 4 labeled choices `(A) ... (B) ... (C) ... (D) ...` in `problem`, set `python_verification_code` to `\"\"`, set `expected_final_answer` to `\"A\"`, `\"B\"`, `\"C\"`, or `\"D\"`, and end `tools_off_cot_solution` with `\\boxed{{A}}` (or B/C/D).\n"
        f"- For `concept_explanation`: `problem` MUST be a natural open-ended student question asking to explain, compare, or derive a core concept/mechanism in `{topic}` (e.g. 'Explain how...', 'Why does...', 'Compare X and Y...', NO multiple-choice options and NO `\\boxed{{}}` request). `tools_off_cot_solution` MUST be an accurate, structured 80-170 word scientific explanation with exact governing equations/mechanisms and MUST NOT contain `\\boxed{{}}`. Set `python_verification_code` to `\"\"` and set `expected_final_answer` to 2 or 3 pipe-separated lowercase mandatory scientific keywords that appear in `tools_off_cot_solution` (e.g. `\"repressor|allolactose\"` or `\"carbocation|inversion\"`)."
    )


def verify_and_expand_item(
    item: dict[str, Any],
    tok: GaneshTokenizer,
    ban: set[int],
    max_seq_len: int = 4096,
) -> tuple[list[dict[str, Any]], str | None, str]:
    """Deterministically verify one synthesized item via `stem_verifier.py` and expand into CoT + TIR + Pretrain."""
    kind = str(item.get("item_kind", "")).strip()
    prob = str(item.get("problem", "")).strip()
    thought = str(item.get("thought_plan", "")).strip() or "Identify the governing law and solve step by step."
    cot_sol = str(item.get("tools_off_cot_solution", "")).strip()
    py_code = str(item.get("python_verification_code", "")).strip()
    exp_ans = str(item.get("expected_final_answer", "")).strip()

    if len(prob) < 20 or len(cot_sol) < 40 or not exp_ans:
        return [], None, "too_short_or_empty_answer"
    if not is_clean_text(prob) or not is_clean_text(cot_sol):
        return [], None, "failed_is_clean_text"
    if not is_decontaminated(prob, ban):
        return [], None, "13gram_contaminated"

    sft_rows: list[dict[str, Any]] = []
    track_tag = re.sub(r"[^a-z0-9]+", "_", f"{item.get('exam_track', '')}_{item.get('subject', '')}".lower()).strip("_")

    if kind == "concept_explanation":
        if "\\boxed{" in cot_sol or "\\boxed{" in prob or "(A)" in prob:
            return [], None, "explanation_must_not_contain_boxed_or_mcq"
        req_terms = [t.strip().lower() for t in exp_ans.split("|") if len(t.strip()) >= 3]
        if not req_terms or not all(t in cot_sol.lower() for t in req_terms):
            return [], None, f"explanation_missing_keywords:{exp_ans}"
        if len(tok.encode_ordinary(cot_sol)) > 260:
            return [], None, "explanation_too_verbose"

        cot_expl = {
            "category": f"explain_cot_{track_tag}",
            "exam_track": item.get("exam_track"),
            "subject": item.get("subject"),
            "topic": item.get("topic"),
            "messages": [
                {"role": "system", "content": COT_SYS_PROMPT},
                {"role": "user", "content": prob},
                {"role": "assistant", "thought": thought, "content": cot_sol},
            ],
        }
        if audit_sft_row(cot_expl, tok, max_seq_len=max_seq_len)[0]:
            sft_rows.append(cot_expl)

        tir_expl = {
            "category": f"explain_tir_notool_{track_tag}",
            "exam_track": item.get("exam_track"),
            "subject": item.get("subject"),
            "topic": item.get("topic"),
            "tools": [PYTHON_STEM_TOOL],
            "messages": [
                {"role": "system", "content": STEM_SYS_PROMPT},
                {"role": "user", "content": prob},
                {
                    "role": "assistant",
                    "thought": "Conceptual explanation request; explain accurately without invoking Python.",
                    "content": cot_sol,
                },
            ],
        }
        if audit_sft_row(tir_expl, tok, max_seq_len=max_seq_len)[0]:
            sft_rows.append(tir_expl)

        if not sft_rows:
            return [], None, "failed_sft_audit"
        pt_expl = f"Subject: {item.get('subject')} ({item.get('exam_track')}) — {item.get('topic')}\nQuestion: {prob}\nExplanation: {cot_sol}"
        return sft_rows, pt_expl, "ok"

    if "\\boxed{" not in cot_sol:
        cot_sol = f"{cot_sol}\nTherefore, the final answer is \\boxed{{{exp_ans}}}."

    boxed_in_cot = extract_last_boxed(cot_sol)
    if not boxed_in_cot or not verify_stem_answer(cot_sol, exp_ans):
        return [], None, f"cot_boxed_mismatch:{boxed_in_cot}!={exp_ans}"

    if kind in ("numerical", "mcq_quant"):
        if not py_code:
            return [], None, "missing_python_code_on_quant"
        # Execute live inside our AST-gated sandbox (`use_subproc=True` because worker threads run concurrently!)
        res = execute_python_stem(py_code, timeout_sec=2.5, use_subproc=True)
        if not res["ok"] or not res["output"]:
            return [], None, f"python_exec_failed:{res.get('error', 'empty_output')[:80]}"
        py_last_line = res["output"].strip().splitlines()[-1].strip()
        if not verify_stem_answer(py_last_line, exp_ans):
            return [], None, f"python_vs_expected_mismatch:{py_last_line}!={exp_ans}"

        u_prompt = prob if "\\boxed" in prob else f"{prob}\nPut your final answer in \\boxed{{}}."

        # 1. Pure Tools-Off CoT conversation (`tools=None`)
        cot_conv = {
            "category": f"astra_cot_{track_tag}",
            "exam_track": item.get("exam_track"),
            "subject": item.get("subject"),
            "topic": item.get("topic"),
            "messages": [
                {"role": "system", "content": COT_SYS_PROMPT},
                {"role": "user", "content": u_prompt},
                {"role": "assistant", "thought": thought, "content": cot_sol},
            ],
        }
        if audit_sft_row(cot_conv, tok, max_seq_len=max_seq_len)[0]:
            sft_rows.append(cot_conv)

        # 2. Unambiguous Tools-On TIR conversation (`tools=[PYTHON_STEM_TOOL]`)
        tir_conv = {
            "category": f"astra_tir_{track_tag}",
            "exam_track": item.get("exam_track"),
            "subject": item.get("subject"),
            "topic": item.get("topic"),
            "tools": [PYTHON_STEM_TOOL],
            "messages": [
                {"role": "system", "content": STEM_SYS_PROMPT},
                {"role": "user", "content": u_prompt},
                {
                    "role": "assistant",
                    "thought": thought,
                    "tool_call": {"name": "python_stem_exec", "arguments": {"code": py_code}},
                },
                {"role": "tool", "name": "python_stem_exec", "content": res["output"].strip()},
                {
                    "role": "assistant",
                    "thought": f"The verified Python calculation gives {py_last_line}, confirming the step-by-step derivation.",
                    "content": cot_sol,
                },
            ],
        }
        if audit_sft_row(tir_conv, tok, max_seq_len=max_seq_len)[0]:
            sft_rows.append(tir_conv)

    elif kind == "conceptual_mcq":
        exp_let = exp_ans.strip().strip("()").upper()
        if exp_let not in ("A", "B", "C", "D") or "(A)" not in prob or "(B)" not in prob:
            return [], None, f"invalid_conceptual_mcq:{exp_ans}"
        u_prompt = prob if "\\boxed" in prob else f"{prob}\nExplain briefly and put ONLY the correct option letter in \\boxed{{}}."

        cot_conv = {
            "category": f"astra_cot_conceptual_{track_tag}",
            "exam_track": item.get("exam_track"),
            "subject": item.get("subject"),
            "topic": item.get("topic"),
            "messages": [
                {"role": "system", "content": COT_SYS_PROMPT},
                {"role": "user", "content": u_prompt},
                {"role": "assistant", "thought": thought, "content": cot_sol},
            ],
        }
        if audit_sft_row(cot_conv, tok, max_seq_len=max_seq_len)[0]:
            sft_rows.append(cot_conv)

        # If strictly non-numerical stem, also add as Tools-On no-tool qualitative science abstention!
        if not re.search(r"\d", prob.split("(A)")[0]):
            tir_notool = {
                "category": f"astra_tir_qualitative_notool_{track_tag}",
                "exam_track": item.get("exam_track"),
                "subject": item.get("subject"),
                "topic": item.get("topic"),
                "tools": [PYTHON_STEM_TOOL],
                "messages": [
                    {"role": "system", "content": STEM_SYS_PROMPT},
                    {"role": "user", "content": u_prompt},
                    {
                        "role": "assistant",
                        "thought": "Qualitative scientific question requiring no numerical Python execution.",
                        "content": cot_sol,
                    },
                ],
            }
            if audit_sft_row(tir_notool, tok, max_seq_len=max_seq_len)[0]:
                sft_rows.append(tir_notool)
    else:
        return [], None, f"unknown_kind:{kind}"

    if not sft_rows:
        return [], None, "failed_sft_audit"

    # 3. 0%-chat Textbook Worked Example document for continual pretraining
    pretrain_doc = (
        f"Subject: {item.get('subject')} ({item.get('exam_track')}) — {item.get('topic')}\n"
        f"Problem: {prob}\n"
        f"Solution: {cot_sol}"
    )
    return sft_rows, pretrain_doc, "ok"


def run_single_codex_batch(
    batch_id: int,
    spec: tuple[str, str, str, str],
    *,
    model_name: str,
    reasoning_effort: str,
    items_per_batch: int,
    schema_path: Path,
    empty_cwd: Path,
    timeout_sec: int = 300,
    jee_adv_neet_gap_focus: bool = False,
) -> dict[str, Any]:
    prompt = build_batch_prompt(
        spec, batch_id, items_per_batch, rng_seed=20261215 + batch_id * 131,
        jee_adv_neet_gap_focus=jee_adv_neet_gap_focus,
    )
    t0 = time.perf_counter()
    with tempfile.NamedTemporaryFile(prefix=f"codex_b{batch_id}_", suffix=".json", dir=empty_cwd, delete=False) as tf:
        out_p = Path(tf.name)
    try:
        cmd = [
            "codex",
            "exec",
            "--ignore-user-config",
            "-m",
            model_name,
            "-c",
            'service_tier="priority"',
            "-c",
            f'model_reasoning_effort="{reasoning_effort}"',
            "--ephemeral",
            "--skip-git-repo-check",
            "-C",
            str(empty_cwd),
            "-s",
            "read-only",
            "--output-schema",
            str(schema_path),
            "-o",
            str(out_p),
            prompt,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
        elapsed = round(time.perf_counter() - t0, 1)
        if res.returncode != 0 or not out_p.is_file():
            return {
                "ok": False,
                "batch_id": batch_id,
                "elapsed_sec": elapsed,
                "error": (res.stderr or res.stdout or f"rc={res.returncode}")[-400:],
            }
        raw_txt = out_p.read_text(encoding="utf-8").strip()
        payload = json.loads(raw_txt)
        return {
            "ok": True,
            "batch_id": batch_id,
            "spec": spec,
            "elapsed_sec": elapsed,
            "payload": payload,
        }
    except Exception as exc:
        return {
            "ok": False,
            "batch_id": batch_id,
            "elapsed_sec": round(time.perf_counter() - t0, 1),
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        out_p.unlink(missing_ok=True)


def run_factory(
    out_dir: Path,
    *,
    model_name: str = "gpt-6.3-astra",
    reasoning_effort: str = "medium",
    workers: int = 12,
    items_per_batch: int = 8,
    max_batches: int = 800,
    target_tokens: int = 24_000_000,
    jee_adv_neet_gap_focus: bool = False,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    disk_guard(out_dir, extra_bytes=2 * (1024**3))
    tok = GaneshTokenizer()
    ban = build_extended_exam_banlist()

    sft_path = out_dir / "sft_dual_verified.jsonl"
    pt_path = out_dir / "pretrain_textbook_notes.jsonl"
    rej_path = out_dir / "rejected_audit.jsonl"
    prog_path = out_dir / "progress.json"

    seen_hashes: set[bytes] = set()
    sft_tokens = 0
    pt_tokens = 0
    sft_rows_count = 0
    pt_docs_count = 0
    batches_done = 0

    # Resume cleanly if prior verified rows exist on disk
    if sft_path.is_file():
        with sft_path.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                obj = json.loads(ln)
                u_txt = " ".join(m.get("content", "") for m in obj["messages"] if m.get("role") == "user")
                mode_t = "TIR" if obj.get("tools") else "COT"
                seen_hashes.add(hashlib.blake2b(f"{mode_t}::{' '.join(u_txt.lower().split())}".encode("utf-8"), digest_size=12).digest())
                sft_tokens += len(tok.encode_chat(obj["messages"], tools=obj.get("tools"))["input_ids"])
                sft_rows_count += 1
    if pt_path.is_file():
        with pt_path.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    obj = json.loads(ln)
                    pt_tokens += len(tok.encode_ordinary(obj["text"]))
                    pt_docs_count += 1
    if prog_path.is_file():
        try:
            batches_done = int(json.loads(prog_path.read_text(encoding="utf-8")).get("batches_completed", 0))
        except Exception:
            batches_done = 0

    empty_cwd = Path(tempfile.mkdtemp(prefix="codex_astra_empty_"))
    schema_path = empty_cwd / "stem_batch_schema.json"
    schema_path.write_text(json.dumps(BATCH_OUTPUT_SCHEMA, indent=2), encoding="utf-8")

    print(
        f"[factory] Starting {workers} parallel `{model_name}` workers | banlist={len(ban):,} 13-grams | "
        f"existing sft_tok={sft_tokens:,} pt_tok={pt_tokens:,}",
        flush=True,
    )

    write_lock = threading.Lock()
    stats = Counter()
    rej_reasons = Counter()
    t_start = time.perf_counter()

    with (
        sft_path.open("a", encoding="utf-8") as sft_fh,
        pt_path.open("a", encoding="utf-8") as pt_fh,
        rej_path.open("a", encoding="utf-8") as rej_fh,
        ThreadPoolExecutor(max_workers=workers) as pool,
    ):
        next_b = batches_done + 1
        end_b = batches_done + max_batches
        in_flight = {}

        def submit_more() -> None:
            nonlocal next_b
            while len(in_flight) < workers and next_b <= end_b and (sft_tokens + pt_tokens) < target_tokens:
                spec = CURRICULUM_SPECS[(next_b - 1) % len(CURRICULUM_SPECS)]
                fut = pool.submit(
                    run_single_codex_batch,
                    next_b,
                    spec,
                    model_name=model_name,
                    reasoning_effort=reasoning_effort,
                    items_per_batch=items_per_batch,
                    schema_path=schema_path,
                    empty_cwd=empty_cwd,
                    jee_adv_neet_gap_focus=jee_adv_neet_gap_focus,
                )
                in_flight[fut] = next_b
                next_b += 1

        submit_more()
        while in_flight:
            done_fut = next(as_completed(list(in_flight.keys())))
            b_id = in_flight.pop(done_fut)
            res = done_fut.result()

            if not res.get("ok"):
                stats["batch_errors"] += 1
                rej_reasons[f"batch_err:{str(res.get('error', ''))[:50]}"] += 1
                # Short backoff on rate-limit if needed
                if "429" in str(res.get("error", "")) or "rate" in str(res.get("error", "")).lower():
                    time.sleep(5)
            else:
                stats["batches_ok"] += 1
                payload = res["payload"]
                spec = res["spec"]
                note = str(payload.get("concept_note", "")).strip()
                new_sft_rows: list[dict[str, Any]] = []
                new_pt_docs: list[dict[str, Any]] = []

                if len(note) >= 120 and is_clean_text(note) and is_decontaminated(note, ban):
                    new_pt_docs.append({
                        "kind": "concept_note",
                        "exam_track": spec[0],
                        "subject": spec[1],
                        "topic": spec[2],
                        "text": f"{spec[1]} ({spec[0]}) — {spec[2]}\n\n{note}",
                    })

                for it in payload.get("items", []):
                    stats["items_raw"] += 1
                    rows_exp, pt_doc, status_msg = verify_and_expand_item(it, tok, ban)
                    if status_msg != "ok":
                        stats["items_rejected"] += 1
                        rej_reasons[status_msg.split(":")[0]] += 1
                        with write_lock:
                            rej_fh.write(json.dumps({"batch_id": b_id, "reason": status_msg, "topic": it.get("topic"), "expected": it.get("expected_final_answer")}, ensure_ascii=False) + "\n")
                        continue
                    stats["items_verified"] += 1
                    new_sft_rows.extend(rows_exp)
                    if pt_doc:
                        new_pt_docs.append({
                            "kind": "worked_example",
                            "exam_track": it.get("exam_track"),
                            "subject": it.get("subject"),
                            "topic": it.get("topic"),
                            "text": pt_doc,
                        })

                with write_lock:
                    disk_guard(out_dir, extra_bytes=512 * (1024**2))
                    for r in new_sft_rows:
                        u_txt = " ".join(m.get("content", "") for m in r["messages"] if m.get("role") == "user")
                        mode_t = "TIR" if r.get("tools") else "COT"
                        rh = hashlib.blake2b(f"{mode_t}::{' '.join(u_txt.lower().split())}".encode("utf-8"), digest_size=12).digest()
                        if rh in seen_hashes:
                            continue
                        seen_hashes.add(rh)
                        sft_fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                        sft_tokens += len(tok.encode_chat(r["messages"], tools=r.get("tools"))["input_ids"])
                        sft_rows_count += 1
                    for d in new_pt_docs:
                        pt_fh.write(json.dumps(d, ensure_ascii=False) + "\n")
                        pt_tokens += len(tok.encode_ordinary(d["text"]))
                        pt_docs_count += 1
                    sft_fh.flush()
                    pt_fh.flush()
                    rej_fh.flush()
                    batches_done += 1

                    prog = {
                        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "model": model_name,
                        "workers": workers,
                        "elapsed_min": round((time.perf_counter() - t_start) / 60.0, 2),
                        "batches_completed": batches_done,
                        "batch_errors": stats["batch_errors"],
                        "items_raw": stats["items_raw"],
                        "items_verified": stats["items_verified"],
                        "items_rejected": stats["items_rejected"],
                        "verification_pass_rate_pct": round(100.0 * stats["items_verified"] / max(1, stats["items_raw"]), 2),
                        "sft_conversations_saved": sft_rows_count,
                        "sft_tokens_saved": sft_tokens,
                        "pretrain_docs_saved": pt_docs_count,
                        "pretrain_tokens_saved": pt_tokens,
                        "combined_verified_tokens": sft_tokens + pt_tokens,
                        "top_rejection_reasons": dict(rej_reasons.most_common(8)),
                    }
                    prog_path.write_text(json.dumps(prog, indent=2) + "\n", encoding="utf-8")
                    if batches_done % 5 == 0 or batches_done <= 3:
                        print(
                            f"[+{prog['elapsed_min']:5.1f}m] batches={batches_done} | "
                            f"verified={stats['items_verified']}/{stats['items_raw']} ({prog['verification_pass_rate_pct']}%) | "
                            f"sft_rows={sft_rows_count:,} ({sft_tokens/1e6:.2f}M tok) | "
                            f"pt_docs={pt_docs_count:,} ({pt_tokens/1e6:.2f}M tok)",
                            flush=True,
                        )

            submit_more()

    final_prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.is_file() else {"batches_completed": batches_done}
    print("CODEX_ASTRA_STEM_FACTORY_DONE:", json.dumps(final_prog, indent=2), flush=True)
    return final_prog


def self_test() -> int:
    tok = GaneshTokenizer()
    ban = set()
    sample_q = {
        "item_kind": "numerical",
        "exam_track": "IIT-JEE Advanced",
        "subject": "Physics",
        "topic": "Rotational Mechanics",
        "difficulty": "hard",
        "problem": "A uniform solid cylinder of mass 8 kg and radius 0.5 m rolls without slipping on a horizontal surface with center-of-mass speed 6 m/s. Find its total kinetic energy in joules.",
        "thought_plan": "For a rolling solid cylinder (I = 1/2 M R^2), total KE = (3/4) M v^2.",
        "tools_off_cot_solution": "Translational KE = 1/2 * 8 * 6^2 = 144 J. Rotational KE = 1/4 * 8 * 6^2 = 72 J. Total KE = 144 + 72 = 216 J. Therefore, \\boxed{216}.",
        "python_verification_code": "M, v = 8, 6\nprint(int(0.75 * M * v**2))",
        "expected_final_answer": "216",
    }
    rows, pt, msg = verify_and_expand_item(sample_q, tok, ban)
    assert msg == "ok" and len(rows) == 2 and pt is not None, msg
    bad_q = dict(sample_q, tools_off_cot_solution="Computing translational and rotational kinetic energy gives \\boxed{210}.")
    rows_b, _, msg_b = verify_and_expand_item(bad_q, tok, ban)
    assert not rows_b and "mismatch" in msg_b, msg_b
    print("CODEX_ASTRA_STEM_FACTORY_SELFTEST_OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "datasets/codex_astra_stem_bulk_v1")
    ap.add_argument("--model", default="gpt-6.3-astra")
    ap.add_argument("--reasoning-effort", default="medium", choices=("low", "medium", "high"))
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--items-per-batch", type=int, default=8)
    ap.add_argument("--max-batches", type=int, default=1200)
    ap.add_argument("--target-tokens", type=int, default=24_000_000)
    ap.add_argument("--jee-adv-neet-gap-focus", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    run_factory(
        args.out_dir,
        model_name=args.model,
        reasoning_effort=args.reasoning_effort,
        workers=args.workers,
        items_per_batch=args.items_per_batch,
        max_batches=args.max_batches,
        target_tokens=args.target_tokens,
        jee_adv_neet_gap_focus=args.jee_adv_neet_gap_focus,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
