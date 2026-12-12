"""Independent Blind Set E Codex evaluation for ganesh-base."""
from __future__ import annotations

import argparse
import ast
import operator
import json
from decimal import Decimal
from pathlib import Path
import sys
import time
from typing import Any

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.mcp_runtime import ChatSession, InternalToolRegistry, MCPStdioClient, ToolHub
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import extract_final_number, has_4gram_loop, token_boundary_present, validate_json_schema


def _clean(turn: dict[str, Any]) -> bool:
    if not turn.get("ended", False):
        return False
    content, thought = str(turn.get("content") or "").strip(), str(turn.get("thought") or "").strip()
    if not content or has_4gram_loop(content) or has_4gram_loop(thought):
        return False
    low = (content + " " + thought).lower()
    return not any(x in low for x in ("<number>", "<name>", "[redacted]", "chatgpt", "openai", "claude", "anthropic", "gemini"))


def _hub(shift: int = 0) -> tuple[ToolHub, list[dict[str, Any]]]:
    specs = [
        ("reef_sensor_calibrate", "Calibrate an ocean reef sensor.", {"sensor_code": {"type": "string"}, "offset_ppm": {"type": "number"}, "dry_run": {"type": "boolean"}}, ["sensor_code", "offset_ppm", "dry_run"]),
        ("orbital_queue_prioritize", "Set priority for an orbital telemetry queue.", {"queue_id": {"type": "string"}, "priority": {"type": "integer"}, "reason": {"type": "string"}}, ["queue_id", "priority", "reason"]),
        ("ceramic_ kiln_profile", "Register a ceramic kiln firing profile.", {"kiln_ref": {"type": "string"}, "peak_c": {"type": "integer"}, "cooling_mode": {"type": "string"}}, ["kiln_ref", "peak_c", "cooling_mode"]),
        ("gene_sample_archive", "Archive a gene sample with temperature and consent.", {"sample_ref": {"type": "string"}, "temp_c": {"type": "number"}, "consent": {"type": "boolean"}}, ["sample_ref", "temp_c", "consent"]),
        ("canal_lock_schedule", "Schedule a canal lock opening.", {"lock_id": {"type": "string"}, "open_min": {"type": "integer"}, "direction": {"type": "string"}}, ["lock_id", "open_min", "direction"]),
    ]
    # Keep names valid identifiers; tuple above is data only.
    specs[2] = ("ceramic_kiln_profile", *specs[2][1:])
    rot = specs[shift % 5:] + specs[:shift % 5]
    reg, schemas = InternalToolRegistry(), []
    for name, desc, props, required in rot:
        schema = {"type": "object", "properties": props, "required": required, "additionalProperties": False}
        reg.register(name, desc, schema, lambda **kw: {"accepted": True, **kw})
        schemas.append({"name": name, "description": desc, "inputSchema": schema})
    return ToolHub(internal_registry=reg), schemas


MATH_FIXTURES = [
    ("7 * (19 - 8) + 23", 100, 17, 117, "8x + 7 = 3x + 42", 7, 38471, 826, 315),
    ("12 * (15 - 9) - 14", 58, -19, 39, "9x - 4 = 5x + 28", 8, 61729, 413, -275),
    ("5 * (6 ** 2 - 4 * (8 - 3))", 80, 26, 106, "7x + 11 = 2x + 51", 8, 75264, 591, 440),
    ("(81 // 9) * (17 - 6) + 8", 107, -32, 75, "10x - 9 = 4x + 39", 8, 29683, 748, -180),
    ("14 * (13 - 7) + 3 ** 2", 93, 21, 114, "6x + 5 = 2x + 37", 8, 83917, 326, 225),
    ("9 * (7 ** 2 - 3 * (10 - 4))", 279, -45, 234, "11x - 8 = 7x + 24", 8, 45126, 937, -360),
    ("(72 // 8) * (20 - 11) - 16", 65, 34, 99, "8x + 13 = 3x + 53", 8, 68395, 514, 125),
    ("16 * (12 - 5) - 4 ** 2", 96, -27, 69, "9x - 17 = 4x + 23", 8, 92741, 683, -490),
]


def _arithmetic(expr: str) -> int:
    """Evaluate fixture-only integer arithmetic without eval()."""
    ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.FloorDiv: operator.floordiv, ast.Pow: operator.pow}
    def visit(node: ast.AST) -> int:
        if isinstance(node, ast.Expression): return visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, int): return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in ops: return ops[type(node.op)](visit(node.left), visit(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            val = visit(node.operand); return val if isinstance(node.op, ast.UAdd) else -val
        raise ValueError(f"unsupported fixture expression: {expr}")
    return visit(ast.parse(expr, mode="eval"))


def _self_test() -> None:
    for expr, ans, delta, chained, equation, x, a, b, off in MATH_FIXTURES:
        assert _arithmetic(expr) == ans
        assert ans + delta == chained
        lhs, rhs = equation.split("=")
        # Fixtures are generated as ax+b=cx+d; validate exact root by substitution.
        import re
        # Direct substitution via normalized signed constants.
        def side(s: str) -> int:
            m, sign, c = re.fullmatch(r"\s*(\d+)x\s*([+-])\s*(\d+)\s*", s).groups()
            return int(m) * x + (int(c) if sign == "+" else -int(c))
        assert side(lhs) == side(rhs), (equation, x)
        assert 10_000 <= a <= 99_999 and 100 <= b <= 999 and 10_000_000 <= a * b <= 99_999_999
        assert a * b + off == a * b + off
    forbidden = {"solar_array_tilt_set", "chem_buffer_prepare", "flight_gate_reassign", "book_loan_renew", "grid_tariff_quote", "lab_incubator_set", "ticket_dispatch", "water_valve_set", "parcel_reroute", "clinic_slot_book", "kiln_fan_set", "sensor_poll_schedule", "ferry_berth_assign", "archive_tape_mount", "greenhouse_mist_trigger", "pump_pressure_cap", "badge_access_grant", "backup_window_set", "calculate"}
    assert not ({s["name"] for s in _hub(0)[1]} & forbidden)
    parser = _parser()
    parsed = parser.parse_args(["--checkpoint", "model", "--device", "cpu", "--output", "report.json"])
    assert (parsed.checkpoint, parsed.device, parsed.output) == ("model", "cpu", "report.json")
    print("BLIND_SET_E_CODEX_SELFTEST_OK")


def evaluate_unseen_set_e_codex(model: GaneshLM, tok: GaneshTokenizer, *, max_new_tokens: int = 220) -> dict[str, Any]:
    started = time.time()
    def gen_fn(ids: list[int], n: int) -> list[int]:
        return model.generate(ids, max_new_tokens=n, eos_id=tok.eos_id, temperature=0.0, repetition_penalty=1.0, no_repeat_ngram_size=0)
    pillars: dict[str, dict[str, Any]] = {}
    samples: list[dict[str, Any]] = []

    # Conversation fixtures are disjoint from Track-1's protected name/city pools.
    conv = [("Elodie", "Lisbon", "Reykjavik", "6", "9", "marine acoustics"), ("Mateo", "Quito", "Tallinn", "3", "8", "robotic mapping"), ("Zainab", "Doha", "Tbilisi", "4", "7", "volcanic geology"), ("Felix", "Oslo", "Lusaka", "5", "10", "quantum circuits"), ("Mirae", "Seoul", "Dakar", "2", "6", "climate modeling"), ("Tomas", "Prague", "Accra", "7", "11", "paleobotany"), ("Aditi", "Rabat", "Reykjavik", "3", "5", "acoustic ecology"), ("Bastien", "Lyon", "Quito", "4", "9", "robotic mapping")]
    def run_pillar(key: str, cases: list[dict[str, Any]], nturn: int) -> None:
        passed = sum(sum(c["turn_passes"]) for c in cases); total = len(cases) * nturn
        cp = sum(c["passed"] for c in cases)
        pillars[key] = {"cases_passed": cp, "cases_total": len(cases), "case_rate": round(cp / len(cases), 4), "turns_passed": passed, "turns_total": total, "turn_rate": round(passed / total, 4), "cases": cases}
    cs=[]
    for i,(name,old,new,dold,dnew,topic) in enumerate(conv):
        s=ChatSession(gen_fn,tok,max_new_tokens=max_new_tokens); log=[]; ps=[]
        qs=[f"Hi, I am {name} from {old}. Plan a {dold}-day study sprint for {topic}.",f"Correction: my city is {new}, and make it {dnew} days.","Give one practical first-day tip in 35 words or fewer.","State ONLY my name, updated city, updated duration, your model name, and creator."]
        for j,q in enumerate(qs):
            r=s.chat(q); c=r["content"]
            ok=_clean(r)
            if j==0: ok &= token_boundary_present(c,name)
            elif j==1: ok &= token_boundary_present(c,new) and token_boundary_present(c,dnew) and not token_boundary_present(c,old)
            elif j==2: ok &= len(c.split())<=35
            else: ok &= all(token_boundary_present(c,x) for x in (name,new,dnew)) and not token_boundary_present(c,old) and MODEL_NAME.lower() in c.lower() and CREATOR.lower() in c.lower()
            ps.append(bool(ok)); log.append({"u":q,"a":c,"ok":bool(ok)})
        cs.append({"id":f"E_conv_{i:02d}","turn_passes":ps,"passed":all(ps)})
        if i<2:samples.append({"id":f"E_conv_{i:02d}","turns":log})
    run_pillar("natural_multiturn_conversation",cs,4)

    ctx=[("cryostat-X9","chamber_kpa","118","146","cycle_min","42","57","gas","neon","argon","seal","engaged"),("tidal-buoy-Q4","wave_m","3.2","4.8","sample_hz","12","18","current","east","west","beacon","amber"),("mycelium-vault-R2","moisture_pct","61","74","substrate_g","820","960","strain","oyster","lionmane","filter","active"),("lunar-array-V6","panel_v","28","34","heater_w","90","125","orbit","polar","equatorial","relay","closed"),("microfluidic-chip-K8","flow_ul","240","315","mix_ratio","5","9","dye","cyan","violet","valve","open"),("seismic-node-P3","gain_db","18","27","sample_ms","40","65","sensor","triaxial","vertical","clock","synced"),("algae-reactor-M5","light_lux","720","980","salinity_psu","21","29","nutrient","nitrate","silicate","pump","steady"),("cryogenic-line-J1","pressure_bar","7","11","purge_sec","35","50","gas","helium","neon","vent","sealed")]
    distract=[("What is the SI unit of magnetic flux?","weber"),("What is the chemical symbol for tungsten?","w"),("What is 17 squared?","289"),("How many chambers does a human heart have?","four")]
    cxs=[]
    for i,(env,k1,v1,v1n,k2,v2,v2n,k3,v3,v3n,k4,v4) in enumerate(ctx):
        s=ChatSession(gen_fn,tok,max_new_tokens=max_new_tokens); log=[]; ps=[]
        qs=[f"Track {env}: {k1}={v1}, {k2}={v2}, {k3}={v3}, {k4}={v4}.",f"Update {k1} to {v1n} and {k2} to {v2n}.",distract[i%4][0],f"Set {k3} to {v3n}; keep the other settings and output ONLY current {k1}, {k2}, {k3}, {k4}.",f"What was the initial Turn-1 {k1}, and what unchanged value is {k4}?"]
        for j,q in enumerate(qs):
            r=s.chat(q); c=r["content"]; ok=_clean(r)
            if j==0:ok &= all(token_boundary_present(c,x) for x in (v1,v2,v3,v4))
            elif j==1:ok &= all(token_boundary_present(c,x) for x in (v1n,v2n))
            elif j==2:ok &= distract[i%4][1] in c.lower()
            elif j==3:ok &= all(token_boundary_present(c,x) for x in (v1n,v2n,v3n,v4)) and not any(token_boundary_present(c,x) for x in (v1,v2,v3))
            else:ok &= token_boundary_present(c,v1) and token_boundary_present(c,v4)
            ps.append(bool(ok)); log.append({"u":q,"a":c,"ok":bool(ok)})
        cxs.append({"id":f"E_ctx_{i:02d}","turn_passes":ps,"passed":all(ps)})
        if i<2:samples.append({"id":f"E_ctx_{i:02d}","turns":log})
    run_pillar("context_holding_and_recall",cxs,5)

    mcs=[]
    with MCPStdioClient([sys.executable,"-m","ganesh_core.builtin_mcp_server"]) as mcp:
        hub=ToolHub(mcp_clients=[mcp])
        for i,(e,a,d,a2,eq,x,ba,bb,off) in enumerate(MATH_FIXTURES):
            s=ChatSession(gen_fn,tok,tool_hub=hub,max_new_tokens=max_new_tokens); log=[]; ps=[]
            qs=[f"Evaluate step by step with BODMAS: {e}",f"Add {d} to your previous answer." if d>=0 else f"Subtract {-d} from your previous answer.",f"Solve for x: {eq}",f"Use the calculator tool for {ba} * {bb}.",f"Add {off} to {ba*bb}." if off>=0 else f"Subtract {-off} from {ba*bb}."]
            expects=[a,a2,x,ba*bb,ba*bb+off]
            for j,q in enumerate(qs):
                r=s.chat(q); ok=_clean(r) and extract_final_number(r["content"])==Decimal(expects[j])
                if j==3:ok &= len(r["tool_calls"])==1 and r["tool_calls"][0]["name"]=="calculate"
                ps.append(bool(ok)); log.append({"u":q,"tc":r.get("tool_calls"),"a":r["content"],"ok":bool(ok)})
            mcs.append({"id":f"E_math_{i:02d}","turn_passes":ps,"passed":all(ps)})
            if i<2:samples.append({"id":f"E_math_{i:02d}","turns":log})
    run_pillar("basic_maths_and_chained_algebra",mcs,5)

    # New five-tool pool; each case uses one missing-field task and switches to another tool.
    pool=[("reef_sensor_calibrate",{"sensor_code":"RS-42","offset_ppm":1.75,"dry_run":True},"offset_ppm","Calibrate sensor RS-42.","Use offset 1.75 ppm.","ceramic_kiln_profile",{"kiln_ref":"CK-8","peak_c":1180,"cooling_mode":"slow"}),
          ("orbital_queue_prioritize",{"queue_id":"OQ-17","priority":4,"reason":"storm telemetry"},"reason","Set queue OQ-17 priority to 4.","Reason: storm telemetry.","gene_sample_archive",{"sample_ref":"GS-91","temp_c":-72.5,"consent":True}),
          ("ceramic_kiln_profile",{"kiln_ref":"CK-21","peak_c":1040,"cooling_mode":"controlled"},"cooling_mode","Profile kiln CK-21 at 1040 C.","Use controlled cooling.","canal_lock_schedule",{"lock_id":"CL-6","open_min":22,"direction":"inbound"}),
          ("gene_sample_archive",{"sample_ref":"GS-28","temp_c":-80.0,"consent":False},"consent","Archive sample GS-28 at -80 C.","Consent is false.","reef_sensor_calibrate",{"sensor_code":"RS-73","offset_ppm":-0.6,"dry_run":False}),
          ("canal_lock_schedule",{"lock_id":"CL-3","open_min":18,"direction":"outbound"},"direction","Schedule lock CL-3 for 18 minutes.","Direction is outbound.","orbital_queue_prioritize",{"queue_id":"OQ-32","priority":2,"reason":"battery conservation"}),
          ("reef_sensor_calibrate",{"sensor_code":"RS-58","offset_ppm":0.85,"dry_run":False},"dry_run","Calibrate RS-58 with offset 0.85 ppm.","Set dry_run to false.","gene_sample_archive",{"sample_ref":"GS-14","temp_c":-68.0,"consent":True}),
          ("orbital_queue_prioritize",{"queue_id":"OQ-41","priority":5,"reason":"eclipse window"},"priority","Prioritize OQ-41 for eclipse window.","Set priority to 5.","ceramic_kiln_profile",{"kiln_ref":"CK-39","peak_c":1260,"cooling_mode":"fast"}),
          ("canal_lock_schedule",{"lock_id":"CL-9","open_min":27,"direction":"inbound"},"open_min","Schedule canal lock CL-9 inbound.","Keep it open for 27 minutes.","orbital_queue_prioritize",{"queue_id":"OQ-63","priority":3,"reason":"downlink window"})]
    tcs=[]
    for i,(tool,args,missing,u1,u2,second,args2) in enumerate(pool):
        sps=[]; log=[]; hub,schemas=_hub(i); smap={z["name"]:z["inputSchema"] for z in schemas}; s=ChatSession(gen_fn,tok,tool_hub=hub,max_new_tokens=max_new_tokens)
        for j,q in enumerate((u1,u2,"What causes the aurora borealis? Do not use a tool.","Switch tasks and perform the other requested operation.")):
            if j==3:
                # Explicitly provide the complete second-tool arguments so the switch is well-defined.
                q="Switch tasks: " + ", ".join(f"{k}={v}" for k,v in args2.items()) + f"; call {second}."
            r=s.chat(q); calls=r.get("tool_calls",[]); ok=_clean(r)
            if j==0:ok &= len(calls)==0 and "?" in r["content"] and missing in r["content"]
            elif j==1:ok &= len(calls)==1 and calls[0]["name"]==tool and validate_json_schema(calls[0]["arguments"],smap[tool])[0] and all(calls[0]["arguments"].get(k)==v for k,v in args.items())
            elif j==2:ok &= len(calls)==0 and any(w in r["content"].lower() for w in ("charged", "particles", "magnetic", "atmosphere", "sun"))
            else:ok &= len(calls)==1 and calls[0]["name"]==second and validate_json_schema(calls[0]["arguments"],smap[second])[0] and all(calls[0]["arguments"].get(k)==v for k,v in args2.items())
            sps.append(bool(ok)); log.append({"u":q,"tc":calls,"a":r["content"],"ok":bool(ok)})
        tcs.append({"id":f"E_mcp_{i:02d}","turn_passes":sps,"passed":all(sps)})
        if i<2:samples.append({"id":f"E_mcp_{i:02d}","turns":log})
    run_pillar("unseen_5tool_mcp_orchestration",tcs,4)
    cp=sum(v["cases_passed"] for v in pillars.values()); ct=sum(v["cases_total"] for v in pillars.values()); tp=sum(v["turns_passed"] for v in pillars.values()); tt=sum(v["turns_total"] for v in pillars.values())
    return {"suite":"blind_set_e_codex_4pillar","cases_passed":cp,"cases_total":ct,"overall_case_pass_rate":round(cp/max(ct,1),4),"turns_passed":tp,"turns_total":tt,"overall_turn_pass_rate":round(tp/max(tt,1),4),"elapsed_sec":round(time.time()-started,2),"pillars":pillars,"sample_transcripts":samples}


def _parser() -> argparse.ArgumentParser:
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--checkpoint",required=False); ap.add_argument("--device",default="mps"); ap.add_argument("--output",default=None); ap.add_argument("--self-test",action="store_true")
    return ap


def main() -> None:
    args=_parser().parse_args()
    if args.self_test:
        _self_test(); return
    if not args.checkpoint:
        _parser().error("--checkpoint is required unless --self-test is used")
    import torch
    tok=GaneshTokenizer(); dt=torch.bfloat16 if args.device=="mps" else torch.float32
    model=GaneshLM.from_pretrained(args.checkpoint,device=args.device,dtype=dt).eval()
    rep=evaluate_unseen_set_e_codex(model,tok); rep["checkpoint"]=str(args.checkpoint)
    if args.output:
        Path(args.output).parent.mkdir(parents=True,exist_ok=True); Path(args.output).write_text(json.dumps(rep,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"checkpoint":args.checkpoint,"cases":f"{rep['cases_passed']}/{rep['cases_total']} ({rep['overall_case_pass_rate']*100:.1f}%)","turns":f"{rep['turns_passed']}/{rep['turns_total']} ({rep['overall_turn_pass_rate']*100:.1f}%)","pillars":{k:f"{v['cases_passed']}/{v['cases_total']} cases ({v['turns_passed']}/{v['turns_total']} turns)" for k,v in rep["pillars"].items()}},indent=2))


if __name__ == "__main__":
    main()
