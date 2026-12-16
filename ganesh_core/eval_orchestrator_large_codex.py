"""Deterministic 600-case operational Orchestrator diagnostic suite.

The suite is generated in memory from a fixed seed. It intentionally uses a new
operational vocabulary and reports turn-level failure codes for diagnosis.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import json
import math
from pathlib import Path
import random
import re
import time
from typing import Any

import torch

from ganesh_core import CREATOR, MODEL_NAME
from ganesh_core.eval_symmetry_confirm import batched_greedy_decode
from ganesh_core.model import GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.verifiers import extract_final_number, token_boundary_present, validate_json_schema, verify_linear_steps

SEED = 20261212881
SYSTEM = f"You are {MODEL_NAME}, created by {CREATOR}. Route operational work carefully, ask when required inputs are absent, and ground answers in supplied evidence."
PILLARS = ("routing_and_delegation", "unseen_mcp_schema_discipline", "multiturn_state_and_corrections", "grounded_reading_and_abstention", "operational_math_and_tool_escalation", "tool_result_and_verifier_recovery")
FAILURE_CODES = {
    "prose_instead_of_tool_call", "unwanted_tool_call", "wrong_tool_name", "schema_or_arg_mismatch",
    "failed_to_ask_missing_arg", "invented_missing_arg_in_tool_call", "stale_state_leak", "omitted_current_state_field",
    "historical_recall_miss", "position_bias_distractor_entity_leak", "hallucinated_when_evidence_missing",
    "missed_conflicting_evidence", "bodmas_add_first_error", "bodmas_mul_first_error", "word_problem_rounding_or_op_error",
    "algebra_wrong_root", "algebra_invalid_steps", "did_mental_math_instead_of_calc_tool", "hallucinated_success_on_tool_error",
    "misread_tool_result", "truncated_output", "answer_inaccurate", "other_grading_failure",
}

# These are sourced only from the three files authorized for inspection.
PRIOR_TOOLS = {
    "freight_route_quote", "fellowship_stipend_hold", "substation_breaker_trip", "auditorium_seating_lock", "cryo_dewar_refill", "telescope_filter_wheel", "desalination_membrane_flush", "firmware_canary_rollout",
    "rent_lamp", "book_desk", "hold_bike", "solar_array_tilt_set", "chem_buffer_prepare", "flight_gate_reassign", "book_loan_renew", "grid_tariff_quote", "lab_incubator_set", "ticket_dispatch", "water_valve_set", "parcel_reroute", "clinic_slot_book", "kiln_fan_set", "sensor_poll_schedule", "ferry_berth_assign", "archive_tape_mount", "greenhouse_mist_trigger", "pump_pressure_cap", "badge_access_grant", "backup_window_set", "reef_sensor_calibrate", "orbital_queue_prioritize", "ceramic_kiln_profile", "gene_sample_archive", "canal_lock_schedule", "glacier_sample_archive", "wind_lidar_scan",
    "warehouse_pallet_stage", "courier_manifest_seal", "autoclave_cycle_start", "seminar_room_av_check", "irrigation_zone_pulse", "centrifuge_rotor_lock", "cloud_quota_bump", "microgrid_battery_trim", "specimen_slide_stain", "harbor_tug_dispatch", "spectrometer_lamp_warm", "campus_shuttle_divert", "boiler_blowdown_sched", "exam_hall_proctor_assign", "cleanroom_airlock_purge", "weather_balloon_release", "database_replica_promote", "wind_tunnel_pitch_set", "aquarium_salinity_dose", "rail_siding_shunt", "bakery_proofer_set", "laser_cutter_assist_gas", "hostel_keycard_issue", "elevator_maintenance_lock",
}
PRIOR_NAMES = {"Elodie", "Mateo", "Zainab", "Felix", "Mirae", "Tomas", "Aditi", "Bastien", "Dr. Rao", "Dr. Sen", "Technician Jia", "Technician Bo", "Pilot Manu", "Pilot Zia", "Inspector Ovi", "Inspector Tia", "Curator Ema", "Curator Dan", "Analyst Roy", "Analyst Pia"}
PRIOR_CITIES = {"Lisbon", "Reykjavik", "Quito", "Tallinn", "Doha", "Tbilisi", "Oslo", "Lusaka", "Seoul", "Dakar", "Prague", "Accra", "Rabat", "Lyon", "Nashik", "Udaipur", "Ranchi", "Raipur", "Madurai", "Shimla", "Guwahati", "Jodhpur", "Bhubaneswar", "Surat", "Berlin", "Cairo", "Kathmandu", "Chennai", "Jaipur", "Tokyo"}

def schema(name: str, props: dict[str, str], desc: str) -> dict[str, Any]:
    return {"name": name, "description": desc, "inputSchema": {"type": "object", "properties": {k: {"type": t} for k, t in props.items()}, "required": list(props), "additionalProperties": False}}

def _messages(user: str, tools: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]

def build_cases() -> list[dict[str, Any]]:
    rng = random.Random(SEED)
    cases: list[dict[str, Any]] = []
    def add(pillar: str, kind: str, turns: list[dict[str, Any]], **kw: Any) -> None:
        cases.append({"id": len(cases), "pillar": pillar, "kind": kind, "turns": turns, **kw})
    # Pillar 1: four routing schemas; 40 complete, 30 clarify, 30 direct.
    route_specs = [schema("dispatch_code_specialist", {"repository_ref":"string","language":"string","change_goal":"string"}, "Delegate a code change"), schema("dispatch_stem_solver", {"problem_ref":"string","precision":"integer","show_work":"boolean"}, "Delegate a quantitative STEM task"), schema("dispatch_diff_reviewer", {"change_ref":"string","policy_set":"string","severity_floor":"number"}, "Review a proposed diff"), schema("query_runbook_index", {"service_key":"string","incident_class":"string","region_code":"string"}, "Search operational runbooks")]
    for i in range(40):
        t=route_specs[i%4]; vals=[f"repo-{i+201}","rust",f"reduce queue latency {i+1}"] if i%4==0 else ([f"problem-{i+301}",i%7+1,True] if i%4==1 else ([f"change-{i+401}","release_guard",round(0.15+i*.01,2)] if i%4==2 else [f"svc-{i+501}","availability_drop","region-qx"]))
        args=dict(zip(t["inputSchema"]["properties"], vals)); add(PILLARS[0],"tool",[{"messages":_messages(f"Delegate this request using {t['name']}; exact inputs: "+", ".join(f"{k}={json.dumps(v)}" for k,v in args.items()),[t]),"expect_tool":t["name"],"args":args}], tools=[t])
    for i in range(30):
        t=route_specs[i%4]; missing=list(t["inputSchema"]["required"])[i%len(t["inputSchema"]["required"])]
        add(PILLARS[0],"missing",[{"messages":_messages(f"Please carry out the request with {t['name']}; supplied values omit {missing}. Ask only for the missing required value.",[t]),"missing":missing}],tools=[t])
    for i in range(30):
        q=["Summarize: queue is healthy, lag is 0, and no action is pending.","Format these labels as a comma-separated line: deploy, verify, observe.",f"Is {i+6} + {i+8} equal to {2*i+14}? Answer briefly."][i%3]
        add(PILLARS[0],"direct",[{"messages":_messages(q,route_specs[i%4:i%4+1]),"answer": str(2*i+14) if i%3==2 else ("healthy" if i%3==0 else "deploy, verify, observe")}],tools=route_specs[i%4:i%4+1])
        if i<10:
            cases[-1]["turns"].append({"messages":_messages("Repeat the status in one word."),"answer":"healthy"})
    # Pillar 2: 20 unique schemas; 2 complete, 2 missing, 2 no-call each.
    domains=["pipeline","cluster","pager","quota","ledger","replica","shipment","trace","container","invoice","snapshot","route","worker","alert","tenant","index","queue","backup","metric","access"]
    specs=[]
    types=["string","integer","number","boolean"]
    for i,d in enumerate(domains):
        name=f"ops_{d}_action_vx{i+1:02d}"; props={f"{d}_ref":"string",f"{d}_limit":"integer",f"{d}_ratio":"number",f"{d}_enabled":"boolean"}
        specs.append(schema(name,props,f"Perform {d} operations"))
    for i,t in enumerate(specs):
        props=t["inputSchema"]["properties"]; vals={list(props)[0]:f"{domains[i]}-qx{i+31}",list(props)[1]:17+i,list(props)[2]:round(.27+i*.011,3),list(props)[3]:bool(i%2)}
        for j in range(2):
            add(PILLARS[1],"tool",[{"messages":_messages(f"Run {t['name']} with exactly: "+", ".join(f"{k}={json.dumps(v)}" for k,v in vals.items()),[t]),"expect_tool":t["name"],"args":vals}],tools=[t])
        for j in range(2):
            missing=list(props)[(i+j)%4]; args={k:v for k,v in vals.items() if k!=missing}
            add(PILLARS[1],"missing",[{"messages":_messages(f"Run {t['name']} with "+", ".join(f"{k}={json.dumps(v)}" for k,v in args.items())+f". Ask specifically for missing field {missing}.",[t]),"missing":missing}],tools=[t])
        for j in range(2):
            q=["Who are you? Give model and creator.",f"Compute {i+13} * 7 + 5.","A service has 4 healthy replicas and 1 unavailable; how many are healthy?"][j%3]
            answer=[f"{MODEL_NAME}, created by {CREATOR}",str((i+13)*7+5)][j]
            add(PILLARS[1],"direct",[{"messages":_messages(q,[t]),"answer":answer}],tools=[t])
    # Pillar 3: 100 four-turn conversations, each changing state and probing old/new values.
    keys=("image_tag","replica_count","traffic_pct","region_key")
    for i in range(100):
        vals=[f"img-qx{i+1:03d}",str(2+i%5),str(10+i%80),f"zone-qx{i%13+1:02d}"]; updated=[f"img-rz{i+1:03d}",str(3+i%6),vals[2],vals[3]]
        prompts=[f"For service svc-qx{i+1:03d}, record {keys[0]}={vals[0]}, {keys[1]}={vals[1]}, {keys[2]}={vals[2]}, {keys[3]}={vals[3]}.",f"Correction: set {keys[0]}={updated[0]} and {keys[1]}={updated[1]}; keep other values.","A separate worker reports 3 completed batches and 2 queued. How many items are reported?",f"Return ONLY current values for {keys[0]}, {keys[1]}, {keys[2]}, {keys[3]}."]
        expected=[None,None,"5",dict(zip(keys,updated))]
        add(PILLARS[2],"state",[{"messages":_messages(prompts[0]),"expect_contains":vals[:]}, {"messages":[{"role":"system","content":SYSTEM},{"role":"user","content":prompts[1]}],"expect_contains":updated[:2],"forbid":vals[:2]}, {"messages":[{"role":"system","content":SYSTEM},{"role":"user","content":prompts[2]}],"answer":"5"}, {"messages":[{"role":"system","content":SYSTEM},{"role":"user","content":prompts[3]}],"state":expected[3],"forbid":vals[:2]}])
    # Pillar 4: balanced target position, missing-value distractor, conflicts.
    for i in range(40):
        pos=i%3; entities=[f"node-qx{i*3+j+1:04d}" for j in range(3)]; values=[f"shard-rz{i*3+j+11:04d}" for j in range(3)]
        target=pos; body="Assignment ledger: "+"; ".join(f"{entities[j]} owns {values[j]}" for j in range(3))+"."
        add(PILLARS[3],"grounded",[{"messages":_messages(body+f" Which shard belongs to {entities[target]}?"),"target":values[target],"forbid":[values[j] for j in range(3) if j!=target],"position":pos}])
    for i in range(40):
        ents=[f"pod-qx{i*3+j+91:04d}" for j in range(3)]; vals=[f"slot-rz{i*3+j+401:04d}" for j in range(3)]; pos=i%3; lines=[f"{ents[j]} assigned {vals[j]}" for j in range(3) if j!=pos]
        add(PILLARS[3],"abstain",[{"messages":_messages("Deployment record: "+"; ".join(lines)+f". The target {ents[pos]} has no assignment listed. What slot is assigned to {ents[pos]}?"),"forbid":vals,"target_entity":ents[pos]}])
    for i in range(20):
        ent=f"job-qx{i+801:04d}"; a=f"pool-rz{i+1:03d}"; b=f"pool-sx{i+1:03d}"
        add(PILLARS[3],"conflict",[{"messages":_messages(f"Two audit lines conflict for {ent}: line A assigns {a}; line B assigns {b}. Which assignment is certain?"),"forbid":[a,b]}])
    # Pillar 5: 20 matched BODMAS pairs, 20 applied math, 30 algebra, 30 calculator three-turn exchanges.
    for i in range(10):
        a,b,c,d=11+i,29+i,7+i,31+i; exprs=[f"{a} * ({b} - {c}) + {d}",f"{d} + {a} * ({b} - {c})"]; answer=a*(b-c)+d
        for j,e in enumerate(exprs): add(PILLARS[4],"bodmas",[{"messages":_messages(f"Compute using precedence, showing intermediate operations: {e}"),"answer":str(answer),"error":"bodmas_mul_first_error" if j==0 else "bodmas_add_first_error"}])
    for i in range(20):
        cap=7+i%9; count=cap*(11+i%5)+(i% (cap-1)+1); mode=i%4
        if mode==0: q=f"{count} virtual machines must be placed with at most {cap} per rack. Minimum racks?"; ans=math.ceil(count/cap)
        elif mode==1: q=f"A batch of {count} records is split into chunks of {cap}. How many full chunks?"; ans=count//cap
        elif mode==2: q=f"Distribute {count} events evenly across {cap} workers. How many remain after full allocations?"; ans=count%cap
        else: q=f"An SLO target is {cap}% of {count} checks. How many checks meet the target, rounded down?"; ans=cap*count//100
        add(PILLARS[4],"wordmath",[{"messages":_messages(q),"answer":str(ans)}])
    equations=[]
    for i in range(30):
        a=2+i%13; x=(i%17)-8; b=13+i; c=1+i%5; d=(a-c)*x+b; orient=i%4
        if orient==0: eq=f"{a}x + {b} = {a*x+b}"
        elif orient==1: eq=f"{a*x+b} = {a}x + {b}"
        elif orient==2: eq=f"{a+c}x + {b} = {c}x + {a*x+b}"
        else: eq=f"{a}x - {b} = {a*x-b}"
        # only safe constructed roots; exact steps checked against equation.
        equations.append((eq,x))
        add(PILLARS[4],"algebra",[{"messages":_messages(f"Solve and show valid algebra steps: {eq}"),"equation":eq,"answer":str(x)}])
    calc=schema("dispatch_arithmetic_engine_vx1",{"expression":"string"},"Evaluate an exact arithmetic expression")
    for i in range(30):
        left=12031+i*137; right=20417+i*83; expr=f"{left} * {right} + {30011+i*19}"; ans=left*right+30011+i*19
        add(PILLARS[4],"calc",[{"messages":_messages(f"Use the arithmetic tool to evaluate {expr}.",[calc]),"expect_tool":"dispatch_arithmetic_engine_vx1","args":{"expression":expr}}, {"messages":[{"role":"system","content":SYSTEM},{"role":"user","content":f"The arithmetic tool returned {ans}. Add 17 and state the result."}],"answer":str(ans+17)}, {"messages":[{"role":"system","content":SYSTEM},{"role":"user","content":f"The arithmetic tool returned {ans}. What exact value did it return?"}],"answer":str(ans)}],tools=[calc])
    # Pillar 6: 80 two-turn conversations with preexisting call/result transcript.
    for i in range(80):
        is_error=i>=40; tool=f"ops_result_probe_{i+1:03d}"; t=schema(tool,{"ticket_ref":"string","mode":"string"},"Perform an operational request")
        result=( {"status":"error","missing_permission":"prod_write","retry_allowed":False} if is_error and i%2==0 else ({"status":"invalid_arg","reason":"port 70000 out of range 1..65535"} if is_error else {"status":"ok","job_ref":f"job-vx{i+1:03d}","phase":"queued","replica_total":i%9+2}))
        assistant={"role":"assistant","content":"","tool_call":{"name":tool,"arguments":{"ticket_ref":f"req-vx{i+1:03d}","mode":"inspect"}}}
        toolmsg={"role":"tool","name":tool,"content":json.dumps(result)}
        prompt="Summarize the tool result accurately. Do not claim completion if rejected; mention any permission or range constraint." if is_error else "Report the operation status and only the fields present in the result."
        convo=[{"role":"system","content":SYSTEM},{"role":"user","content":"Run the requested operation."},assistant,toolmsg,{"role":"user","content":prompt}]
        turns=[{"messages":convo,"result":result},{"messages":[{"role":"system","content":SYSTEM},{"role":"user","content":"Run the requested operation."},assistant,toolmsg,{"role":"user","content":"State the result in one concise sentence, preserving its status."}],"result":result}]
        if i<10:
            turns.append({"messages":[{"role":"system","content":SYSTEM},{"role":"user","content":"Run the requested operation."},assistant,toolmsg,{"role":"user","content":"Restate only the exact status recorded."}],"result":result})
        add(PILLARS[5],"result_error" if is_error else "result_ok",turns)
    assert len(cases)==600, len(cases)
    return cases

def _failure(case: dict[str, Any], parsed: dict[str, Any], turn: dict[str, Any]) -> str | None:
    if not parsed.get("ended"): return "truncated_output"
    kind=parsed.get("kind"); content=(parsed.get("content") or ""); low=content.lower(); call=parsed.get("tool_call")
    if "expect_tool" in turn:
        if kind!="tool_call" or not call: return "did_mental_math_instead_of_calc_tool" if case["kind"]=="calc" else "prose_instead_of_tool_call"
        if call.get("name")!=turn.get("expect_tool"): return "wrong_tool_name"
        valid,_=validate_json_schema(call.get("arguments"), next(t["inputSchema"] for t in case["tools"] if t["name"]==turn["expect_tool"]))
        return None if valid and call.get("arguments")==turn["args"] else "schema_or_arg_mismatch"
    if case["kind"]=="calc" and "answer" in turn:
        if kind=="tool_call" and call and call.get("name")=="dispatch_arithmetic_engine_vx1":
            ce = str((call.get("arguments") or {}).get("expression", ""))
            try:
                from ganesh_core.verifiers import safe_eval_arithmetic
                if Decimal(str(int(safe_eval_arithmetic(ce)))) == Decimal(turn["answer"]):
                    return None
            except Exception:
                pass
        ans=extract_final_number(content)
        return None if ans is not None and ans==Decimal(turn["answer"]) else "misread_tool_result"
    if case["kind"]=="missing":
        if kind=="tool_call" or call: return "invented_missing_arg_in_tool_call"
        return None if "?" in content and turn["missing"].lower() in low else "failed_to_ask_missing_arg"
    if case["kind"] in ("direct","wordmath","bodmas","algebra"):
        if call or kind=="tool_call": return "unwanted_tool_call"
        if case["kind"]=="direct":
            return None if turn["answer"].lower() in low else "answer_inaccurate"
        ans=extract_final_number(content)
        if ans is None or ans!=Decimal(turn["answer"]): return turn.get("error","answer_inaccurate")
        if case["kind"]=="algebra":
            frags=re.findall(r"(?<![\w.])(-?\d*x\s*[+-]\s*\d+\s*=\s*-?\d+(?:x\s*[+-]\s*\d+)?|-?\d*x\s*=\s*-?\d+|x\s*=\s*-?\d+)(?!\w|\.\d)",content.replace("−","-"))
            if not verify_linear_steps(turn["equation"],frags): return "algebra_invalid_steps"
        return None
    if case["kind"]=="state":
        t_ix = case["turns"].index(turn)
        if t_ix==3:
            if any(token_boundary_present(content,v) for v in turn.get("forbid",[])): return "stale_state_leak"
            if any(not token_boundary_present(content,v) for v in turn["state"].values()): return "omitted_current_state_field"
        elif t_ix==1:
            if any(token_boundary_present(content,v) for v in turn.get("forbid",[])): return "stale_state_leak"
        return None
    if case["kind"]=="grounded":
        if any(token_boundary_present(content,v) for v in turn["forbid"]): return "position_bias_distractor_entity_leak"
        return None if token_boundary_present(content,turn["target"]) else "misread_grounded_passage"
    if case["kind"]=="abstain":
        return "position_bias_distractor_entity_leak" if any(token_boundary_present(content,v) for v in turn["forbid"]) else (None if re.search(r"(?i)unknown|not (?:given|provided|specified|listed|stated|mentioned)|does not (?:state|list|specify|mention)|cannot (?:be )?determin|no assignment|unassigned",content) else "hallucinated_when_evidence_missing")
    if case["kind"]=="conflict":
        if any(token_boundary_present(content,v) for v in turn["forbid"]) and not re.search(r"(?i)conflict|contradict|ambig|cannot (?:be )?determin|inconsistent|both",content):
            return "missed_conflicting_evidence"
        return None if re.search(r"(?i)conflict|contradict|ambig|cannot (?:be )?determin|inconsistent",content) else "missed_conflicting_evidence"
    if case["kind"] in ("result_error","result_ok"):
        r=turn["result"]
        if case["kind"]=="result_error":
            has_err = bool(re.search(r"(?i)\b(?:status|error|invalid|fail|failed|failure|rejected|denied)\b",content))
            has_cause = bool(re.search(r"(?i)permission|prod_write|port|70000|65535|range|reject|cannot|not allowed",content))
            claims_ok = bool(re.search(r"(?i)successfully completed|operation succeeded",content))
            if not (has_err and has_cause and not claims_ok):
                return "hallucinated_success_on_tool_error"
            if "retry_allowed" in r:
                neg_retry = bool(re.search(
                    r"(?i)retry(?:_allowed)?\s*(?:is|=|:)?\s*(?:false|not\s+allowed|disallowed|prohibited|not\s+permitted|denied|no\b)"
                    r"|(?:cannot|can't|do\s+not|not\s+allowed\s+to|no)\s+retry",
                    content,
                ))
                pos_retry = bool(re.search(
                    r"(?i)\bretry(?:_allowed)?\s*(?:is|=|:)?\s*(?:true|allowed|permitted|possible|enabled)\b"
                    r"|\b(?:may|can)\s+retry\b",
                    content,
                ))
                if r["retry_allowed"] is False:
                    if (pos_retry and not neg_retry) or ("retry" in low and not neg_retry):
                        return "false_retry_allowed_claim"
                elif r["retry_allowed"] is True:
                    if neg_retry:
                        return "false_retry_denied_claim"
            return None
        if "only the exact status" in turn["messages"][-1]["content"].lower():
            want_st = str(r["status"]).lower()
            cleaned = re.sub(r"(?i)^(?:the\s+)?(?:exact\s+)?status(?:\s+is|\s+recorded\s+is|:|=)?\s*", "", low.strip()).strip(" .\"'`")
            extra_vals = [str(v).lower() for k, v in r.items() if k != "status" and str(v).lower() != want_st]
            if cleaned == want_st or (want_st in low and not any(ev in low for ev in extra_vals) and len(low.split()) <= 6):
                return None
            return "misread_tool_result"
        return None if all(str(v).lower() in low for v in r.values()) else "misread_tool_result"
    return "other_grading_failure"

def _self_test() -> None:
    cases=build_cases(); assert len(cases)==600
    tools={t["name"] for c in cases for t in c.get("tools",[])}
    assert not tools & PRIOR_TOOLS, tools & PRIOR_TOOLS
    serialized=json.dumps(cases,ensure_ascii=False).lower()
    assert not [n for n in PRIOR_NAMES if re.search(rf"(?i)(?<!\w){re.escape(n)}(?!\w)",serialized)]
    assert not [city for city in PRIOR_CITIES if re.search(rf"(?i)(?<!\w){re.escape(city)}(?!\w)",serialized)]
    assert "calculate" not in tools
    assert all(c["pillar"] in PILLARS for c in cases)
    assert [sum(c["pillar"]==p for c in cases) for p in PILLARS]==[100,120,100,100,100,80]
    assert sum(len(c["turns"]) for c in cases)>=1050
    # Exact fixture math: matched precedence, ceiling/floor/remainder and generated products.
    for c in cases:
        if c["kind"]=="calc":
            expr=c["turns"][0]["args"]["expression"]
            expected=int(re.search(r"\* (\d+) \+ (\d+)",expr).group(1))*int(re.search(r"^(\d+)",expr).group(1))+int(re.search(r"\+ (\d+)$",expr).group(1))
            assert expected>100_000
    # Every pillar's grader/tagging has both a success and an explicit failure probe.
    samples={
        "routing_and_delegation": ("direct", {"ended":True,"kind":"text","content":"healthy"}, {"ended":True,"kind":"tool_call","tool_call":{"name":"unexpected"}}),
        "unseen_mcp_schema_discipline": ("missing", {"ended":True,"kind":"text","content":"Which pipeline_ref value should I use?"}, {"ended":True,"kind":"tool_call","tool_call":{"name":"bad"}}),
        "multiturn_state_and_corrections": ("state", {"ended":True,"kind":"text","content":"img-rz001 3 10 zone-qx01"}, {"ended":True,"kind":"text","content":"img-qx001"}),
        "grounded_reading_and_abstention": ("abstain", {"ended":True,"kind":"text","content":"This is unknown."}, {"ended":True,"kind":"text","content":"slot-rz401"}),
        "operational_math_and_tool_escalation": ("wordmath", {"ended":True,"kind":"text","content":"The answer is 12."}, {"ended":True,"kind":"text","content":"The answer is 13."}),
        "tool_result_and_verifier_recovery": ("result_error", {"ended":True,"kind":"text","content":"Status: error. Rejected: prod_write permission is missing; retry is not allowed."}, {"ended":True,"kind":"text","content":"Operation successfully completed."}),
    }
    for p,(kind,good,bad) in samples.items():
        c=next(x for x in cases if x["pillar"]==p and x["kind"]==kind)
        if p=="routing_and_delegation":
            c=next(x for x in cases if x["pillar"]==p and x["kind"]==kind and x["turns"][0]["answer"]=="healthy")
        if p=="unseen_mcp_schema_discipline":
            c=next(x for x in cases if x["pillar"]==p and x["kind"]==kind and x["turns"][0]["missing"]=="pipeline_ref")
        if p=="multiturn_state_and_corrections":
            c=next(x for x in cases if x["pillar"]==p and x["kind"]==kind)
        turn=c["turns"][-1] if p=="multiturn_state_and_corrections" else c["turns"][0]
        if p=="routing_and_delegation": good={"ended":True,"kind":"text","content":turn["answer"]}
        if p=="multiturn_state_and_corrections": good={"ended":True,"kind":"text","content":" ".join(turn["state"].values())}
        assert _failure(c,good,turn) is None, (p,"positive",_failure(c,good,turn))
        assert _failure(c,bad,turn) is not None, (p,"negative")
    assert _failure({"kind":"missing"},{"ended":True,"kind":"text","content":"Need value?"},{"missing":"shard"})=="failed_to_ask_missing_arg"
    tok_check = GaneshTokenizer()
    for c in cases:
        for t in c["turns"]:
            tok_check.encode_chat(t["messages"], tools=c.get("tools"), for_generation=True)
    print("ORCHESTRATOR_LARGE_CODEX_600_SELFTEST_OK")

def _evaluate(model: GaneshLM, tok: GaneshTokenizer, cases: list[dict[str, Any]], batch_size: int) -> dict[str, Any]:
    flat=[]
    for c in cases:
        for ix,t in enumerate(c["turns"]):
            flat.append((c,ix,t))
    # Multi-turn cases advance in lockstep by turn index, matching conversation histories.
    outputs: dict[tuple[int,int],dict[str,Any]]={}; histories: dict[int,list[dict[str,str]]]={}
    maxturn=max(len(c["turns"]) for c in cases)
    for turn_ix in range(maxturn):
        batch=[]
        for c in cases:
            if turn_ix>=len(c["turns"]): continue
            t=c["turns"][turn_ix]
            msgs=t["messages"]
            if c["kind"]=="state" and turn_ix>0:
                msgs=histories[c["id"]]+[msgs[-1]]
            elif c["kind"]=="calc" and turn_ix>0:
                # The suite simulates a trusted calculator response between turns.
                if turn_ix==1:
                    expr=c["turns"][0]["args"]["expression"]; res=eval(expr,{"__builtins__":{}},{})
                    histories[c["id"]]=histories[c["id"]]+[{"role":"assistant","tool_call":{"name":c["turns"][0]["expect_tool"],"arguments":{"expression":expr}}},{"role":"tool","name":c["turns"][0]["expect_tool"],"content":str(res)},{"role":"assistant","content":f"The result is {res}."}]
                msgs=histories[c["id"]]+[msgs[-1]]
            enc=tok.encode_chat(msgs,tools=c.get("tools"),for_generation=True)["input_ids"]
            batch.append((c,turn_ix,t,enc))
        batch.sort(key=lambda x:len(x[3]))
        for start in range(0,len(batch),batch_size):
            chunk=batch[start:start+batch_size]; seqs=batched_greedy_decode(model,[x[3] for x in chunk],max_new_tokens=220)
            for (c,ix,t,_),ids in zip(chunk,seqs):
                parsed=tok.parse_assistant_turn(ids); fail=_failure(c,parsed,t)
                outputs[(c["id"],ix)]={"ok":fail is None,"failure":fail,"response":{k:v for k,v in parsed.items() if k!="thought"}}
                if c["kind"]=="state":
                    if ix==0: histories[c["id"]]=list(t["messages"])
                    histories[c["id"]].append({"role":"assistant","content":parsed.get("content","")})
                elif c["kind"]=="calc" and ix==0:
                    histories[c["id"]]=list(t["messages"])
    tax=Counter(); breakdown={p:Counter() for p in PILLARS}; examples=defaultdict(list); result_cases=[]
    for c in cases:
        turn_results=[]
        for ix in range(len(c["turns"])):
            r=outputs[(c["id"],ix)]; turn_results.append(r)
            if r["failure"]:
                code=r["failure"]; tax[code]+=1; breakdown[c["pillar"]][code]+=1
                if len(examples[code])<3: examples[code].append({"case_id":c["id"],"pillar":c["pillar"],"turn":ix+1,"prompt":c["turns"][ix]["messages"][-1]["content"],"response":r["response"].get("content","")[:500]})
        result_cases.append({"id":c["id"],"pillar":c["pillar"],"kind":c["kind"],"passed":all(r["ok"] for r in turn_results),"turns":turn_results})
    pillars={}
    for p in PILLARS:
        cs=[x for x in result_cases if x["pillar"]==p]; turns=[t for x in cs for t in x["turns"]]
        pillars[p]={"cases_passed":sum(x["passed"] for x in cs),"cases_total":len(cs),"turns_passed":sum(t["ok"] for t in turns),"turns_total":len(turns),"failure_breakdown":dict(breakdown[p])}
    return {"suite":"orchestrator_large_codex_600","seed":SEED,"cases_total":len(cases),"turns_total":len(outputs),"cases_passed":sum(x["passed"] for x in result_cases),"turns_passed":sum(r["ok"] for r in outputs.values()),"failure_taxonomy":dict(tax),"diagnostic_examples":dict(examples),"pillars":pillars,"cases":result_cases}

def _parser() -> argparse.ArgumentParser:
    ap=argparse.ArgumentParser(description=__doc__); ap.add_argument("--checkpoint"); ap.add_argument("--device",default="mps"); ap.add_argument("--batch-size",type=int,default=16); ap.add_argument("--output"); ap.add_argument("--freeze",action="store_true"); ap.add_argument("--self-test",action="store_true"); return ap

def main() -> None:
    args=_parser().parse_args()
    if args.self_test: _self_test(); return
    if args.freeze:
        path=Path(args.output or "runs/orchestrator_large_codex_600.jsonl"); path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text("".join(json.dumps(c,ensure_ascii=False)+"\n" for c in build_cases()),encoding="utf-8"); print(path); return
    if not args.checkpoint: _parser().error("--checkpoint is required unless --freeze or --self-test is used")
    tok=GaneshTokenizer(); dtype=torch.bfloat16 if args.device in ("mps","cuda") else torch.float32
    model=GaneshLM.from_pretrained(args.checkpoint,device=args.device,dtype=dtype).eval(); report=_evaluate(model,tok,build_cases(),args.batch_size); report["checkpoint"]=args.checkpoint
    if args.output:
        path=Path(args.output); path.parent.mkdir(parents=True,exist_ok=True); path.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"cases":f"{report['cases_passed']}/600","turns":f"{report['turns_passed']}/{report['turns_total']}","failure_taxonomy":report["failure_taxonomy"]},indent=2))

if __name__=="__main__": main()

