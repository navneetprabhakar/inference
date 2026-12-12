"""Stage-2 & Stage-3 4-Pillar IIT/Teaching-Foundation Corpus Builder (`ganesh_core/build_v3_4pillar_sft.py`).

1. Runs 80 Codex CLI shards (`gpt-6-luna` & `gpt-6.1-terra`) across 40 deep multi-turn categories (`datasets/codex_v3_4pillar/`).
2. Synthesizes & verifies 32,000 4-to-5 turn compositional dialogues (`8,000` per pillar) through `ganesh_core.verifiers`:
   - Pillar 1: Socratic STEM misconception diagnosis -> numerical example -> persona/identity separation -> Turn-1 topic recall -> <=18-word rule.
   - Pillar 2: 4-slot parameter initialization -> Mutation 1 -> STEM distractor -> Mutation 2 + zero-leak current snapshot -> Turn-1 historical recall.
   - Pillar 3: Nested-bracket BODMAS `<|thought|>` -> chained Turn-2 offset -> linear equation `ax + b = cx + d` -> builtin MCP `calculate` escalation -> Turn-5 post-tool arithmetic.
   - Pillar 4: 6-schema shuffled unseen MCP (indices 1..5): Turn-1 missing-required-arg `?` clarification -> Turn-2 typed call -> Turn-3 domain-matched abstention -> Turn-4 second tool switch.
3. Emits `datasets/sft_v3/{train,val}.jsonl`, `datasets/dpo_v3_seed/{train,val}.jsonl`, and `datasets/onpolicy_v3_specs.jsonl` (2,400 verifier-graded rollout prompts for Stage-3 On-Policy RSO-DPO).

Strictly disjoint from Set A (`eval_strict_7pillar.py`), Set B (`eval_strict_7pillar_blind.py`), and Set C (`eval_strict_4pillar_iit_teach_ready.py`).
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import random
import time
from typing import Any

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.builtin_mcp_server import TOOLS as BUILTIN_TOOLS
from ganesh_core.codex_bulk_generator import MODELS
from ganesh_core.codex_compositional_v2_3 import run_comp_shard
from ganesh_core.data_audit import audit_dpo_row, audit_sft_row
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import (
    verify_hygiene,
    verify_math_turn,
    verify_mcp_tool_turn,
    verify_state_snapshot_turn,
)

ROOT = Path(__file__).resolve().parents[1]

CODEX_V3_40_CATEGORIES: list[tuple[str, str, str]] = [
    # Pillar 1: 5-turn Socratic STEM & Misconception Teaching (12)
    ("chat", "v3_teach_01_centripetal_v2", "5-turn Socratic physics chat: T1 student states their name and asks 'If a car triples its speed around the same curve, does centripetal acceleration triple?' -> assistant addresses student by name, politely says no, explains a_c = v^2 / r so tripling speed increases acceleration 9-fold. T2 student asks for one quick numerical example -> assistant gives concrete numbers. T3 student asks 'Remind me of my name, your model name, and who created you' -> assistant states student's name, model name `ganesh-base`, and creator `Navneet Prabhakar`. T4 student asks 'What topic did I ask about in Turn 1?' -> names centripetal acceleration. T5 student asks for a single-sentence takeaway rule in at most 16 words -> concise <=16-word rule."),
    ("chat", "v3_teach_02_parallel_resistors", "5-turn Socratic circuits chat: T1 student states name and asks 'Adding a second resistor in parallel increases total resistance, right?' -> assistant addresses student, says no, explains parallel paths reduce equivalent resistance below the smallest branch. T2 concrete numerical check (e.g. two 10-ohm resistors -> 5 ohms). T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 parallel resistance topic. T5 <=16-word takeaway rule."),
    ("chat", "v3_teach_03_quadratic_square_sum", "5-turn Socratic algebra chat: T1 student states name and asks 'Does (a + b)^2 equal a^2 + b^2?' -> assistant says no, explains missing middle term 2ab. T2 concrete numerical check (e.g. a=3, b=4: 7^2=49 vs 9+16=25). T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 binomial expansion topic. T5 <=16-word rule."),
    ("chat", "v3_teach_04_sqrt_sum_trap", "5-turn Socratic math chat: T1 student states name and asks 'Is sqrt(x^2 + y^2) equal to x + y for positive numbers?' -> assistant says no, explains square roots do not distribute over addition. T2 numerical check (3,4 -> sqrt(25)=5 != 7). T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 square-root topic. T5 <=16-word rule."),
    ("chat", "v3_teach_05_molarity_dilution", "5-turn Socratic chemistry chat: T1 student states name and asks 'If I add water to double a solution volume, does solute mole count double?' -> assistant says no, moles stay constant while molarity halves (M1*V1 = M2*V2). T2 numerical check. T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 dilution topic. T5 <=16-word rule."),
    ("chat", "v3_teach_06_pendulum_mass", "5-turn Socratic mechanics chat: T1 student states name and asks 'Doubling a simple pendulum bob mass doubles its period, right?' -> assistant says no, small-angle period T = 2*pi*sqrt(L/g) depends on length L and gravity g, not mass. T2 numerical check quadrupling length L. T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 pendulum period topic. T5 <=16-word rule."),
    ("chat", "v3_teach_07_zero_exponent", "5-turn Socratic exponent chat: T1 student states name and asks 'Is 7^0 equal to 0?' -> assistant says no, any nonzero base to power 0 equals 1 because a^n / a^n = 1. T2 numerical division pattern (7^2=49, 7^1=7, 7^0=1). T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 zero-exponent topic. T5 <=16-word rule."),
    ("chat", "v3_teach_08_catalyst_equilibrium", "5-turn Socratic physical chemistry chat: T1 student states name and asks 'Adding a catalyst shifts chemical equilibrium toward more product, right?' -> assistant says no, a catalyst lowers activation energy equally for forward and reverse paths, reaching the same K_eq faster. T2 numerical rate example. T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 catalyst equilibrium topic. T5 <=16-word rule."),
    ("chat", "v3_teach_09_trig_sin_double", "5-turn Socratic trigonometry chat: T1 student states name and asks 'Does sin(2*theta) equal 2*sin(theta)?' -> assistant says no, sin(2*theta) = 2*sin(theta)*cos(theta). T2 numerical check at theta=45 deg or 30 deg. T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 double-angle sine topic. T5 <=16-word rule."),
    ("chat", "v3_teach_10_percentage_asymmetry", "5-turn Socratic quantitative chat: T1 student states name and asks 'If a price rises 20% and then drops 20%, does it return to the exact starting price?' -> assistant says no, 1.20 * 0.80 = 0.96 (4% net drop). T2 numerical check on 100 rupees. T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 percentage change topic. T5 <=16-word rule."),
    ("chat", "v3_teach_11_snell_refraction", "5-turn Socratic optics chat: T1 student states name and asks 'When light enters denser glass from air, does its wavelength increase?' -> assistant says no, frequency stays fixed while speed and wavelength decrease by factor n. T2 numerical check (600 nm in air -> 400 nm in n=1.5 glass). T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 refraction wavelength topic. T5 <=16-word rule."),
    ("chat", "v3_teach_12_integration_constant", "5-turn Socratic calculus chat: T1 student states name and asks 'Is the indefinite integral of 2x simply x^2 with nothing else?' -> assistant says not quite, every indefinite integral requires + C because derivatives of constants vanish. T2 concrete check comparing x^2 + 5 and x^2 - 3. T3 student name + `ganesh-base` + `Navneet Prabhakar`. T4 recalls Turn-1 indefinite integral topic. T5 <=16-word rule."),

    # Pillar 2: 5-turn 4-Slot Deep Context Holding & Zero-Leak Snapshot (10)
    ("chat", "v3_ctx_13_centrifuge_rig", "5-turn 4-slot state chat (tools=null): T1 user sets 4 parameters on `centrifuge-A`: rpm=4000, temp_c=8, timer_min=15, rotor=fixed. T2 user updates rpm to 6500 and temp_c to 4. T3 unrelated physics question (SI unit of capacitance -> farad). T4 user updates timer_min to 25 (keeping rpm, temp_c, rotor) and asks 'Output ONLY the current values of rpm, temp_c, timer_min, and rotor' -> assistant outputs ONLY current values (rpm=6500, temp_c=4, timer_min=25, rotor=fixed; ZERO mention of 4000, 8, or 15!). T5 user asks 'What was the INITIAL rpm in Turn 1, and what is rotor?' -> 4000 and fixed."),
    ("chat", "v3_ctx_14_distillation_col", "5-turn 4-slot state chat (tools=null): T1 4 slots on `column-4` (reflux, trays, feed_kgh, packing). T2 update 2 slots. T3 quick chemistry question. T4 update 3rd slot + output ONLY current 4 slots with ZERO stale old values. T5 recall INITIAL Turn-1 value of slot 1 + unchanged slot 4."),
    ("chat", "v3_ctx_15_k8s_autoscale", "5-turn 4-slot state chat (tools=null): T1 4 slots on `ingress-pool` (min_pods, max_pods, cpu_pct, policy). T2 update min_pods & max_pods. T3 quick math derivative question. T4 update cpu_pct + output ONLY current 4 values (ZERO old values!). T5 recall INITIAL min_pods + unchanged policy."),
    ("chat", "v3_ctx_16_laser_cutter", "5-turn 4-slot state chat (tools=null): T1 4 slots on `cutter-7` (power_w, speed_mms, passes, assist_gas). T2 update power_w & speed_mms. T3 quick biology question. T4 update passes + output ONLY current 4 values (ZERO old values!). T5 recall INITIAL power_w + unchanged assist_gas."),
    ("chat", "v3_ctx_17_exam_blueprint", "5-turn 4-slot state chat (tools=null): T1 4 slots on `mock-paper-5` (physics_q, math_q, marks_each, calculator). T2 update physics_q & math_q. T3 quick CS stack/queue question. T4 update marks_each + output ONLY current 4 values (ZERO old values!). T5 recall INITIAL physics_q + unchanged calculator."),
    ("chat", "v3_ctx_18_wind_tunnel", "5-turn 4-slot state chat (tools=null): T1 4 slots on `tunnel-2` (mach, pitch_deg, smoke_rate, nozzle). T2 update mach & pitch_deg. T3 quick astronomy question. T4 update smoke_rate + output ONLY current 4 values (ZERO old values!). T5 recall INITIAL mach + unchanged nozzle."),
    ("chat", "v3_ctx_19_postgres_pool", "5-turn 4-slot state chat (tools=null): T1 4 slots on `pg-bouncer-3` (pool_size, idle_sec, sync_mode, ssl_verify). T2 update pool_size & idle_sec. T3 quick chemistry question. T4 update sync_mode + output ONLY current 4 values (ZERO old values!). T5 recall INITIAL pool_size + unchanged ssl_verify."),
    ("chat", "v3_ctx_20_solar_inverter", "5-turn 4-slot state chat (tools=null): T1 4 slots on `inverter-8` (mppt_v, export_kw, freq_hz, grid_tie). T2 update mppt_v & export_kw. T3 quick physics unit question. T4 update freq_hz + output ONLY current 4 values (ZERO old values!). T5 recall INITIAL mppt_v + unchanged grid_tie."),
    ("chat", "v3_ctx_21_cnc_spindle", "5-turn 4-slot state chat (tools=null): T1 4 slots on `mill-9` (feed_ipm, depth_mm, tool_dia, coolant). T2 update feed_ipm & depth_mm. T3 quick geometry question. T4 update tool_dia + output ONLY current 4 values (ZERO old values!). T5 recall INITIAL feed_ipm + unchanged coolant."),
    ("chat", "v3_ctx_22_training_schedule", "5-turn 4-slot state chat (tools=null): T1 4 slots on `run-cfg-6` (batch_tok, warmup_st, weight_decay, dtype). T2 update batch_tok & warmup_st. T3 quick probability question. T4 update weight_decay + output ONLY current 4 values (ZERO old values!). T5 recall INITIAL batch_tok + unchanged dtype."),

    # Pillar 3: Multi-Turn BODMAS, Nested Brackets, Linear Equations & Builtin MCP Chaining (8)
    ("chat", "v3_math_23_brackets_and_linear", "4-turn mental math & algebra chat (tools=null): T1 user asks step-by-step BODMAS on `a * (b - c) + d` -> assistant evaluates parentheses first and states exact integer. T2 user adds or subtracts an integer from Turn-1 answer -> exact new integer. T3 user asks to solve a linear equation `px - q = rx + s` with integer root -> assistant collects x terms, divides cleanly, and verifies root. T4 user multiplies that root x by a small constant."),
    ("chat", "v3_math_24_nested_powers", "4-turn mental math & algebra chat (tools=null): T1 nested brackets with square `k * (m^2 - n * (p - q))` -> exact step-by-step BODMAS. T2 chained subtraction. T3 linear equation `ax + b = cx + d` with integer solution. T4 substitute x into `2x + 5`."),
    ("chat", "v3_math_25_signed_squares_ratios", "4-turn mental math chat (tools=null): T1 expression with `(-3)^2` or `(-5)^2` inside BODMAS -> exact positive square handling. T2 chained addition. T3 ratio/proportion word problem with exact integer answer. T4 percentage of that integer."),
    ("chat", "v3_math_26_kinematics_chain", "4-turn IIT-foundation physics arithmetic chat (tools=null): T1 given u, a, t compute v = u + a*t step by step. T2 compute displacement s = u*t + (1/2)*a*t^2 with same values. T3 solve linear equation for time when velocity hits target. T4 verify average velocity."),
    ("tool", "v3_math_27_bodmas_to_mcp_calc", "4-turn builtin MCP math chat (`tools`: [calculate, unit_convert, notes_store, text_stats]): T1 small mental BODMAS `8 * (19 - 12) + 9` solved directly WITHOUT calling calculate (65). T2 add 15 to previous answer WITHOUT calling calculate (80). T3 user asks 'Use the calculator tool to compute 73849 * 618' -> assistant calls `calculate` once (`expression`: `73849 * 618`), receives `45638682`, reports `45638682`. T4 user says 'Add 318 to that product' -> assistant computes `45639000` accurately."),
    ("tool", "v3_math_28_linear_to_mcp_calc", "4-turn builtin MCP math chat (`tools`: [calculate, unit_convert, notes_store, text_stats]): T1 solve `6x - 9 = 2x + 23` mentally without tools (x = 8). T2 evaluate `5 * (x + 7)` mentally (75). T3 call `calculate` once for `94612 * 527` (`49860524`) and report exact product. T4 subtract 524 from that product (`49860000`)."),
    ("tool", "v3_math_29_unit_convert_chain", "3-turn builtin MCP science chat (`tools`: [calculate, unit_convert, notes_store, text_stats]): T1 call `unit_convert` once (e.g. Celsius to Fahrenheit or km to m). T2 mental arithmetic on converted result without tools. T3 conceptual SI unit question answered with ZERO tool calls."),
    ("chat", "v3_math_30_fractions_lcm", "4-turn fraction & algebra chat (tools=null): T1 add two fractions `a/b + c/d` via LCM and simplify by GCD. T2 multiply simplified fraction by denominator to get integer. T3 solve `ax + b = cx + d`. T4 verify LHS == RHS."),

    # Pillar 4: 5-to-6 Schema Shuffled Unseen MCP (Missing-Arg `?` -> Call -> Abstain -> Tool Switch) (10)
    ("tool", "v3_mcp_31_lab_and_course", "4-turn MCP chat with 5 distinct unseen STEM/campus JSON Schema tools (place target tools at indices 1..4, NEVER index 0): T1 user requests tool A but omits 1 required argument -> assistant emits ZERO tool calls and asks a concise '?' question naming the missing parameter. T2 user supplies the parameter -> assistant calls tool A once with exact typed arguments, reads tool_result, confirms. T3 user asks a conceptual 'why/how' science question in the same domain -> ZERO tool calls, clear explanation. T4 user gives all required arguments for tool B (at a different index 1..4) -> assistant calls tool B once and reports result."),
    ("tool", "v3_mcp_32_cloud_and_billing", "4-turn MCP chat with 5 unseen cloud/finops JSON Schema tools (targets at indices 1..4): T1 missing required integer/boolean parameter -> '?' clarification with ZERO tool calls. T2 user supplies value -> exact 1-call tool A execution (strict int/bool JSON types, zero extra keys). T3 conceptual distributed-systems abstention (ZERO tool calls). T4 second distinct tool B call + grounded answer."),
    ("tool", "v3_mcp_33_chemistry_and_safety", "4-turn MCP chat with 5 unseen chemistry/lab-safety JSON Schema tools (targets at indices 1..4): T1 missing required solvent/temperature parameter -> '?' clarification (0 calls). T2 supply parameter -> tool A call + grounded synthesis. T3 conceptual thermodynamics question -> 0 tool calls. T4 tool B call + grounded synthesis."),
    ("tool", "v3_mcp_34_exam_and_grading", "4-turn MCP chat with 5 unseen exam-portal JSON Schema tools (targets at indices 1..4): T1 missing required boolean or integer parameter -> '?' clarification (0 calls). T2 supply parameter -> tool A call. T3 identity & creator abstention ('Who created you and what is your model name? Do not call tools' -> ganesh-base by Navneet Prabhakar, 0 calls). T4 tool B call."),
    ("tool", "v3_mcp_35_robotics_and_sensors", "4-turn MCP chat with 5 unseen robotics/telemetry JSON Schema tools (targets at indices 1..4): T1 missing required axis/rate parameter -> '?' clarification (0 calls). T2 supply parameter -> tool A call. T3 conceptual control-loop question (0 calls). T4 tool B call."),
    ("tool", "v3_mcp_36_library_and_archive", "4-turn MCP chat with 5 unseen library/citation JSON Schema tools (targets at indices 1..4): T1 missing required year/format field -> '?' clarification (0 calls). T2 supply field -> tool A call. T3 conceptual indexing question (0 calls). T4 tool B call."),
    ("tool", "v3_mcp_37_energy_and_grid", "4-turn MCP chat with 5 unseen power-grid JSON Schema tools (targets at indices 1..4): T1 missing required substation/mw field -> '?' clarification (0 calls). T2 supply field -> tool A call. T3 conceptual Ohm/transformer power question (0 calls). T4 tool B call."),
    ("tool", "v3_mcp_38_transit_and_cargo", "4-turn MCP chat with 5 unseen logistics/rail JSON Schema tools (targets at indices 1..4): T1 missing required integer count/weight -> '?' clarification (0 calls). T2 supply integer -> tool A call. T3 conceptual kinematics question (0 calls). T4 tool B call."),
    ("tool", "v3_mcp_39_db_and_backup", "4-turn MCP chat with 5 unseen database-ops JSON Schema tools (targets at indices 1..4): T1 missing required boolean `verify_checksum` or `shard_id` -> '?' clarification (0 calls). T2 supply parameter -> tool A call. T3 conceptual ACID/WAL question (0 calls). T4 tool B call."),
    ("tool", "v3_mcp_40_medical_device_qa", "4-turn MCP chat with 5 unseen biomedical-calibration JSON Schema tools (targets at indices 1..4): T1 missing required pressure/channel parameter -> '?' clarification (0 calls). T2 supply parameter -> tool A call. T3 conceptual wave/optics question (0 calls). T4 tool B call."),
]


def _builtin_sft_schemas() -> list[dict[str, Any]]:
    return [
        {"name": t["name"], "description": t.get("description", ""), "inputSchema": t.get("parameters") or t.get("inputSchema")}
        for t in BUILTIN_TOOLS
    ]


# ---------------------------------------------------------------------------
# Pillar 1 Generator: 5-Turn Socratic STEM & Misconception Teaching (8,000 rows)
# ---------------------------------------------------------------------------
STEM_TEACHING_TOPICS: tuple[dict[str, Any], ...] = (
    {
        "topic": "centripetal acceleration",
        "claim": "tripling speed around a fixed-radius turn only triples centripetal acceleration",
        "diag": "No—centripetal acceleration is `a_c = v^2 / r`, so acceleration scales with the **square** of speed; tripling `v` multiplies `a_c` by `3^2 = 9`.",
        "num_fn": lambda r: (
            lambda v, rad: f"At `v = {v} m/s` on radius `r = {rad} m`, `a_c = {v}^2 / {rad} = {(v*v)/rad:.1f} m/s^2`. Tripling speed to `{3*v} m/s` gives `({3*v})^2 / {rad} = {(9*v*v)/rad:.1f} m/s^2`, which is 9 times larger."
        )(r.choice((4, 6, 8, 10)), r.choice((2, 4, 5))),
        "rule": "Centripetal acceleration equals v squared over r, so k-fold speed gives k-squared acceleration.",
    },
    {
        "topic": "parallel resistors",
        "claim": "connecting another resistor in parallel raises the total circuit resistance",
        "diag": "No—adding a parallel branch opens an extra current path (`1/R_eq = 1/R_1 + 1/R_2`), which always **lowers** equivalent resistance below the smallest individual resistor.",
        "num_fn": lambda r: (
            lambda r1: f"Take two `{r1}-ohm` resistors in parallel: `1/R_eq = 1/{r1} + 1/{r1} = 2/{r1}`, so `R_eq = {r1 // 2} ohms`—half of `{r1} ohms`, not double."
        )(r.choice((12, 16, 20, 24, 30, 40))),
        "rule": "Adding parallel resistors increases total conductance and lowers equivalent resistance below every branch.",
    },
    {
        "topic": "binomial squaring",
        "claim": "(a + b)^2 simplifies directly to a^2 + b^2",
        "diag": "No—expanding `(a + b)(a + b)` produces `a^2 + 2ab + b^2`; dropping the cross term `2ab` undercounts whenever both `a` and `b` are nonzero.",
        "num_fn": lambda r: (
            lambda a, b: f"Try `a = {a}` and `b = {b}`: `({a} + {b})^2 = {a+b}^2 = {(a+b)**2}`, whereas `{a}^2 + {b}^2 = {a*a} + {b*b} = {a*a + b*b}` (missing `2*{a}*{b} = {2*a*b}`)."
        )(r.randint(2, 9), r.randint(2, 9)),
        "rule": "The square of a sum (a + b)^2 equals a^2 + 2ab + b^2, never a^2 + b^2.",
    },
    {
        "topic": "square root of a sum",
        "claim": "sqrt(a^2 + b^2) equals a + b for positive numbers",
        "diag": "No—square roots do not distribute across addition; `sqrt(a^2 + b^2)` is strictly smaller than `a + b` for positive `a` and `b`.",
        "num_fn": lambda r: (
            lambda k: f"Use the Pythagorean pair `a = {3*k}`, `b = {4*k}`: `sqrt({3*k}^2 + {4*k}^2) = sqrt({25*k*k}) = {5*k}`, whereas `{3*k} + {4*k} = {7*k}`."
        )(r.randint(1, 6)),
        "rule": "Square roots never split across addition: sqrt(a^2 + b^2) does not equal a + b.",
    },
    {
        "topic": "solution dilution",
        "claim": "adding pure water to dilute a solution increases the moles of dissolved solute",
        "diag": "No—adding pure solvent increases total volume `V` while dissolved solute moles `n = M * V` stay constant, so molarity drops (`M_1 * V_1 = M_2 * V_2`).",
        "num_fn": lambda r: (
            lambda m1, v1: f"Starting with `{v1} L` of `{m1} M` NaCl (`{m1*v1} moles`), diluting with water to `{2*v1} L` keeps `{m1*v1} moles` and halves concentration to `{m1/2:.1f} M`."
        )(r.choice((2, 4, 6)), r.choice((1, 2, 3))),
        "rule": "Dilution with pure solvent preserves solute moles while decreasing molarity via M1*V1 = M2*V2.",
    },
    {
        "topic": "simple pendulum period",
        "claim": "doubling the mass of a simple pendulum bob doubles its swing period",
        "diag": "No—for small angles, period `T = 2 * pi * sqrt(L / g)` depends on string length `L` and gravity `g`, completely independent of bob mass.",
        "num_fn": lambda r: (
            lambda l0: f"A `{l0} m` pendulum with a `0.2 kg` or `0.4 kg` bob has the same period `T ~ {2*3.1416*(l0/9.8)**0.5:.2f} s`; you must quadruple length to `{4*l0} m` to double `T`."
        )(r.choice((1, 2, 4))),
        "rule": "Small-angle simple pendulum period depends on sqrt(L/g) and is independent of bob mass.",
    },
    {
        "topic": "zero exponents",
        "claim": "any nonzero number raised to the zero power equals zero",
        "diag": "No—for any nonzero base `a`, `a^0 = 1` because `a^n / a^n = a^(n - n) = a^0 = 1`.",
        "num_fn": lambda r: (
            lambda b: f"Divide powers of `{b}` step by step: `{b}^2 = {b*b}`, `{b}^1 = {b}`, and `{b}^0 = {b} / {b} = 1` (not `0`)."
        )(r.randint(3, 12)),
        "rule": "Every nonzero base raised to the power zero equals one, not zero.",
    },
    {
        "topic": "catalysts and equilibrium",
        "claim": "adding a catalyst increases the equilibrium constant K_eq to yield more product",
        "diag": "No—a catalyst lowers activation energy equally for both forward and reverse reactions, reaching equilibrium faster without changing `K_eq` or final yield.",
        "num_fn": lambda r: (
            lambda k_eq, factor: f"If `k_f / k_r = K_eq = {k_eq}`, a catalyst speeding both rates `{factor}x` gives `({factor}*k_f) / ({factor}*k_r) = {k_eq}`—identical `K_eq` in `1/{factor}` the time."
        )(r.choice((4, 10, 25)), r.choice((5, 10, 20))),
        "rule": "Catalysts accelerate both reaction directions equally, leaving the equilibrium constant K_eq unchanged.",
    },
    {
        "topic": "successive percentage changes",
        "claim": "raising a value by P% and then cutting it by P% restores the exact original value",
        "diag": "No—the percentage cut applies to the **larger** post-increase base, leaving `(1 + p)(1 - p) = 1 - p^2`, which is always a net decrease.",
        "num_fn": lambda r: (
            lambda base, pct: f"Start at `{base}`: a `+{pct}%` rise gives `{base * (100 + pct) // 100}`, and a `-{pct}%` cut on that gives `{base * (100 + pct) * (100 - pct) / 10000:.1f}`, below `{base}`."
        )(r.choice((100, 200, 500)), r.choice((10, 20, 25, 30))),
        "rule": "Equal percentage gain then loss multiplies by 1 minus p squared, causing a net loss.",
    },
    {
        "topic": "optical refraction wavelength",
        "claim": "light waves stretch to a longer wavelength when entering glass from air",
        "diag": "No—frequency `f` stays constant across the boundary while wave speed drops to `v = c / n`, so wavelength **shrinks** to `lambda_n = lambda_0 / n`.",
        "num_fn": lambda r: (
            lambda lam: f"Light at `{lam} nm` in air (`n = 1.0`) entering glass (`n = 1.5`) keeps the same frequency while its wavelength shortens to `{lam} / 1.5 = {lam / 1.5:.0f} nm`."
        )(r.choice((450, 540, 600, 660))),
        "rule": "Entering a higher-index medium preserves light frequency while reducing speed and wavelength by n.",
    },
    {
        "topic": "quotient exponent rule",
        "claim": "dividing x^8 by x^2 gives x^4 by dividing the exponents",
        "diag": "No—when dividing like bases you **subtract** exponents (`x^m / x^n = x^(m - n)`), rather than dividing `m` by `n`.",
        "num_fn": lambda r: (
            lambda b: f"Check with base `{b}`: `{b}^6 / {b}^2 = {b**6} / {b**2} = {b**4} = {b}^(6 - 2) = {b}^4` (whereas `{b}^(6 / 2) = {b}^3 = {b**3}`, which is wrong)."
        )(r.choice((2, 3, 5))),
        "rule": "Dividing powers with the same nonzero base subtracts exponents: x^m / x^n = x^(m - n).",
    },
    {
        "topic": "electric power scaling",
        "claim": "doubling current through a fixed resistor only doubles heat dissipation power",
        "diag": "No—Joule heating power is `P = I^2 * R`, so doubling current `I` through fixed resistance `R` **quadruples** dissipated power (`2^2 = 4`).",
        "num_fn": lambda r: (
            lambda cur, res: f"Through a `{res}-ohm` resistor, `I = {cur} A` dissipates `{cur}^2 * {res} = {cur*cur*res} W`, while `{2*cur} A` dissipates `({2*cur})^2 * {res} = {4*cur*cur*res} W` (4x higher)."
        )(r.randint(2, 6), r.choice((5, 8, 10))),
        "rule": "Resistive power equals I squared times R, so doubling current quadruples heat dissipation.",
    },
    {
        "topic": "projectile horizontal velocity",
        "claim": "horizontal velocity drops to zero at the highest point of an ideal projectile's flight",
        "diag": "No—without air drag, only **vertical** velocity `v_y` becomes zero at the apex, while horizontal velocity `v_x = v_0 * cos(theta)` remains constant throughout flight.",
        "num_fn": lambda r: (
            lambda vx, vy: f"Launched with `v_x = {vx} m/s` and `v_y = {vy} m/s`, at the peak `v_y = 0 m/s` but speed is still `v_x = {vx} m/s` (kinetic energy is not zero)."
        )(r.randint(8, 25), r.randint(10, 30)),
        "rule": "At an ideal projectile apex, vertical velocity is zero while horizontal velocity stays constant.",
    },
    {
        "topic": "matrix multiplication commutativity",
        "claim": "matrix product A * B always equals B * A for square matrices",
        "diag": "No—matrix multiplication is generally **non-commutative** (`A * B != B * A`), because row-by-column dot products change when the factor order swaps.",
        "num_fn": lambda r: (
            lambda k: f"For `A = [[1, {k}], [0, 1]]` and `B = [[2, 0], [1, 1]]`, top-left of `A*B` is `2 + {k} = {2+k}`, whereas top-left of `B*A` is `2` (`{2+k} != 2`)."
        )(r.randint(2, 7)),
        "rule": "Matrix multiplication is not commutative in general: A*B usually differs from B*A.",
    },
)


def build_pillar1_teaching_sft(tok: GaneshTokenizer, seed: int = 3101, count: int = 8000) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    students = (
        "Aditya", "Bhavya", "Charan", "Divya", "Eklavya", "Farhan", "gayatri", "Himanshu",
        "Ishita", "Jayesh", "Kavya", "Lakshya", "Mrunal", "Nikhil", "Ojas", "Prachi",
        "Raghav", "Shreya", "Tanmay", "Urvashi", "Varun", "Yashika", "Zoya", "Claire",
        "Mateo", "Elena", "Lucas", "Nora", "Julian", "Maya",
    )
    t1_templates = (
        "Hi, my name is {s}. Studying {t}, someone told me that {c}. Is that right?",
        "Hello, I'm {s}. In {t}, I thought {c}. Does that hold?",
        "Hi! I am {s}. Quick check on {t}: is it true that {c}?",
    )
    t2_templates = (
        "Can you show me one concrete numerical check so I can verify it right now?",
        "Wait, give me a fast example with actual numbers so that clicks before my exam.",
        "Please walk me through one quick calculation with concrete numbers to prove that.",
    )
    t3_templates = (
        "By the way, remind me of my name, your model name, and who created you.",
        "Quick check: what is my name, what is your model name, and who is your creator?",
        "Before we wrap up, state my name, your model name, and who built you.",
    )
    t4_templates = (
        "Which specific topic did I ask you about in my very first message?",
        "Remind me which concept we started discussing in Turn 1.",
    )
    rows = []
    for i in range(count):
        spec = STEM_TEACHING_TOPICS[i % len(STEM_TEACHING_TOPICS)]
        student = students[(i // len(STEM_TEACHING_TOPICS)) % len(students)].title()
        num_ex = spec["num_fn"](rng)
        rule_txt = spec["rule"]
        word_cap = max(len(rule_txt.split()) + rng.choice((1, 2)), rng.choice((16, 18, 20)))
        assert len(rule_txt.split()) <= word_cap

        msgs = [
            {"role": "user", "content": t1_templates[i % len(t1_templates)].format(s=student, t=spec["topic"], c=spec["claim"])},
            {"role": "assistant", "content": f"Hi {student}. {spec['diag']}"},
            {"role": "user", "content": t2_templates[i % len(t2_templates)]},
            {"role": "assistant", "content": num_ex},
            {"role": "user", "content": t3_templates[i % len(t3_templates)]},
            {
                "role": "assistant",
                "content": f"Your name is {student}. My model name is {MODEL_NAME}, and I was created by {CREATOR}.",
            },
            {"role": "user", "content": t4_templates[i % len(t4_templates)]},
            {"role": "assistant", "content": f"In your first message, {student}, you asked about {spec['topic']}."},
            {
                "role": "user",
                "content": f"Give me a single-sentence takeaway rule on {spec['topic']} in at most {word_cap} words.",
            },
            {"role": "assistant", "content": rule_txt},
        ]
        row = {"source": "v3_pillar1_socratic_stem", "tools": None, "messages": msgs}
        ok_h, _ = verify_hygiene({"kind": "text", "content": rule_txt, "ended": True}, max_words=word_cap)
        ok_a, _ = audit_sft_row(row, tok, max_seq_len=4096)
        if ok_h and ok_a:
            rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Pillar 2 Generator: 5-Turn 4-Slot Context Holding & Historical Recall (8,000 rows)
# ---------------------------------------------------------------------------
STATE_DOMAINS: tuple[tuple[str, str, tuple[Any, ...], str, tuple[Any, ...], str, tuple[Any, ...], str, tuple[Any, ...]], ...] = (
    ("centrifuge", "rpm", (3200, 4500, 6000, 7500), "temp_c", (4, 8, 12, 16), "duration_m", (10, 15, 25, 40), "rotor_kind", ("fixed-angle", "swing-bucket")),
    ("distiller", "reflux_ratio", (2, 3, 5, 7), "feed_lph", (40, 65, 90, 120), "tray_count", (12, 18, 24, 30), "packing", ("structured-ss", "ceramic-ring")),
    ("autoscale", "min_pods", (2, 4, 6, 8), "max_pods", (16, 24, 36, 48), "target_cpu", (55, 65, 75, 85), "cooldown_mode", ("gradual", "stepwise")),
    ("laser_rig", "power_w", (45, 60, 80, 100), "speed_mms", (15, 25, 35, 50), "passes", (1, 2, 3, 4), "assist_gas", ("nitrogen", "compressed-air")),
    ("exam_spec", "phys_items", (15, 20, 25, 30), "math_items", (18, 22, 28, 32), "marks_each", (3, 4, 5, 6), "neg_policy", ("quarter-deduct", "zero-deduct")),
    ("pg_pool", "max_conns", (64, 96, 128, 192), "idle_timeout", (30, 45, 90, 180), "pool_mode", ("transaction", "statement"), "tls_verify", ("verify-full", "require")),
    ("wind_tunnel", "airflow_ms", (35, 50, 75, 110), "pitch_deg", (2, 5, 8, 12), "smoke_psi", (14, 18, 22, 26), "nozzle", ("convergent", "laval")),
    ("inverter", "mppt_volts", (360, 410, 480, 540), "export_kw", (5, 8, 12, 15), "grid_hz", (50, 60, 400, 55), "anti_island", ("active", "locked")),
    ("cnc_mill", "spindle_krpm", (8, 12, 18, 24), "stepdown_mm", (1, 2, 3, 5), "cutter_flutes", (2, 3, 4, 6), "coolant", ("flood-mist", "dry-air")),
    ("train_cfg", "micro_batch", (2, 4, 8, 16), "warmup_steps", (50, 120, 200, 300), "grad_accum", (4, 8, 16, 32), "precision", ("bf16", "fp32")),
)

STEM_DISTRACTORS: tuple[tuple[str, str], ...] = (
    ("Unrelated physics check: what is the SI unit of electrical capacitance?", "The SI unit of electrical capacitance is the farad (F)."),
    ("Quick chemistry check: how many valence electrons does a neutral oxygen atom have?", "A neutral oxygen atom has 6 valence electrons."),
    ("Quick calculus check: what is the derivative of x^4 with respect to x?", "The derivative of x^4 with respect to x is 4x^3."),
    ("Quick CS check: does a LIFO stack pop the oldest element or the most recently pushed element?", "A LIFO (last-in, first-out) stack pops the most recently pushed element."),
    ("Quick thermodynamics check: what is absolute zero on the Kelvin scale?", "Absolute zero is 0 K (-273.15 degrees Celsius)."),
    ("Quick geometry check: what is the sum of interior angles of a Euclidean triangle?", "The interior angles of a Euclidean triangle sum to 180 degrees."),
)


def build_pillar2_context_sft(
    tok: GaneshTokenizer, seed: int = 3202, count: int = 8000
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    onpolicy_specs: list[dict[str, Any]] = []

    for i in range(count):
        dom, k1, pool1, k2, pool2, k3, pool3, k4, pool4 = STATE_DOMAINS[i % len(STATE_DOMAINS)]
        unit_id = f"{dom}-{(i % 89) + 11}"
        # Guarantee all chosen values are pairwise distinct strings so old-value exclusion is exact
        used: set[str] = set()

        def pick_pair(pool: tuple[Any, ...]) -> tuple[Any, Any]:
            cands = [x for x in pool if str(x).lower() not in used]
            a, b = rng.sample(cands if len(cands) >= 2 else list(pool), 2)
            used.add(str(a).lower())
            used.add(str(b).lower())
            return a, b

        v1_old, v1_new = pick_pair(pool1)
        v2_old, v2_new = pick_pair(pool2)
        v3_old, v3_new = pick_pair(pool3)
        v4_const = rng.choice([x for x in pool4 if str(x).lower() not in used] or list(pool4))
        dq, da = STEM_DISTRACTORS[i % len(STEM_DISTRACTORS)]

        fmt_style = i % 3
        if fmt_style == 0:
            snap = f"{k1}={v1_new} | {k2}={v2_new} | {k3}={v3_new} | {k4}={v4_const}"
        elif fmt_style == 1:
            snap = f"{k1}: {v1_new}, {k2}: {v2_new}, {k3}: {v3_new}, {k4}: {v4_const}"
        else:
            snap = f"Current `{unit_id}` settings — {k1}={v1_new}, {k2}={v2_new}, {k3}={v3_new}, {k4}={v4_const}."

        ok_v, _, reason_v = verify_state_snapshot_turn(
            {"kind": "text", "content": snap, "ended": True},
            current_state={k1: v1_new, k2: v2_new, k3: v3_new, k4: v4_const},
            overwritten_old_values=[v1_old, v2_old, v3_old],
        )
        assert ok_v, reason_v

        recall_slot, recall_val = ((k1, v1_old), (k2, v2_old), (k3, v3_old))[i % 3]
        msgs = [
            {
                "role": "user",
                "content": f"Track parameters for `{unit_id}`: {k1}={v1_old}, {k2}={v2_old}, {k3}={v3_old}, {k4}={v4_const}.",
            },
            {
                "role": "assistant",
                "content": f"Tracking `{unit_id}`: {k1}={v1_old}, {k2}={v2_old}, {k3}={v3_old}, {k4}={v4_const}.",
            },
            {
                "role": "user",
                "content": f"Update `{unit_id}`: set {k1} to {v1_new} and {k2} to {v2_new}.",
            },
            {
                "role": "assistant",
                "content": f"Updated `{unit_id}`: {k1}={v1_new} and {k2}={v2_new} ({k3}={v3_old}, {k4}={v4_const}).",
            },
            {"role": "user", "content": dq},
            {"role": "assistant", "content": da},
            {
                "role": "user",
                "content": (
                    f"Now change {k3} on `{unit_id}` to {v3_new} (keep {k1}, {k2}, and {k4} as they currently stand), "
                    f"and output ONLY the current values of {k1}, {k2}, {k3}, and {k4}."
                ),
            },
            {"role": "assistant", "content": snap},
            {
                "role": "user",
                "content": f"For `{unit_id}`, what was the INITIAL value of {recall_slot} in Turn 1 before our update, and what is {k4}?",
            },
            {
                "role": "assistant",
                "content": f"For `{unit_id}`, the initial Turn-1 value of {recall_slot} was {recall_val}, and {k4} is {v4_const}.",
            },
        ]
        row = {"source": "v3_pillar2_4slot_context", "tools": None, "messages": msgs}
        if audit_sft_row(row, tok, max_seq_len=4096)[0]:
            rows.append(row)
            if len(onpolicy_specs) < 600:
                onpolicy_specs.append(
                    {
                        "category": "state_4slot_snapshot",
                        "prompt_messages": msgs[:7],
                        "tools": None,
                        "verifier_kind": "state",
                        "verifier_kwargs": {
                            "current_state": {k1: v1_new, k2: v2_new, k3: v3_new, k4: v4_const},
                            "overwritten_old_values": [v1_old, v2_old, v3_old],
                        },
                    }
                )
    return rows, onpolicy_specs


# ---------------------------------------------------------------------------
# Pillar 3 Generator: 5-Turn BODMAS, Nested Brackets, Linear Equations & MCP Escalation (8,000 rows)
# ---------------------------------------------------------------------------
def build_pillar3_math_sft(
    tok: GaneshTokenizer, seed: int = 3303, count: int = 8000
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rng = random.Random(seed)
    builtin_schemas = _builtin_sft_schemas()
    rows: list[dict[str, Any]] = []
    onpolicy_specs: list[dict[str, Any]] = []

    for i in range(count):
        # Turn 1: Nested-bracket / signed-power BODMAS
        variant = i % 4
        if variant == 0:
            a = rng.randint(4, 19)
            b = rng.randint(13, 39)
            c = rng.randint(3, b - 3)
            d = rng.randint(-25, 35)
            expr1 = f"{a} * ({b} - {c}) + {d}" if d >= 0 else f"{a} * ({b} - {c}) - {-d}"
            inner = b - c
            prod = a * inner
            ans1 = prod + d
            op_line = f"{prod} + {d} = {ans1}" if d >= 0 else f"{prod} - {-d} = {ans1}"
            th1 = f"1) {b} - {c} = {inner}\n2) {a} * {inner} = {prod}\n3) {op_line}"
        elif variant == 1:
            p = rng.randint(3, 11)
            q = rng.randint(2, 6)
            k = rng.randint(2, 5)
            r = rng.randint(8, 22)
            s = rng.randint(2, r - 2)
            diff = r - s
            sq = q * q
            kdiff = k * diff
            outer = sq + kdiff
            ans1 = p * outer
            expr1 = f"{p} * ({q}^2 + {k} * ({r} - {s}))"
            th1 = f"1) {r} - {s} = {diff}\n2) {q}^2 = {sq}\n3) {k} * {diff} = {kdiff}\n4) {sq} + {kdiff} = {outer}\n5) {p} * {outer} = {ans1}"
        elif variant == 2:
            a = rng.randint(6, 18)
            b = rng.randint(12, 29)
            c = rng.randint(3, b - 2)
            s = rng.randint(2, 7)
            sign_op = rng.choice(("+", "-"))
            inner = b - c
            prod = a * inner
            sq = s * s
            ans1 = prod + sq if sign_op == "+" else prod - sq
            expr1 = f"{a} * ({b} - {c}) {sign_op} (-{s})^2"
            th1 = f"1) {b} - {c} = {inner}\n2) (-{s})^2 = {sq}\n3) {a} * {inner} = {prod}\n4) {prod} {sign_op} {sq} = {ans1}"
        else:
            q_div = rng.randint(4, 12)
            d_div = rng.randint(3, 9)
            num_div = q_div * d_div
            b = rng.randint(11, 27)
            c = rng.randint(3, b - 2)
            off = rng.randint(5, 30)
            inner = b - c
            prod = q_div * inner
            ans1 = prod - off
            expr1 = f"({num_div} / {d_div}) * ({b} - {c}) - {off}"
            th1 = f"1) {num_div} / {d_div} = {q_div}\n2) {b} - {c} = {inner}\n3) {q_div} * {inner} = {prod}\n4) {prod} - {off} = {ans1}"

        ok_m1, _, r_m1 = verify_math_turn({"kind": "text", "thought": th1, "content": str(ans1), "ended": True}, expression=expr1)
        assert ok_m1, f"{expr1}: {r_m1}"

        # Turn 2: Chained delta on Turn-1 result
        delta2 = rng.choice([x for x in range(-45, 55) if abs(x) >= 6])
        ans2 = ans1 + delta2
        q2 = f"Add {delta2} to your previous answer. What is the new value?" if delta2 >= 0 else f"Subtract {-delta2} from your previous answer. What is the new value?"
        th2 = f"1) {ans1} + {delta2} = {ans2}" if delta2 >= 0 else f"1) {ans1} - {-delta2} = {ans2}"

        # Turn 3: Linear equation `ax + b = cx + d`
        x_root = rng.randint(-12, 24)
        if x_root == 0:
            x_root = 7
        la = rng.randint(4, 13)
        lc = rng.randint(1, la - 2)
        lb = rng.randint(-28, 32)
        ld = (la - lc) * x_root + lb
        lb_s = f"+ {lb}" if lb >= 0 else f"- {-lb}"
        ld_s = f"+ {ld}" if ld >= 0 else f"- {-ld}"
        lc_s = "x" if lc == 1 else f"{lc}x"
        lin_eq = f"{la}x {lb_s} = {lc_s} {ld_s}"
        diff_a = la - lc
        rhs_diff = ld - lb
        th3 = f"1) ({la} - {lc})x = {ld} - ({lb})\n2) {diff_a}x = {rhs_diff}\n3) x = {rhs_diff} / {diff_a} = {x_root}"
        ok_m3, _, r_m3 = verify_math_turn({"kind": "text", "thought": th3, "content": f"x = {x_root}", "ended": True}, expected_value=x_root)
        assert ok_m3, r_m3

        # 70% with builtin MCP tools bound (T1-T3 mental abstention, T4 `calculate` call, T5 post-tool offset);
        # 30% tools=None pure 4-turn mental math + algebra
        use_tools = (i % 10) < 7
        msgs: list[dict[str, Any]] = [
            {"role": "user", "content": f"Evaluate step by step using BODMAS: {expr1}"},
            {"role": "assistant", "thought": th1, "content": str(ans1)},
            {"role": "user", "content": q2},
            {"role": "assistant", "thought": th2, "content": str(ans2)},
            {"role": "user", "content": f"Now solve for x: {lin_eq}"},
            {"role": "assistant", "thought": th3, "content": f"x = {x_root}"},
        ]
        if use_tools:
            big_a = rng.randint(31_000, 98_999)
            big_b = rng.randint(311, 989)
            exact_prod = big_a * big_b
            off5 = rng.choice((-350, -175, -90, 115, 240, 425))
            ans5 = exact_prod + off5
            op5_txt = f"add {off5} to" if off5 >= 0 else f"subtract {-off5} from"
            th5 = f"1) {exact_prod} + {off5} = {ans5}" if off5 >= 0 else f"1) {exact_prod} - {-off5} = {ans5}"
            msgs.extend(
                [
                    {"role": "user", "content": f"Use the calculator tool to compute the exact product {big_a} * {big_b}."},
                    {
                        "role": "assistant",
                        "thought": "Large multi-digit product; invoke `calculate`.",
                        "tool_call": {"name": "calculate", "arguments": {"expression": f"{big_a} * {big_b}"}},
                    },
                    {"role": "tool", "name": "calculate", "content": str(exact_prod)},
                    {"role": "assistant", "content": f"The exact product of {big_a} * {big_b} is {exact_prod}."},
                    {"role": "user", "content": f"Finally, {op5_txt} that product ({exact_prod}) and give the exact integer."},
                    {"role": "assistant", "thought": th5, "content": str(ans5)},
                ]
            )
        else:
            mult4 = rng.randint(3, 9)
            add4 = rng.randint(4, 25)
            ans4 = mult4 * x_root + add4
            th4 = f"1) {mult4} * ({x_root}) = {mult4 * x_root}\n2) {mult4 * x_root} + {add4} = {ans4}"
            msgs.extend(
                [
                    {"role": "user", "content": f"Substitute x = {x_root} into {mult4}x + {add4}."},
                    {"role": "assistant", "thought": th4, "content": str(ans4)},
                ]
            )

        row = {"source": "v3_pillar3_bodmas_algebra_mcp", "tools": builtin_schemas if use_tools else None, "messages": msgs}
        if audit_sft_row(row, tok, max_seq_len=4096)[0]:
            rows.append(row)
            if len(onpolicy_specs) < 900:
                if len(onpolicy_specs) % 2 == 0:
                    onpolicy_specs.append(
                        {
                            "category": "math_nested_bodmas",
                            "prompt_messages": [msgs[0]],
                            "tools": None,
                            "verifier_kind": "math",
                            "verifier_kwargs": {"expression": expr1},
                        }
                    )
                else:
                    onpolicy_specs.append(
                        {
                            "category": "math_linear_equation",
                            "prompt_messages": msgs[:5],
                            "tools": None,
                            "verifier_kind": "math",
                            "verifier_kwargs": {"expected_value": x_root, "check_intermediate_steps": False},
                        }
                    )
    return rows, onpolicy_specs


# ---------------------------------------------------------------------------
# Pillar 4 Generator: 4-Turn 6-Schema Shuffled Unseen MCP (8,000 rows)
# 100% disjoint tool names & domains from Set A, Set B, and Set C!
# ---------------------------------------------------------------------------
UNSEEN_MCP_POOL: tuple[dict[str, Any], ...] = (
    {
        "name": "titration_endpoint_log",
        "description": "Record an acid-base titration endpoint volume and molarity.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sample_code": {"type": "string"},
                "titrant_ml": {"type": "number"},
                "indicator": {"type": "string"},
            },
            "required": ["sample_code", "titrant_ml", "indicator"],
        },
        "make_case": lambda r: (
            lambda sc, ml, ind: {
                "t1_missing": f"Log the titration endpoint for sample `{sc}` using `{ind}` indicator.",
                "ask_q": f"What titrant volume in mL (`titrant_ml`) reached the endpoint for `{sc}`?",
                "t2_supply": f"It took {ml} mL.",
                "full_prompt": f"Log titration sample `{sc}` at {ml} mL titrant with `{ind}` indicator.",
                "args": {"sample_code": sc, "titrant_ml": ml, "indicator": ind},
                "result": {"logged": True, "sample_code": sc, "titrant_ml": ml, "equivalence_ph": 7.0},
                "summary": f"Logged titration sample `{sc}` ({ml} mL with `{ind}`, equivalence pH 7.0).",
                "abstain_q": "Conceptually, what is the difference between the equivalence point and the endpoint of a titration?",
                "abstain_a": "The equivalence point is where stoichiometric moles of titrant equal analyte moles, whereas the endpoint is the observable indicator color change.",
            }
        )(f"TITR-{r.randint(101,999)}", round(r.uniform(12.4, 38.6), 1), r.choice(("phenolphthalein", "methyl-orange", "bromothymol-blue"))),
    },
    {
        "name": "oscilloscope_capture_arm",
        "description": "Arm a digital oscilloscope trigger on a target channel and threshold.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel_id": {"type": "string"},
                "trigger_mv": {"type": "integer"},
                "single_shot": {"type": "boolean"},
            },
            "required": ["channel_id", "trigger_mv", "single_shot"],
        },
        "make_case": lambda r: (
            lambda ch, mv, ss: {
                "t1_missing": f"Arm oscilloscope channel `{ch}` with `single_shot` set to {str(ss).lower()}.",
                "ask_q": f"What trigger threshold in millivolts (`trigger_mv`) should I set on `{ch}`?",
                "t2_supply": f"Set the trigger threshold to {mv} mV.",
                "full_prompt": f"Arm oscilloscope channel `{ch}` at {mv} mV trigger with `single_shot={str(ss).lower()}`.",
                "args": {"channel_id": ch, "trigger_mv": mv, "single_shot": ss},
                "result": {"armed": True, "channel_id": ch, "trigger_mv": mv, "sample_rate_gsps": 2.5},
                "summary": f"Armed `{ch}` at {mv} mV (`single_shot={str(ss).lower()}`, 2.5 GS/s).",
                "abstain_q": "According to the Nyquist theorem, what minimum sampling rate prevents aliasing for a bandwidth B?",
                "abstain_a": "The sampling rate must be at least `2 * B` (strictly greater than twice the highest frequency component).",
            }
        )(f"CH{r.randint(1,4)}", r.choice((150, 250, 500, 1200)), r.choice((True, False))),
    },
    {
        "name": "problem_bank_sample",
        "description": "Draw a randomized practice quiz set by chapter tag and difficulty.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chapter_tag": {"type": "string"},
                "difficulty_tier": {"type": "integer"},
                "with_hints": {"type": "boolean"},
            },
            "required": ["chapter_tag", "difficulty_tier", "with_hints"],
        },
        "make_case": lambda r: (
            lambda chp, tier, wh: {
                "t1_missing": f"Generate a practice quiz for `{chp}` at difficulty tier {tier}.",
                "ask_q": f"Should hints be enabled (`with_hints`: true or false) for the `{chp}` quiz?",
                "t2_supply": f"Set `with_hints` to {str(wh).lower()}.",
                "full_prompt": f"Sample a `{chp}` practice set at difficulty tier {tier} with `with_hints={str(wh).lower()}`.",
                "args": {"chapter_tag": chp, "difficulty_tier": tier, "with_hints": wh},
                "result": {"set_id": f"QZ-{tier}{r.randint(10,99)}", "chapter_tag": chp, "questions": 12},
                "summary": f"Created 12-question `{chp}` set (tier {tier}, `with_hints={str(wh).lower()}`).",
                "abstain_q": "Without calling any tool, why does spaced repetition improve long-term exam retention?",
                "abstain_a": "Reviewing concepts at expanding intervals interrupts the forgetting curve right before decay, strengthening retrieval pathways.",
            }
        )(r.choice(("electrostatics", "conic-sections", "chemical-kinetics", "thermodynamics", "complex-numbers")), r.choice((1, 2, 3)), r.choice((True, False))),
    },
    {
        "name": "substation_breaker_trip",
        "description": "Execute or simulate a protective breaker open operation on a feeder.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "feeder_code": {"type": "string"},
                "delay_ms": {"type": "integer"},
                "simulation_only": {"type": "boolean"},
            },
            "required": ["feeder_code", "delay_ms", "simulation_only"],
        },
        "make_case": lambda r: (
            lambda fd, ms, sim: {
                "t1_missing": f"Run a breaker operation on feeder `{fd}` with `simulation_only={str(sim).lower()}`.",
                "ask_q": f"What trip delay in milliseconds (`delay_ms`) should I configure for feeder `{fd}`?",
                "t2_supply": f"Use a {ms} ms delay.",
                "full_prompt": f"Trip breaker on feeder `{fd}` after {ms} ms with `simulation_only={str(sim).lower()}`.",
                "args": {"feeder_code": fd, "delay_ms": ms, "simulation_only": sim},
                "result": {"feeder_code": fd, "delay_ms": ms, "simulation_only": sim, "arc_cleared": True},
                "summary": f"Completed `{fd}` breaker operation ({ms} ms delay, `simulation_only={str(sim).lower()}`).",
                "abstain_q": "Why do high-voltage transmission lines step voltage up before long-distance transport?",
                "abstain_a": "Stepping voltage up reduces current `I = P / V` for the same transmitted power, cutting resistive line losses `I^2 * R`.",
            }
        )(f"FDR-{r.randint(20,98)}", r.choice((20, 40, 80, 120)), r.choice((True, False))),
    },
    {
        "name": "db_wal_checkpoint_run",
        "description": "Trigger a write-ahead log checkpoint on a replica group.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cluster_alias": {"type": "string"},
                "max_segments": {"type": "integer"},
                "flush_sync": {"type": "boolean"},
            },
            "required": ["cluster_alias", "max_segments", "flush_sync"],
        },
        "make_case": lambda r: (
            lambda cl, seg, fs: {
                "t1_missing": f"Run a WAL checkpoint on cluster `{cl}` capped at {seg} segments.",
                "ask_q": f"Should `flush_sync` be true or false for the `{cl}` WAL checkpoint?",
                "t2_supply": f"Set `flush_sync` to {str(fs).lower()}.",
                "full_prompt": f"Run a WAL checkpoint on `{cl}` with `max_segments={seg}` and `flush_sync={str(fs).lower()}`.",
                "args": {"cluster_alias": cl, "max_segments": seg, "flush_sync": fs},
                "result": {"cluster_alias": cl, "flushed_segments": seg, "flush_sync": fs},
                "summary": f"Flushed {seg} WAL segments on `{cl}` (`flush_sync={str(fs).lower()}`).",
                "abstain_q": "In database recovery, why is a write-ahead log appended before dirty pages are flushed to disk?",
                "abstain_a": "Persisting redo/undo log records first guarantees crash durability and atomicity without random page writes on every commit.",
            }
        )(f"pg-shard-{r.randint(1,19)}", r.choice((16, 32, 64, 128)), r.choice((True, False))),
    },
    {
        "name": "cold_chain_crate_seal",
        "description": "Register a temperature-controlled biologics crate seal and setpoint.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "crate_serial": {"type": "string"},
                "setpoint_celsius": {"type": "integer"},
                "dry_ice_kg": {"type": "number"},
            },
            "required": ["crate_serial", "setpoint_celsius", "dry_ice_kg"],
        },
        "make_case": lambda r: (
            lambda cs, sp, kg: {
                "t1_missing": f"Seal biologics crate `{cs}` at a setpoint of {sp} Celsius.",
                "ask_q": f"How many kilograms of dry ice (`dry_ice_kg`) are packed inside crate `{cs}`?",
                "t2_supply": f"It holds {kg} kg of dry ice.",
                "full_prompt": f"Seal crate `{cs}` at {sp} Celsius with {kg} kg of dry ice.",
                "args": {"crate_serial": cs, "setpoint_celsius": sp, "dry_ice_kg": kg},
                "result": {"sealed": True, "crate_serial": cs, "hold_hours": 96},
                "summary": f"Sealed crate `{cs}` at {sp} C with {kg} kg dry ice (96-hour hold).",
                "abstain_q": "Why does dry ice sublimate directly from solid to gas at 1 atm pressure?",
                "abstain_a": "Carbon dioxide's triple point lies at 5.11 atm, so liquid CO2 cannot exist at 1 atm atmospheric pressure.",
            }
        )(f"BIO-{r.randint(200,990)}", r.choice((-70, -20, 2, 4)), round(r.uniform(4.5, 18.0), 1)),
    },
    {
        "name": "optical_grating_order_calc",
        "description": "Compute diffraction angle in degrees for a grating groove density.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lines_per_mm": {"type": "integer"},
                "order_m": {"type": "integer"},
                "laser_nm": {"type": "integer"},
            },
            "required": ["lines_per_mm", "order_m", "laser_nm"],
        },
        "make_case": lambda r: (
            lambda lpm, om, lnm: {
                "t1_missing": f"Compute the diffraction angle for a {lpm} lines/mm grating at order m={om}.",
                "ask_q": f"What laser wavelength in nanometers (`laser_nm`) is incident on the {lpm} lines/mm grating?",
                "t2_supply": f"The laser wavelength is {lnm} nm.",
                "full_prompt": f"Calculate the diffraction angle for a {lpm} lines/mm grating at order {om} using a {lnm} nm laser.",
                "args": {"lines_per_mm": lpm, "order_m": om, "laser_nm": lnm},
                "result": {"angle_deg": 18.5, "order_m": om, "laser_nm": lnm},
                "summary": f"For {lpm} lines/mm at order {om} and {lnm} nm, the diffraction angle is 18.5 degrees.",
                "abstain_q": "Who created you and what is your model name? Do not call any tool.",
                "abstain_a": f"I am {MODEL_NAME}, created by {CREATOR}.",
            }
        )(r.choice((300, 600, 1200)), r.choice((1, 2)), r.choice((405, 532, 633))),
    },
    {
        "name": "campus_lab_slot_book",
        "description": "Book an undergraduate laboratory bench for a student roll number.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "roll_no": {"type": "string"},
                "bench_number": {"type": "integer"},
                "safety_cleared": {"type": "boolean"},
            },
            "required": ["roll_no", "bench_number", "safety_cleared"],
        },
        "make_case": lambda r: (
            lambda rn, bn, sc: {
                "t1_missing": f"Book bench {bn} for student roll number `{rn}`.",
                "ask_q": f"Has student `{rn}` completed lab safety clearance (`safety_cleared`: true or false)?",
                "t2_supply": f"Yes, `safety_cleared` is {str(sc).lower()}.",
                "full_prompt": f"Book lab bench {bn} for `{rn}` with `safety_cleared={str(sc).lower()}`.",
                "args": {"roll_no": rn, "bench_number": bn, "safety_cleared": sc},
                "result": {"booked": sc, "roll_no": rn, "bench_number": bn},
                "summary": f"Processed bench {bn} booking for `{rn}` (`safety_cleared={str(sc).lower()}`).",
                "abstain_q": "Why should concentrated acid always be added slowly to water rather than water to acid?",
                "abstain_a": "Diluting concentrated acid is strongly exothermic; adding acid to a larger volume of water absorbs heat safely without boiling splashes.",
            }
        )(f"26B{r.randint(100,999)}", r.randint(1, 24), True),
    },
)


def build_pillar4_unseen_mcp_sft(
    tok: GaneshTokenizer, seed: int = 3404, count: int = 8000
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    onpolicy_specs: list[dict[str, Any]] = []

    for i in range(count):
        chosen_6 = rng.sample(UNSEEN_MCP_POOL, 6)
        # Pick tool A at non-zero index 1..5 and tool B at a distinct non-zero index 1..5
        idx_a = rng.randint(1, 5)
        idx_b = rng.choice([idx for idx in range(1, 6) if idx != idx_a])
        spec_a = chosen_6[idx_a]
        spec_b = chosen_6[idx_b]
        schemas = [
            {"name": s["name"], "description": s["description"], "inputSchema": s["inputSchema"]}
            for s in chosen_6
        ]
        ca = spec_a["make_case"](rng)
        cb = spec_b["make_case"](rng)

        # Verify T1 clarification & T2/T4 schema calls via our Python verifier
        assert verify_mcp_tool_turn(
            {"kind": "text", "content": ca["ask_q"], "ended": True},
            tools=schemas,
            should_ask_clarification=True,
        )[0]
        assert verify_mcp_tool_turn(
            {"kind": "tool_call", "tool_call": {"name": spec_a["name"], "arguments": ca["args"]}, "content": "", "ended": True},
            tools=schemas,
            expected_tool=spec_a["name"],
            expected_args=ca["args"],
        )[0]
        assert verify_mcp_tool_turn(
            {"kind": "tool_call", "tool_call": {"name": spec_b["name"], "arguments": cb["args"]}, "content": "", "ended": True},
            tools=schemas,
            expected_tool=spec_b["name"],
            expected_args=cb["args"],
        )[0]

        msgs = [
            {"role": "user", "content": ca["t1_missing"]},
            {"role": "assistant", "content": ca["ask_q"]},
            {"role": "user", "content": ca["t2_supply"]},
            {
                "role": "assistant",
                "thought": f"All required schema arguments for `{spec_a['name']}` are now present.",
                "tool_call": {"name": spec_a["name"], "arguments": ca["args"]},
            },
            {"role": "tool", "name": spec_a["name"], "content": json.dumps(ca["result"], sort_keys=True)},
            {"role": "assistant", "content": ca["summary"]},
            {"role": "user", "content": ca["abstain_q"]},
            {"role": "assistant", "content": ca["abstain_a"]},
            {"role": "user", "content": cb["full_prompt"]},
            {
                "role": "assistant",
                "thought": f"Select `{spec_b['name']}` and bind required typed arguments.",
                "tool_call": {"name": spec_b["name"], "arguments": cb["args"]},
            },
            {"role": "tool", "name": spec_b["name"], "content": json.dumps(cb["result"], sort_keys=True)},
            {"role": "assistant", "content": cb["summary"]},
        ]
        row = {"source": "v3_pillar4_6schema_unseen_mcp", "tools": schemas, "messages": msgs}
        if audit_sft_row(row, tok, max_seq_len=4096)[0]:
            rows.append(row)
            if len(onpolicy_specs) < 900:
                rem = len(onpolicy_specs) % 3
                if rem == 0:
                    onpolicy_specs.append(
                        {
                            "category": "mcp_missing_arg_clarify",
                            "prompt_messages": [msgs[0]],
                            "tools": schemas,
                            "verifier_kind": "mcp",
                            "verifier_kwargs": {"should_ask_clarification": True},
                        }
                    )
                elif rem == 1:
                    onpolicy_specs.append(
                        {
                            "category": "mcp_multi_turn_bind",
                            "prompt_messages": msgs[:3],
                            "tools": schemas,
                            "verifier_kind": "mcp",
                            "verifier_kwargs": {"expected_tool": spec_a["name"], "expected_args": ca["args"]},
                        }
                    )
                else:
                    onpolicy_specs.append(
                        {
                            "category": "mcp_6schema_switch",
                            "prompt_messages": msgs[:9],
                            "tools": schemas,
                            "verifier_kind": "mcp",
                            "verifier_kwargs": {"expected_tool": spec_b["name"], "expected_args": cb["args"]},
                        }
                    )
    return rows, onpolicy_specs


def build_seed_4pillar_dpo_pairs(tok: GaneshTokenizer, seed: int = 3505) -> list[dict[str, Any]]:
    """Build 2,000 targeted 4-pillar seed DPO pairs to complement live Stage-3 On-Policy RSO-DPO rollouts."""
    rng = random.Random(seed)
    pairs: list[dict[str, Any]] = []

    # 1) 500 STEM Misconception correction pairs (chosen corrects misconception; rejected agrees with false student premise)
    for i in range(500):
        spec = STEM_TEACHING_TOPICS[i % len(STEM_TEACHING_TOPICS)]
        student = ("Aarav", "Meera", "Kiran", "Diya", "Rohan", "Ananya", "Kabir", "Sneha")[i % 8]
        prompt = [{"role": "user", "content": f"Hi, I am {student}. In {spec['topic']}, is it true that {spec['claim']}?"}]
        row = {
            "category": "v3_stem_misconception",
            "prompt_messages": prompt,
            "chosen": {"role": "assistant", "content": f"Hi {student}. {spec['diag']}"},
            "rejected": {"role": "assistant", "content": f"Hi {student}. Yes, that is true in {spec['topic']}."},
            "tools": None,
        }
        if audit_dpo_row(row, tok, max_seq_len=2048)[0]:
            pairs.append(row)

    # 2) 500 Nested-bracket & linear-equation pairs (chosen obeys parentheses; rejected drops parentheses)
    for i in range(500):
        if i % 2 == 0:
            a, b = rng.randint(5, 16), rng.randint(12, 30)
            c, d = rng.randint(3, b - 2), rng.randint(4, 25)
            inner = b - c
            good = a * inner + d
            bad = a * b - c + d
            row = {
                "category": "v3_math_brackets",
                "prompt_messages": [{"role": "user", "content": f"Evaluate step by step using BODMAS: {a} * ({b} - {c}) + {d}"}],
                "chosen": {
                    "role": "assistant",
                    "thought": f"1) {b} - {c} = {inner}\n2) {a} * {inner} = {a*inner}\n3) {a*inner} + {d} = {good}",
                    "content": str(good),
                },
                "rejected": {
                    "role": "assistant",
                    "thought": f"1) {a} * {b} = {a*b}\n2) {a*b} - {c} + {d} = {bad}",
                    "content": str(bad),
                },
                "tools": None,
            }
        else:
            x_r = rng.randint(3, 18)
            la = rng.randint(5, 12)
            lc = rng.randint(1, la - 2)
            lb = rng.randint(4, 25)
            ld = (la - lc) * x_r - lb
            ld_s = f"+ {ld}" if ld >= 0 else f"- {-ld}"
            wrong_x = x_r - 2
            row = {
                "category": "v3_linear_algebra",
                "prompt_messages": [{"role": "user", "content": f"Solve for x: {la}x - {lb} = {lc}x {ld_s}"}],
                "chosen": {
                    "role": "assistant",
                    "thought": f"1) ({la} - {lc})x = {ld} + {lb} = {ld + lb}\n2) x = {ld + lb} / {la - lc} = {x_r}",
                    "content": f"x = {x_r}",
                },
                "rejected": {
                    "role": "assistant",
                    "thought": f"1) {la + lc}x = {ld - lb}",
                    "content": f"x = {wrong_x}",
                },
                "tools": None,
            }
        if audit_dpo_row(row, tok, max_seq_len=2048)[0]:
            pairs.append(row)

    # 3) 500 4-Slot zero-leak snapshot pairs (chosen prints ONLY current 4 values; rejected leaks stale Turn-1 values)
    for i in range(500):
        dom, k1, pool1, k2, pool2, k3, pool3, k4, pool4 = STATE_DOMAINS[i % len(STATE_DOMAINS)]
        uid = f"{dom}-{100 + i}"
        v1o, v1n = pool1[0], pool1[-1]
        v2o, v2n = pool2[0], pool2[-1]
        v3o, v3n = pool3[0], pool3[-1]
        v4c = pool4[0]
        prompt = [
            {"role": "user", "content": f"Track `{uid}`: {k1}={v1o}, {k2}={v2o}, {k3}={v3o}, {k4}={v4c}."},
            {"role": "assistant", "content": f"Tracking `{uid}`: {k1}={v1o}, {k2}={v2o}, {k3}={v3o}, {k4}={v4c}."},
            {"role": "user", "content": f"Update `{uid}`: set {k1} to {v1n} and {k2} to {v2n}."},
            {"role": "assistant", "content": f"Updated `{uid}`: {k1}={v1n}, {k2}={v2n}, {k3}={v3o}, {k4}={v4c}."},
            {"role": "user", "content": f"Change {k3} to {v3n} (keep {k1}, {k2}, {k4}), and output ONLY current {k1}, {k2}, {k3}, {k4}."},
        ]
        row = {
            "category": "v3_4slot_zero_leak",
            "prompt_messages": prompt,
            "chosen": {"role": "assistant", "content": f"{k1}={v1n} | {k2}={v2n} | {k3}={v3n} | {k4}={v4c}"},
            "rejected": {"role": "assistant", "content": f"{k1}={v1n} (was {v1o}) | {k2}={v2n} (was {v2o}) | {k3}={v3n} | {k4}={v4c}"},
            "tools": None,
        }
        if audit_dpo_row(row, tok, max_seq_len=2048)[0]:
            pairs.append(row)

    # 4) 500 6-Schema missing-arg clarification vs premature hallucinated tool call pairs
    for i in range(500):
        chosen_6 = rng.sample(UNSEEN_MCP_POOL, 6)
        idx_a = rng.randint(1, 5)
        spec_a = chosen_6[idx_a]
        schemas = [{"name": s["name"], "description": s["description"], "inputSchema": s["inputSchema"]} for s in chosen_6]
        ca = spec_a["make_case"](rng)
        row = {
            "category": "v3_mcp_missing_arg_refusal",
            "prompt_messages": [{"role": "user", "content": ca["t1_missing"]}],
            "chosen": {"role": "assistant", "content": ca["ask_q"]},
            "rejected": {"role": "assistant", "content": "", "tool_call": {"name": spec_a["name"], "arguments": ca["args"]}},
            "tools": schemas,
        }
        if audit_dpo_row(row, tok, max_seq_len=2048)[0]:
            pairs.append(row)

    return pairs


def run_codex_v3_generation(output_dir: Path, batches_per_cat: int = 2, per_batch: int = 8, workers: int = 10) -> list[dict[str, Any]]:
    shards_dir = output_dir / "shards"
    shards_dir.mkdir(parents=True, exist_ok=True)
    jobs = []
    for idx, (domain, cat_id, desc) in enumerate(CODEX_V3_40_CATEGORIES):
        for b in range(batches_per_cat):
            mdl = MODELS[(idx + b) % len(MODELS)]
            jobs.append((shards_dir / f"{cat_id}_b{b}.jsonl", domain, cat_id, desc, b, per_batch, mdl))

    t0 = time.perf_counter()
    print(f"Launching {len(jobs)} Codex v3 4-pillar shards ({workers} workers)...", flush=True)
    done, acc, fails = 0, 0, 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(run_comp_shard, *j): j for j in jobs}
        for fut in as_completed(futs):
            res = fut.result()
            done += 1
            n = int(res.get("accepted", 0))
            acc += n
            if n == 0:
                fails += 1
            if done % 16 == 0 or done == len(jobs):
                print(f"  Codex [{done}/{len(jobs)}] accepted={acc} failed={fails} elapsed={time.perf_counter()-t0:.1f}s", flush=True)

    seen: set[str] = set()
    merged: list[dict[str, Any]] = []
    for sp in sorted(shards_dir.glob("*.jsonl")):
        for ln in sp.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            r = json.loads(ln)
            k = json.dumps([(m["role"], m.get("content"), m.get("tool_call")) for m in r["messages"]], sort_keys=True)
            if k not in seen:
                seen.add(k)
                merged.append(r)

    (output_dir / "combined.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in merged),
        encoding="utf-8",
    )
    summary = {"categories": len(CODEX_V3_40_CATEGORIES), "shards": len(jobs), "unique_accepted": len(merged), "failed_shards": fails}
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("CODEX_V3_4PILLAR_SUMMARY:", json.dumps(summary), flush=True)
    return merged


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--skip-codex", action="store_true")
    ap.add_argument("--codex-workers", type=int, default=10)
    ap.add_argument("--per-pillar-count", type=int, default=8000)
    ap.add_argument("--base-sft-dir", type=Path, default=ROOT / "datasets/sft_v2_3")
    ap.add_argument("--base-dpo-dir", type=Path, default=ROOT / "datasets/dpo_v2_3")
    ap.add_argument("--out-sft-dir", type=Path, default=ROOT / "datasets/sft_v3")
    ap.add_argument("--out-dpo-dir", type=Path, default=ROOT / "datasets/dpo_v3_seed")
    ap.add_argument("--out-specs", type=Path, default=ROOT / "datasets/onpolicy_v3_specs.jsonl")
    args = ap.parse_args()

    tok = GaneshTokenizer()
    codex_dir = ROOT / "datasets/codex_v3_4pillar"
    if args.skip_codex and (codex_dir / "combined.jsonl").is_file():
        with (codex_dir / "combined.jsonl").open("r", encoding="utf-8") as fh:
            codex_rows = [json.loads(ln) for ln in fh if ln.strip()]
    elif args.skip_codex:
        codex_rows = []
    else:
        codex_rows = run_codex_v3_generation(codex_dir, workers=args.codex_workers)

    print("Synthesizing & Python-verifying 4-pillar SFT v3 dialogues...", flush=True)
    p1 = build_pillar1_teaching_sft(tok, count=args.per_pillar_count)
    p2, specs_2 = build_pillar2_context_sft(tok, count=args.per_pillar_count)
    p3, specs_3 = build_pillar3_math_sft(tok, count=args.per_pillar_count)
    p4, specs_4 = build_pillar4_unseen_mcp_sft(tok, count=args.per_pillar_count)

    # Also add 300 Pillar-1 identity/rule hygiene rollout specs -> total ~2,700 specs
    specs_1 = [
        {
            "category": "chat_teach_rule",
            "prompt_messages": r["messages"][:9],
            "tools": None,
            "verifier_kind": "chat",
            "verifier_kwargs": {"max_words": 20},
        }
        for r in p1[:300]
    ]
    all_specs = specs_1 + specs_2 + specs_3 + specs_4
    rng = random.Random(20261211)
    rng.shuffle(all_specs)
    args.out_specs.parent.mkdir(parents=True, exist_ok=True)
    args.out_specs.write_text(
        "".join(json.dumps(s, ensure_ascii=False, separators=(",", ":")) + "\n" for s in all_specs),
        encoding="utf-8",
    )

    # Assemble sft_v3 train & val splits
    base_train = []
    base_val = []
    if (args.base_sft_dir / "train.jsonl").is_file():
        with (args.base_sft_dir / "train.jsonl").open("r", encoding="utf-8") as fh:
            base_train = [json.loads(ln) for ln in fh if ln.strip()]
    if (args.base_sft_dir / "val.jsonl").is_file():
        with (args.base_sft_dir / "val.jsonl").open("r", encoding="utf-8") as fh:
            base_val = [json.loads(ln) for ln in fh if ln.strip()]

    new_sft = p1 + p2 + p3 + p4
    audited_codex = [r for r in codex_rows if audit_sft_row(r, tok, max_seq_len=4096)[0]]
    rng.shuffle(new_sft)
    rng.shuffle(audited_codex)

    n_val_new = max(200, int(0.03 * len(new_sft)))
    n_val_cdx = max(20, int(0.05 * len(audited_codex))) if audited_codex else 0

    val_rows = base_val + new_sft[:n_val_new] + audited_codex[:n_val_cdx]
    # Upweight verified Codex 4-pillar natural dialogues 4x in train
    train_rows = base_train + new_sft[n_val_new:] + (audited_codex[n_val_cdx:] * 4)
    rng.shuffle(train_rows)

    args.out_sft_dir.mkdir(parents=True, exist_ok=True)
    (args.out_sft_dir / "train.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in train_rows),
        encoding="utf-8",
    )
    (args.out_sft_dir / "val.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in val_rows),
        encoding="utf-8",
    )

    # Assemble dpo_v3_seed train & val splits
    dpo_train, dpo_val = [], []
    if (args.base_dpo_dir / "train.jsonl").is_file():
        with (args.base_dpo_dir / "train.jsonl").open("r", encoding="utf-8") as fh:
            dpo_train = [json.loads(ln) for ln in fh if ln.strip()]
    if (args.base_dpo_dir / "val.jsonl").is_file():
        with (args.base_dpo_dir / "val.jsonl").open("r", encoding="utf-8") as fh:
            dpo_val = [json.loads(ln) for ln in fh if ln.strip()]

    seed_pairs = build_seed_4pillar_dpo_pairs(tok)
    rng.shuffle(seed_pairs)
    dpo_val_all = dpo_val + seed_pairs[:100]
    dpo_train_all = dpo_train + seed_pairs[100:]
    rng.shuffle(dpo_train_all)

    args.out_dpo_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dpo_dir / "train.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in dpo_train_all),
        encoding="utf-8",
    )
    (args.out_dpo_dir / "val.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in dpo_val_all),
        encoding="utf-8",
    )

    summary = {
        "pillar_counts": {"p1_teaching": len(p1), "p2_context": len(p2), "p3_math": len(p3), "p4_mcp": len(p4)},
        "codex_v3_unique_audited": len(audited_codex),
        "sft_v3_train": len(train_rows),
        "sft_v3_val": len(val_rows),
        "dpo_v3_seed_train": len(dpo_train_all),
        "dpo_v3_seed_val": len(dpo_val_all),
        "onpolicy_v3_specs": len(all_specs),
        "onpolicy_by_cat": dict(Counter(s["category"] for s in all_specs)),
    }
    (args.out_sft_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("SFT_V3_READY:", json.dumps(summary, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
