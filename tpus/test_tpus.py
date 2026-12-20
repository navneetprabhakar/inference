"""CPU forward checks and abstract tracing only. No optimizer updates."""
from pathlib import Path
import contextlib
import io
import json
import tempfile
import unittest
from unittest.mock import patch
from safetensors.numpy import save_file

import jax
from jax import export
import jax.numpy as jnp
import numpy as np
import torch

from ganesh_core.model import GaneshConfig as TorchConfig, GaneshLM
from ganesh_core.tokenizer import GaneshTokenizer
from ganesh_core.trainer import PackedSFTDataset as TorchPackedSFT, PretrainShardDataset as TorchDataset, SFTConversationDataset
from . import checkpoint
from .data import PackedSFTShardDataset, PretrainShardDataset
from .model import GaneshConfig, make_loss
from .pack_sft import pack_sft_directory
from .tpu_campaign import TPUSafetyError, build_parser as build_campaign_parser, cmd_plan, cmd_watchdog, new_ledger, remaining_budget_seconds, save_ledger
from .trainer import build_trainable_mask, main, make_eval_step, make_optimizer, make_step, normalize_totals, parse_args, parse_layer_indices, shard_signature


class TestTPUs(unittest.TestCase):
    def test_windows(self):
        with tempfile.TemporaryDirectory() as d:
            rows = [32759, 12, 13, 32759, 14, 15, 32767, 32767, 32759]
            for i, size in enumerate((18, 17)):
                np.array((rows * 2)[:size], dtype="<u2").tofile(Path(d) / f"{i}.u16")
            data = PretrainShardDataset(d, 8)
            ref = TorchDataset(d, 8)
            self.assertEqual(len(data), len(ref))
            for i in range(len(ref)):
                for key, x in data.batch([i]).items():
                    np.testing.assert_array_equal(x[0], ref[i][key].numpy())
            index = data.permutation(42, len(data))
            self.assertEqual(sorted(map(index, range(len(data)))), list(range(len(data))))
            with self.assertRaisesRegex(ValueError, "Zero replay"):
                data.permutation(42, len(data) + 1)

    def test_cli_default(self):
        args = parse_args(["--init-from", "base", "--data-dir", "data", "--steps", "1"])
        self.assertFalse(args.train)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(["--init-from", "base", "--data-dir", "data", "--steps", "1",
                        "--output-dir", "out", "--tr"])

    def test_resume_preflight(self):
        with tempfile.TemporaryDirectory() as d, patch.object(
                checkpoint, "inspect_model", return_value=GaneshConfig(n_layer=1, d_model=128, n_heads=2, n_kv_heads=1, ffn_dim=256, vocab_size=512)):
            root = Path(d)
            paths = [root / split / "data.u16" for split in ("train", "val")]
            for p in paths:
                p.parent.mkdir()
                np.arange(129 * 4, dtype="<u2").tofile(p)
            args = ["--resume", d, "--data-dir", d, "--seq-len", "128",
                    "--steps", "4", "--accum", "1", "--output-dir", str(root / "out")]
            spec = dict(steps=4, seq_len=128, batch_size=1, accum=1, seed=42, lr=5e-5,
                        warmup=0, decay=1, shards=shard_signature(root, paths))
            (root / "metadata.json").write_text(json.dumps(
                dict(step=2, tokens_seen=256, spec=spec)))
            cfg = checkpoint.inspect_model(root)
            shapes = {k: jax.ShapeDtypeStruct(v, jnp.float32) for k, v in cfg.shapes().items()}
            template = jax.eval_shape(make_optimizer(4, 0, 1, 5e-5).init, shapes)
            arrays = {str(i): np.full(x.shape, 2, x.dtype)
                      for i, x in enumerate(jax.tree.leaves(template))}
            save_file(arrays, root / "optimizer.safetensors")
            with self.assertRaisesRegex(ValueError, "counter"):
                checkpoint.inspect_optimizer(root, template, 3)
            with contextlib.redirect_stdout(io.StringIO()) as log:
                main(args)
            self.assertEqual(json.loads(log.getvalue())["start_step"], 2)
            self.assertFalse((root / "out").exists())
            with self.assertRaisesRegex(ValueError, "matching TPU"):
                main(args + ["--seed", "16"])
            with paths[0].open("r+b") as f:
                f.write(b"ab")
            with self.assertRaisesRegex(ValueError, "matching TPU"):
                main(args)
            (root / "manifest.json").write_text('{"seq_len": 4096}')
            with self.assertRaisesRegex(ValueError, "manifest"):
                main(args)

    def test_forward_and_checkpoint(self):
        torch.manual_seed(12)
        cfg = GaneshConfig(n_layer=1, d_model=256, n_heads=4, n_kv_heads=1, ffn_dim=512)
        model = GaneshLM(TorchConfig(**vars(cfg))).eval()
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            model.save_pretrained(root)
            checkpoint.inspect_model(root, cfg)
            params = checkpoint.read_arrays(root / "model.safetensors")
            x = np.arange(257, dtype="<u2")
            x[[0, 97, 183]] = 32759
            x.tofile(root / "tokens.u16")
            batch = PretrainShardDataset(root, 256).batch([0])
            with torch.no_grad():
                _, ref = model(**{k: v.long()[None]
                                  for k, v in TorchDataset(root, 256)[0].items()})
            forward = jax.jit(make_loss(cfg, 256, interpret=True, dtype=jnp.float32))
            value, count = forward(params, batch)
            self.assertEqual(int(count), 254)
            self.assertAlmostEqual(float(value / count), float(ref), places=4)
            # Future input changes cannot alter the loss on earlier fixed targets.
            prefix = {k: v.copy() for k, v in batch.items()}
            prefix["labels"][:, 63:] = -100
            original = forward(params, prefix)[0]
            prefix["input_ids"][:, 63:] = 32
            self.assertAlmostEqual(float(original), float(forward(params, prefix)[0]), places=5)
            batch["labels"][:, :97] = -100
            before = forward(params, batch)[0]
            batch["input_ids"][0, :97] = 77
            self.assertAlmostEqual(float(before), float(forward(params, batch)[0]), places=5)
            opt = make_optimizer(20, 2, 5, 5e-5)
            # Distinct synthetic moments expose reordering that all-zero values hide.
            leaves, tree = jax.tree.flatten(opt.init(params))
            state = jax.tree.unflatten(tree, [jnp.full_like(v, i + 1 if v.ndim else 3)
                                              for i, v in enumerate(leaves)])
            path = checkpoint.save(root, cfg, params, state, {"step": 3})
            restored = checkpoint.restore_optimizer(path, jax.eval_shape(opt.init, params))
            for a, b in zip(jax.tree.leaves(state), jax.tree.leaves(restored), strict=True):
                np.testing.assert_array_equal(a, b)
            exported = GaneshLM.from_pretrained(path)
            for a, b in zip(model.parameters(), exported.parameters(), strict=True):
                self.assertTrue(torch.equal(a, b))

    def test_abstract_tpu_step(self):
        cfg = GaneshConfig()
        params = {k: jax.ShapeDtypeStruct(v, jnp.float32) for k, v in cfg.shapes().items()}
        batch = dict.fromkeys(("input_ids", "pos_ids", "doc_ids", "labels"),
                              jax.ShapeDtypeStruct((64, 1, 4096), jnp.int32))
        opt = make_optimizer(100, 10, 25, 5e-5)
        step = make_step(make_loss(cfg, 4096), opt)
        state = jax.eval_shape(opt.init, params)
        result = jax.eval_shape(step, params, state, batch)
        self.assertEqual(result[0], params)
        self.assertEqual(result[2].shape, ())
        self.assertEqual(export.export(step, platforms=("tpu",))(params, state, batch).platforms,
                         ("tpu",))

    def test_packed_sft_parity_and_bf16_export(self):
        torch.manual_seed(19)
        cfg = GaneshConfig(n_layer=1, d_model=256, n_heads=4, n_kv_heads=1, ffn_dim=512)
        model = GaneshLM(TorchConfig(**vars(cfg))).eval()
        tok = GaneshTokenizer()
        sample_rows = [
            {
                "tools": [{"name": "python_stem_exec", "description": "Run Python", "parameters": {"type": "object"}}],
                "messages": [
                    {"role": "system", "content": "Operational STEM assistant."},
                    {"role": "user", "content": "Compute 12 * 15."},
                    {"role": "assistant", "thought": "Use tool.", "tool_call": {"name": "python_stem_exec", "arguments": {"code": "print(12*15)"}}},
                    {"role": "tool", "name": "python_stem_exec", "content": "180"},
                    {"role": "assistant", "thought": "Tool returned 180.", "content": "The answer is \\boxed{180}."},
                ],
            },
            {
                "messages": [
                    {"role": "system", "content": "Concise CoT."},
                    {"role": "user", "content": "Solve 3x = 21."},
                    {"role": "assistant", "thought": "Divide by 3.", "content": "\\boxed{7}"},
                ],
            },
        ]
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            raw_dir = root / "raw_sft"
            raw_dir.mkdir()
            for sp in ("train", "val"):
                with (raw_dir / f"{sp}.jsonl").open("w", encoding="utf-8") as fh:
                    for r in sample_rows:
                        fh.write(json.dumps(r) + "\n")
            packed_dir = root / "packed_sft"
            manifest = pack_sft_directory(raw_dir, packed_dir, seq_len=256, seed=42)
            self.assertEqual(manifest["mode"], "sft")

            jax_sft = PackedSFTShardDataset(packed_dir / "train", 256)
            ref_sft = TorchPackedSFT(SFTConversationDataset(raw_dir / "train.jsonl", tok, 256), 256, seed=42)
            self.assertEqual(len(jax_sft), len(ref_sft))
            jb = jax_sft.batch([0])
            rb = ref_sft[0]
            for key in ("input_ids", "labels", "pos_ids", "doc_ids"):
                np.testing.assert_array_equal(jb[key][0], np.asarray(rb[key], dtype=np.int32))

            # Verify SFT loss parity and multi-epoch preflight
            model.save_pretrained(root / "ckpt")
            params = checkpoint.read_arrays(root / "ckpt/model.safetensors")
            j_loss, j_cnt = make_loss(cfg, 256, interpret=True, dtype=jnp.float32)(params, jb)
            with torch.no_grad():
                _, pt_loss = model(**{k: torch.tensor(jb[k], dtype=torch.long) for k in jb})
            self.assertAlmostEqual(float(j_loss / j_cnt), float(pt_loss), places=4)

            with contextlib.redirect_stdout(io.StringIO()) as log:
                with patch.object(checkpoint, "inspect_model", return_value=cfg):
                    main(["--init-from", str(root / "ckpt"), "--data-dir", str(packed_dir),
                          "--mode", "sft", "--schedule", "cosine", "--allow-sft-epochs",
                          "--seq-len", "256", "--steps", "5", "--accum", "2"])
            out_pre = json.loads(log.getvalue())
            self.assertEqual(out_pre["mode"], "sft")
            self.assertEqual(out_pre["schedule"], "cosine")

            # Verify compact BF16 safetensors export round-trip (~50% size of FP32)
            bf16_dir = checkpoint.save_bf16_export(root / "bf16_out", cfg, params, {"step": 5})
            f32_bytes = (root / "ckpt/model.safetensors").stat().st_size
            bf16_bytes = (bf16_dir / "model.safetensors").stat().st_size
            self.assertLess(bf16_bytes, int(f32_bytes * 0.55))
            reloaded = GaneshLM.from_pretrained(bf16_dir, dtype=torch.bfloat16)
            ref_bf16 = model.to(dtype=torch.bfloat16)
            for p_a, p_b in zip(ref_bf16.parameters(), reloaded.parameters(), strict=True):
                self.assertTrue(torch.equal(p_a, p_b))

    def test_campaign_shape_export(self):
        cfg = GaneshConfig()
        n = jax.local_device_count()
        mesh = jax.make_mesh((n,), ("dp",)) if n > 1 else None
        rep = jax.sharding.NamedSharding(mesh, jax.sharding.PartitionSpec()) if mesh is not None else None
        dp = jax.sharding.NamedSharding(mesh, jax.sharding.PartitionSpec("dp")) if mesh is not None else None
        params = {
            k: (jax.ShapeDtypeStruct(v, jnp.float32, sharding=rep) if rep is not None else jax.ShapeDtypeStruct(v, jnp.float32))
            for k, v in cfg.shapes().items()
        }
        batches = dict.fromkeys(
            ("input_ids", "pos_ids", "doc_ids", "labels"),
            jax.ShapeDtypeStruct((32, 2, 4096), jnp.int32, sharding=dp) if dp is not None else jax.ShapeDtypeStruct((32, 2, 4096), jnp.int32),
        )
        val_batch = dict.fromkeys(
            ("input_ids", "pos_ids", "doc_ids", "labels"),
            jax.ShapeDtypeStruct((2 * n, 4096), jnp.int32, sharding=dp) if dp is not None else jax.ShapeDtypeStruct((2, 4096), jnp.int32),
        )
        opt = make_optimizer(2655, 150, 663, 2e-5, weight_decay=0.01)
        state = jax.eval_shape(opt.init, params)
        loss_fn = make_loss(cfg, 4096)
        step = make_step(loss_fn, opt, mesh=mesh)
        graph = export.export(step, platforms=("tpu",))(params, state, batches)
        self.assertEqual(graph.nr_devices, n)
        self.assertEqual(graph.platforms, ("tpu",))

        # Regression test for Bug #1: 4-chip Mosaic Pallas validation step must also export cleanly via shard_map!
        eval_step = make_eval_step(loss_fn, mesh=mesh)
        eval_graph = export.export(eval_step, platforms=("tpu",))(params, val_batch)
        self.assertEqual(eval_graph.nr_devices, n)
        self.assertEqual(eval_graph.platforms, ("tpu",))

    def test_uneven_valid_tokens(self):
        n = jax.local_device_count()
        mesh = jax.make_mesh((n,), ("dp",))
        P = jax.sharding.PartitionSpec
        def reduce_stats(data):
            loss, count, grad = data.sum(axis=0)
            return normalize_totals((loss, count, {"w": grad}), True)
        # Fixed synthetic statistics only. No optimizer step or parameter mutation.
        sample = np.tile([[20., 20., 40.], [300., 100., 500.]], (n, 1))
        sample[:n] = [20., 20., 40.]
        sample[n:] = [300., 100., 500.]
        loss, grads = jax.shard_map(reduce_stats, mesh=mesh, in_specs=P("dp"),
                                     out_specs=P())(jnp.asarray(sample))
        self.assertAlmostEqual(float(loss), 320 / 120, places=5)
        self.assertAlmostEqual(float(grads["w"]), 540 / 120, places=5)

    def test_campaign_safety(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            # Verify Cloud TPU Spot campaign safety locks & dry-run planner
            ledger_p = root / "ledger.json"
            ap = build_campaign_parser()
            with contextlib.redirect_stdout(io.StringIO()) as plan_out:
                rc = cmd_plan(ap.parse_args(["plan", "--accelerator-type", "v6e-1", "--mode", "sft",
                                             "--schedule", "cosine", "--steps", "400", "--ledger", str(ledger_p)]))
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(plan_out.getvalue())["dry_run"])

            # Live watchdog without --approve-paid-gcp MUST raise TPUSafetyError
            with self.assertRaises(TPUSafetyError):
                cmd_watchdog(ap.parse_args(["watchdog", "--ledger", str(ledger_p)]))

            # Exhausted USD hard cap MUST raise TPUSafetyError
            capped = new_ledger("v5litepod-1", 1.00, "gs://test/camp")
            capped["accrued_usd"] = 1.00
            save_ledger(ledger_p, capped)
            with self.assertRaises(TPUSafetyError):
                remaining_budget_seconds(capped)

    def test_34l_export_and_layer_freeze_zero_drift(self):
        cfg34 = GaneshConfig(n_layer=34)
        self.assertEqual(sum(int(np.prod(s)) for s in cfg34.shapes().values()), 497_100_032)
        active = parse_layer_indices("6,9,12,15,18,21,24,27,30,32")
        self.assertEqual(active, (6, 9, 12, 15, 18, 21, 24, 27, 30, 32))
        mask34 = build_trainable_mask(cfg34.shapes().keys(), active)
        params34 = {k: jax.ShapeDtypeStruct(v, jnp.float32) for k, v in cfg34.shapes().items()}
        batches34 = dict.fromkeys(("input_ids", "pos_ids", "doc_ids", "labels"),
                                  jax.ShapeDtypeStruct((32, 2, 4096), jnp.int32))
        opt34 = make_optimizer(762, 76, 190, 1e-4, weight_decay=0.01)
        state34 = jax.eval_shape(opt34.init, params34)
        step34 = make_step(make_loss(cfg34, 4096), opt34, trainable_mask=mask34)
        graph34 = export.export(step34, platforms=("tpu",))(params34, state34, batches34)
        self.assertEqual(graph34.platforms, ("tpu",))

        # Concrete CPU execution with high weight_decay=0.1 must leave frozen blocks & embeddings bit-exact
        tiny_cfg = GaneshConfig(n_layer=3, d_model=128, n_heads=2, n_kv_heads=1, ffn_dim=256, vocab_size=512)
        torch.manual_seed(7)
        tiny_model = GaneshLM(TorchConfig(**vars(tiny_cfg))).eval()
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            tiny_model.save_pretrained(root)
            orig = checkpoint.read_arrays(root / "model.safetensors")
        tiny_mask = build_trainable_mask(orig.keys(), (1,))
        tiny_opt = make_optimizer(10, 1, 2, 1e-3, weight_decay=0.1)
        tiny_state = tiny_opt.init(orig)
        tiny_step = make_step(make_loss(tiny_cfg, 128, interpret=True, dtype=jnp.float32),
                              tiny_opt, trainable_mask=tiny_mask)
        ids = np.arange(1, 129, dtype=np.int32)[None, None, :]
        lbl = np.roll(ids, -1, axis=-1)
        lbl[:, :, -1] = -100
        batch = {"input_ids": ids, "pos_ids": np.arange(128, dtype=np.int32)[None, None, :],
                 "doc_ids": np.zeros_like(ids), "labels": lbl}
        updated, _, loss_val, grad_norm = tiny_step({k: v.copy() for k, v in orig.items()}, tiny_state, batch)
        self.assertTrue(np.isfinite(float(loss_val)))
        self.assertGreater(float(grad_norm), 0.0)
        moved = 0
        for k, before in orig.items():
            after = np.asarray(updated[k])
            if k.startswith("layers.1."):
                if not np.array_equal(after, np.asarray(before)):
                    moved += 1
            else:
                np.testing.assert_array_equal(after, np.asarray(before), err_msg=f"Frozen tensor drifted: {k}")
        self.assertEqual(moved, 11)

    def test_bf16_read_arrays_and_branching_phase_spec(self):
        from .tpu_campaign import phase_spec

        tiny_cfg = GaneshConfig(n_layer=2, d_model=64, n_heads=2, n_kv_heads=1, ffn_dim=128, vocab_size=256)
        params = {k: jax.device_put(np.linspace(-0.5, 0.5, int(np.prod(shp)), dtype=np.float32).reshape(shp))
                  for k, shp in tiny_cfg.shapes().items()}
        with tempfile.TemporaryDirectory() as d:
            bf16_dir = Path(d) / "bf16_export"
            checkpoint.save_bf16_export(bf16_dir, tiny_cfg, params, {"step": 10})
            reloaded = checkpoint.read_arrays(bf16_dir / "model.safetensors")
            self.assertEqual(set(reloaded.keys()), set(params.keys()))
            for k in params:
                self.assertEqual(reloaded[k].dtype, jnp.float32)
                np.testing.assert_allclose(np.asarray(reloaded[k]), np.asarray(params[k]), atol=4e-3)

        sp = phase_spec("sft", "cosine", 100, 4096, 2, 32, 2e-5, 50, 50,
                        data="instruct_sft_v4", phase_name="instruct_sft",
                        init_from_phase="pretrain", export_bf16=True)
        self.assertEqual(sp["init_from_phase"], "pretrain")
        self.assertTrue(sp["export_bf16"])


if __name__ == "__main__":
    unittest.main()
