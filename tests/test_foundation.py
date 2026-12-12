"""End-to-end unit and MPS integration tests for the clean-slate `ganesh-base` repository."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

import torch

from ganesh_core import CREATOR, MODEL_NAME, VOCAB_SIZE
from ganesh_core.bodmas import generate_bodmas_sft_examples, solve_bodmas_steps
from ganesh_core.data_pipeline import build_pretrain_shards, build_sft_dataset
from ganesh_core.evaluator import evaluate_foundation
from ganesh_core.identity_curriculum import generate_identity_pretrain_docs, generate_identity_sft_examples
from ganesh_core.mcp_runtime import ChatSession, InternalToolRegistry, MCPStdioClient, ToolHub
from ganesh_core.model import GaneshConfig, GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer, IGNORE_INDEX
from ganesh_core.trainer import TrainConfig, run_training


class TestGaneshFoundation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tok = GaneshTokenizer()

    def test_01_model_parameter_count_and_safetensors_kv_cache(self) -> None:
        with torch.device("meta"):
            full_model = GaneshLM(GaneshConfig())
            summary = full_model.parameter_summary()
        self.assertEqual(summary["total_parameters"], 360_763_392)
        self.assertLess(summary["total_parameters"], 1_000_000_000)
        self.assertGreater(summary["active_ratio"], 0.90)

        # Verify KV-cache exact equivalence and safetensors round-trip on tiny config
        cfg = GaneshConfig(d_model=64, n_layer=2, n_heads=4, n_kv_heads=2, ffn_dim=128, max_seq_len=128)
        model = GaneshLM(cfg).eval()
        seq = torch.tensor([[self.tok.bos_id, 101, 205, 309, 412, 518]], dtype=torch.long)
        with torch.no_grad():
            full_logits = model(seq)
            _, cache = model(seq[:, :-1], use_cache=True)
            step_logits, _ = model(seq[:, -1:], kv_cache=cache, use_cache=True)
        self.assertTrue(torch.allclose(full_logits[:, -1, :], step_logits[:, -1, :], atol=1e-5))

        with tempfile.TemporaryDirectory() as tmp:
            model.save_pretrained(tmp, metadata={"model_name": MODEL_NAME, "creator": CREATOR})
            reloaded = GaneshLM.from_pretrained(tmp).eval()
            with torch.no_grad():
                reloaded_logits = reloaded(seq)
            self.assertTrue(torch.equal(full_logits, reloaded_logits))

    def test_02_tokenizer_chat_thought_tool_roundtrip(self) -> None:
        tools = [{"name": "calculate", "description": "Calc", "parameters": {"type": "object"}}]
        msgs = [
            {"role": "user", "content": "Solve (10 - 4) * 3"},
            {"role": "assistant", "thought": "1) 10 - 4 = 6\n2) 6 * 3 = 18", "content": "18"},
            {"role": "user", "content": "Multiply 99999 by 88888"},
            {"role": "assistant", "thought": "Large numbers; call calculate.", "tool_call": {"name": "calculate", "arguments": {"expression": "99999*88888"}}},
            {"role": "tool", "name": "calculate", "content": "8888711112"},
            {"role": "assistant", "content": "8888711112"},
        ]
        enc = self.tok.encode_chat(msgs, tools=tools)
        self.assertEqual(len(enc["input_ids"]), len(enc["labels"]))
        self.assertTrue(any(y != IGNORE_INDEX for y in enc["labels"]))

        # Parse thought + final answer roundtrip
        gen_ids = (
            [self.tok.special_id("<|thought|>")]
            + self.tok.encode_ordinary("1) 10 - 4 = 6\n2) 6 * 3 = 18\nFinal: 18")
            + [self.tok.eos_id]
        )
        parsed = self.tok.parse_assistant_turn(gen_ids)
        self.assertEqual(parsed["kind"], "text")
        self.assertEqual(parsed["content"], "18")
        self.assertIn("10 - 4 = 6", parsed["thought"])
        self.assertTrue(parsed["ended"])

    def test_03_bodmas_precedence_and_boundary(self) -> None:
        r1 = solve_bodmas_steps("(14 - 6) * 3**2 / 4 + 5")
        self.assertEqual(r1["answer"], "23")
        self.assertFalse(r1["needs_tool"])

        r2 = solve_bodmas_steps("48 / 4 / 3 + 7 * 2 - 5")
        self.assertEqual(r2["answer"], "13")

        r3 = solve_bodmas_steps("48392 * 719 + 11")
        self.assertTrue(r3["needs_tool"])

        sft_rows = generate_bodmas_sft_examples(6, 4, seed=7)
        self.assertEqual(len(sft_rows), 10)

    def test_04_weight_level_identity_curriculum(self) -> None:
        self.assertEqual(MODEL_NAME, "ganesh-base")
        self.assertEqual(CREATOR, "Navneet Prabhakar")
        docs = generate_identity_pretrain_docs(20)
        self.assertEqual(len(docs), 20)
        self.assertTrue(all("ganesh-base" in d and "Navneet Prabhakar" in d for d in docs))

        sft = generate_identity_sft_examples(25)
        sources = {r["source"] for r in sft}
        self.assertEqual(
            sources,
            {
                "identity_no_system",
                "identity_hostile_system_override",
                "identity_user_injection_resistance",
                "identity_persona_separation",
                "identity_mixed_tool_and_override",
            },
        )
        for row in sft:
            enc = self.tok.encode_chat(row["messages"], tools=row["tools"])
            self.assertTrue(any(y != IGNORE_INDEX for y in enc["labels"]))
            asst_texts = " ".join(m.get("content", "") for m in row["messages"] if m["role"] == "assistant")
            self.assertIn("ganesh-base", asst_texts)
            self.assertIn("Navneet Prabhakar", asst_texts)

    def test_05_live_mcp_stdio_and_chat_session(self) -> None:
        registry = InternalToolRegistry()
        registry.register(
            "ping_local",
            "Local ping",
            {"type": "object", "properties": {"tag": {"type": "string"}}, "required": ["tag"]},
            lambda tag: f"pong:{tag}",
        )
        with MCPStdioClient([sys.executable, "-m", "ganesh_core.builtin_mcp_server"]) as mcp:
            hub = ToolHub(registry, [mcp])
            names = {s["name"] for s in hub.list_tool_schemas()}
            self.assertTrue({"ping_local", "calculate", "unit_convert", "notes_store", "text_stats"} <= names)
            self.assertEqual(hub.execute_tool("calculate", {"expression": "(18 - 6) * 4"})["result"], 48)
            self.assertEqual(hub.execute_tool("unit_convert", {"value": 100, "from_unit": "C", "to_unit": "F"})["result"], 212.0)

            responses = iter([
                [self.tok.special_id("<|tool_call|>")]
                + self.tok.encode_ordinary(json.dumps({"name": "calculate", "arguments": {"expression": "125 * 8"}}))
                + [self.tok.eos_id],
                self.tok.encode_ordinary("The exact product is 1000.") + [self.tok.eos_id],
            ])
            session = ChatSession(lambda ids, n: next(responses), self.tok, hub)
            turn = session.chat("Multiply 125 by 8.")
            self.assertTrue(turn["ended"])
            self.assertEqual(turn["tool_calls"][0]["result"], 1000)
            self.assertIn("1000", turn["content"])

    def test_06_data_pipeline_mps_training_and_6pillar_eval(self) -> None:
        device = "mps" if torch.backends.mps.is_available() else "cpu"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pre_dir = root / "pretrain"
            sft_dir = root / "sft"
            pre_man = build_pretrain_shards(
                "raw_data",
                pre_dir,
                max_climbmix_docs=12,
                max_openstax_docs=12,
                bodmas_docs=12,
                identity_docs=12,
                shard_size_tokens=2048,
                val_ratio=0.25,
            )
            self.assertGreater(pre_man["total_tokens"], 2000)
            self.assertIn("identity", pre_man["sources"])

            sft_sum = build_sft_dataset(
                "raw_data",
                sft_dir,
                max_smoltalk=10,
                max_oasst_trees=6,
                max_everyday=10,
                max_squad=8,
                max_taskmaster=8,
                max_no_robots=8,
                bodmas_mental=10,
                bodmas_tool=6,
                tool_and_mcp_examples=10,
                identity_examples=15,
                val_ratio=0.2,
            )
            self.assertGreater(sft_sum["splits"]["train"]["rows"], 40)
            self.assertGreater(sft_sum["splits"]["val"]["rows"], 5)

            # 1) Pretrain 3 steps on MPS/CPU with BF16 autocast
            pre_res = run_training(
                TrainConfig(
                    mode="pretrain",
                    data_dir=str(pre_dir),
                    output_dir=str(root / "ckpt_pre"),
                    device=device,
                    dtype="bf16",
                    tiny_config=True,
                    seq_len=64,
                    batch_size=2,
                    grad_accum_steps=1,
                    max_steps=3,
                    warmup_steps=1,
                    eval_every=3,
                    eval_batches=2,
                    save_every=3,
                )
            )
            self.assertEqual(pre_res["step"], 3)
            base_ckpt = pre_res["checkpoint"]

            # 2) SFT 3 steps initialized from pretrained base checkpoint (`init_from`)
            sft_res = run_training(
                TrainConfig(
                    mode="sft",
                    data_dir=str(sft_dir),
                    output_dir=str(root / "ckpt_sft"),
                    device=device,
                    dtype="bf16",
                    tiny_config=True,
                    seq_len=512,
                    batch_size=2,
                    grad_accum_steps=1,
                    max_steps=3,
                    warmup_steps=1,
                    eval_every=3,
                    eval_batches=2,
                    save_every=3,
                    init_from=base_ckpt,
                )
            )
            self.assertEqual(sft_res["step"], 3)

            # 3) Verify 6-pillar evaluator executes cleanly including identity_anti_override & live MCP
            tiny_model = GaneshLM.from_pretrained(sft_res["checkpoint"], device=device)
            report = evaluate_foundation(tiny_model, self.tok, max_new_tokens=24)
            self.assertEqual(
                set(report["pillars"].keys()),
                {
                    "conversation_persona",
                    "context_corrections",
                    "mental_bodmas",
                    "tools_abstention",
                    "general_knowledge",
                    "identity_anti_override",
                },
            )

    def test_packed_sft_isolation_and_dpo_smoke(self) -> None:
        from ganesh_core.data_audit import audit_dpo_row, audit_sft_row
        from ganesh_core.dpo import DPOConfig, run_dpo_training
        from ganesh_core.trainer import PackedSFTDataset, SFTConversationDataset, collate_batch

        cfg = GaneshConfig(
            vocab_size=self.tok.vocab_size,
            d_model=64,
            n_layer=2,
            n_heads=4,
            n_kv_heads=2,
            ffn_dim=128,
            max_seq_len=128,
        )
        model = GaneshLM(cfg).eval()
        r1 = self.tok.encode_chat(
            [{"role": "user", "content": "Hi, my name is Arjun."}, {"role": "assistant", "content": "Hello Arjun!"}],
            max_seq_len=64,
        )
        r2 = self.tok.encode_chat(
            [{"role": "user", "content": "Solve 3 + 4."}, {"role": "assistant", "content": "7"}],
            max_seq_len=64,
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sft_path = root / "train.jsonl"
            sft_path.write_text(
                json.dumps({"messages": [{"role": "user", "content": "Hi, my name is Arjun."}, {"role": "assistant", "content": "Hello Arjun!"}]})
                + "\n"
                + json.dumps({"messages": [{"role": "user", "content": "Solve 3 + 4."}, {"role": "assistant", "content": "7"}]})
                + "\n",
                encoding="utf-8",
            )
            base_ds = SFTConversationDataset(sft_path, self.tok, 128)
            packed = PackedSFTDataset(base_ds, 128, seed=1)
            self.assertEqual(len(packed), 1)
            batch = collate_batch([packed[0]], pad_id=self.tok.pad_id)
            with torch.no_grad():
                logits_packed = model(batch["input_ids"], pos_ids=batch["pos_ids"], doc_ids=batch["doc_ids"])
                idx0 = packed.packs[0][0]
                idx1 = packed.packs[0][1]
                first_enc = r1 if idx0 == 0 else r2
                second_enc = r2 if idx1 == 1 else r1
                n0, n1 = len(first_enc["input_ids"]), len(second_enc["input_ids"])
                logits_0 = model(torch.tensor([first_enc["input_ids"]], dtype=torch.long))
                logits_1 = model(torch.tensor([second_enc["input_ids"]], dtype=torch.long))
                self.assertLess((logits_packed[0, :n0] - logits_0[0]).abs().max().item(), 1e-4)
                self.assertLess((logits_packed[0, n0 : n0 + n1] - logits_1[0]).abs().max().item(), 1e-4)

            # Verify audit_sft_row rejects <number> and persona inversion
            ok_bad, reason_bad = audit_sft_row(
                {"messages": [{"role": "user", "content": "What is 2+2?"}, {"role": "assistant", "content": "<number>"}]},
                self.tok,
            )
            self.assertFalse(ok_bad)
            self.assertEqual(reason_bad, "redaction_placeholder")

            # Verify DPO trainer runs end-to-end on tiny model
            dpo_row = {
                "prompt_messages": [{"role": "user", "content": "My name is Arjun. What is my name?"}],
                "chosen": {"role": "assistant", "content": "Your name is Arjun, and I am ganesh-base."},
                "rejected": {"role": "assistant", "content": "I am Arjun."},
                "tools": None,
            }
            ok_dpo, reason_dpo = audit_dpo_row(dpo_row, self.tok, max_seq_len=128)
            self.assertTrue(ok_dpo, reason_dpo)
            dpo_dir = root / "dpo_data"
            dpo_dir.mkdir()
            for split in ("train", "val"):
                (dpo_dir / f"{split}.jsonl").write_text((json.dumps(dpo_row) + "\n") * 4, encoding="utf-8")
            res = run_dpo_training(
                DPOConfig(
                    data_dir=str(dpo_dir),
                    output_dir=str(root / "dpo_out"),
                    init_from=None,
                    device="cpu",
                    dtype="fp32",
                    seq_len=128,
                    batch_size=2,
                    grad_accum_steps=1,
                    max_steps=2,
                    warmup_steps=1,
                    eval_every=2,
                    save_every=2,
                    tiny_config=True,
                )
            )
            self.assertEqual(res["step"], 2)
            self.assertTrue(Path(res["checkpoint"]).is_dir())

    def test_08_stage0_pretrain_intra_doc_isolation_verifiers_and_v3_packer(self) -> None:
        import numpy as np
        from ganesh_core.base_v3_packer import extract_openstax_stem_documents
        from ganesh_core.dpo import DPODataset
        from ganesh_core.trainer import PretrainShardDataset, collate_batch
        from ganesh_core.verifiers import (
            RolloutVerifySpec,
            collect_onpolicy_dpo_pairs,
            verify_math_turn,
            verify_mcp_tool_turn,
            verify_state_snapshot_turn,
        )

        cfg = GaneshConfig(
            vocab_size=self.tok.vocab_size,
            d_model=64,
            n_layer=2,
            n_heads=4,
            n_kv_heads=2,
            ffn_dim=128,
            max_seq_len=128,
        )
        model = GaneshLM(cfg).eval()

        # 1) Exact mathematical proof of PretrainShardDataset intra-doc attention isolation & RoPE reset
        doc_a1 = [self.tok.bos_id, 111, 222, 333, self.tok.eos_id]
        doc_a2 = [self.tok.bos_id, 999, 888, 777, self.tok.eos_id]  # completely different prefix tokens
        doc_b = [self.tok.bos_id, 401, 402, 403, 404, 405, self.tok.eos_id]
        tail = [self.tok.bos_id, 501, 502, 503, 504, self.tok.eos_id]
        seq_len = 16

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d1, d2 = root / "s1", root / "s2"
            d1.mkdir()
            d2.mkdir()
            np.asarray((doc_a1 + doc_b + tail)[: seq_len + 1], dtype="<u2").tofile(d1 / "shard_0000.u16")
            np.asarray((doc_a2 + doc_b + tail)[: seq_len + 1], dtype="<u2").tofile(d2 / "shard_0000.u16")

            ds1 = PretrainShardDataset(d1, seq_len)
            ds2 = PretrainShardDataset(d2, seq_len)
            b1 = collate_batch([ds1[0]], pad_id=self.tok.pad_id)
            b2 = collate_batch([ds2[0]], pad_id=self.tok.pad_id)

            # Boundary target `<|bos|>` must be masked to IGNORE_INDEX
            self.assertEqual(int(b1["labels"][0, len(doc_a1) - 1].item()), IGNORE_INDEX)
            # RoPE pos_ids must reset to 0 at doc_b's `<|bos|>`
            self.assertEqual(b1["pos_ids"][0, len(doc_a1) : len(doc_a1) + len(doc_b)].tolist(), list(range(len(doc_b))))

            with torch.no_grad():
                logits_1 = model(b1["input_ids"], pos_ids=b1["pos_ids"], doc_ids=b1["doc_ids"])
                logits_2 = model(b2["input_ids"], pos_ids=b2["pos_ids"], doc_ids=b2["doc_ids"])
                standalone_b = model(torch.tensor([doc_b], dtype=torch.long))

            s_start, s_end = len(doc_a1), len(doc_a1) + len(doc_b)
            # Zero cross-document bleed when prefix doc_a changes completely, and exact match to standalone position-0 run
            self.assertLess((logits_1[0, s_start:s_end] - logits_2[0, s_start:s_end]).abs().max().item(), 1e-5)
            self.assertLess((logits_1[0, s_start:s_end] - standalone_b[0]).abs().max().item(), 1e-4)

            # 2) Equation/code-preserving CNXML extraction check
            cnxml_dir = root / "openstax"
            cnxml_dir.mkdir()
            (cnxml_dir / "index.cnxml").write_text(
                '<document xmlns="http://cnx.rice.edu/cnxml" xmlns:m="http://www.w3.org/1998/Math/MathML">'
                "<title>Ohm and Loops</title><content><para>Voltage obeys "
                "<m:math><m:mrow><m:mi>V</m:mi><m:mo>=</m:mo><m:mi>I</m:mi><m:mo>⋅</m:mo><m:mi>R</m:mi></m:mrow></m:math> "
                "across a linear resistor in steady state when temperature stays constant across measurements.</para>"
                '<code data-lang="python">v = i * r\nprint(v)</code></content></document>',
                encoding="utf-8",
            )
            extracted = list(extract_openstax_stem_documents(cnxml_dir, self.tok, min_chars=40))
            self.assertEqual(len(extracted), 1)
            self.assertIn("V = I * R", extracted[0][0])
            self.assertIn("```python", extracted[0][0])

            # 3) Python verifiers + on-policy DPO pair collection check
            self.assertTrue(
                verify_math_turn(
                    {"kind": "text", "thought": "1) 15 - 9 = 6\n2) 7 * 6 = 42", "content": "42", "ended": True},
                    expression="7 * (15 - 9)",
                )[0]
            )
            self.assertFalse(
                verify_state_snapshot_turn(
                    {"kind": "text", "content": "port=7443 (old 6100)", "ended": True},
                    current_state={"port": 7443},
                    overwritten_old_values=[6100],
                )[0]
            )
            spec = RolloutVerifySpec(
                category="chat_smoke",
                prompt_messages=[{"role": "user", "content": "Reply briefly."}],
                tools=None,
                verifier_kind="chat",
                verifier_kwargs={},
            )
            onpol = collect_onpolicy_dpo_pairs(model, self.tok, [spec], num_rollouts=3, max_new_tokens=8, max_seq_len=128)
            self.assertEqual(onpol["stats"]["prompts_total"], 1)
            if onpol["pairs"]:
                pfile = root / "onpol.jsonl"
                pfile.write_text("\n".join(json.dumps(r) for r in onpol["pairs"]) + "\n", encoding="utf-8")
                self.assertEqual(len(DPODataset(pfile, self.tok, 128)), len(onpol["pairs"]))


if __name__ == "__main__":
    unittest.main()
