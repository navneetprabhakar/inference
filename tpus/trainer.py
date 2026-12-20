"""Single-chip and multi-chip data-parallel TPU pretraining & packed SFT. Defaults to read-only preflight."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import signal
import time

import jax
from jax.experimental.compilation_cache import compilation_cache as jax_cc
import jax.numpy as jnp
import numpy as np
import optax

from . import checkpoint
from .data import PackedSFTShardDataset, PretrainShardDataset
from .model import make_loss


def make_optimizer(steps, warmup, decay, lr, *, schedule_kind="wsd", weight_decay=0.1):
    # Matches ganesh_core.trainer WSD and cosine schedules (min_lr_ratio = 0.1).
    def schedule(i):
        if schedule_kind == "cosine":
            cos_prog = jnp.clip((i - warmup) / max(1, steps - warmup - 1), 0., 1.)
            post_warmup = 0.1 + 0.9 * (0.5 * (1. + jnp.cos(jnp.pi * cos_prog)))
        else:
            progress = jnp.clip((i - (steps - decay)) / max(1, decay - 1), 0., 1.)
            post_warmup = 1. - .9 * progress
        return lr * jnp.where(i < warmup, (i + 1) / max(1, warmup), post_warmup)

    return optax.chain(optax.clip_by_global_norm(1.), optax.adamw(
        schedule, b1=.9, b2=.95, eps=1e-8, weight_decay=weight_decay,
        mask=lambda tree: jax.tree.map(lambda w: w.ndim >= 2, tree)))


def normalize_totals(totals, distributed):
    if distributed:
        totals = jax.lax.psum(totals, "dp")
    total, count, grads = totals
    return total / count, jax.tree.map(lambda g: g / count, grads)


def parse_layer_indices(raw: str | None) -> tuple[int, ...] | None:
    if raw is None or not raw.strip():
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ValueError("--train-only-layers must list at least one layer index")
    indices = tuple(sorted({int(p) for p in parts}))
    if indices[0] < 0:
        raise ValueError("--train-only-layers indices must be non-negative")
    return indices


def build_trainable_mask(param_keys, active_layers: tuple[int, ...] | None) -> dict[str, bool] | None:
    if active_layers is None:
        return None
    active = set(active_layers)
    mask = {
        k: (int(k.split(".", 2)[1]) in active if k.startswith("layers.") else False)
        for k in param_keys
    }
    if not any(mask.values()):
        raise ValueError("build_trainable_mask matched zero parameter tensors")
    return mask


def make_step(loss, optimizer, *, mesh=None, trainable_mask=None):
    """Replicate weights, partition accumulation batches and reduce before clipping."""
    def update(params, state, batches):
        def accumulate(carry, batch):
            total, count, grads = carry
            (value, n), grad = jax.value_and_grad(loss, has_aux=True)(params, batch)
            return (total + value, count + n, jax.tree.map(jnp.add, grads, grad)), None

        initial = (jnp.float32(0), jnp.int32(0), jax.tree.map(jnp.zeros_like, params))
        totals, _ = jax.lax.scan(accumulate, initial, batches)
        value, grads = normalize_totals(totals, mesh is not None)
        if trainable_mask is not None:
            grads = jax.tree.map(lambda g, m: g if m else jnp.zeros_like(g), grads, trainable_mask)
        updates, state = optimizer.update(grads, state, params)
        if trainable_mask is not None:
            updates = jax.tree.map(lambda u, m: u if m else jnp.zeros_like(u), updates, trainable_mask)
        return optax.apply_updates(params, updates), state, value, optax.global_norm(grads)

    if mesh is not None:
        # Pallas lacks VMA metadata. All shard-varying results are summed above.
        P = jax.sharding.PartitionSpec
        update = jax.shard_map(update, mesh=mesh, in_specs=(P(), P(), P("dp")),
                               out_specs=P(), check_vma=False)
    return jax.jit(update, donate_argnums=(0, 1))


def make_eval_step(loss, *, mesh=None):
    """Evaluate validation batches across all chips via shard_map (required by Pallas Mosaic kernels)."""
    def eval_fn(params, batch):
        value, count = loss(params, batch)
        if mesh is not None:
            value, count = jax.lax.psum((value, count), "dp")
        return value, count

    if mesh is not None:
        P = jax.sharding.PartitionSpec
        eval_fn = jax.shard_map(eval_fn, mesh=mesh, in_specs=(P(), P("dp")),
                                out_specs=P(), check_vma=False)
    return jax.jit(eval_fn)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--init-from", type=Path)
    source.add_argument("--resume", type=Path)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--export-bf16-dir", type=Path, help="Optional compact BF16 safetensors export path on completion")
    parser.add_argument("--snapshot-uri")
    parser.add_argument("--attempt")
    parser.add_argument("--compile-cache-dir", type=Path, help="Persistent XLA compilation cache directory")
    parser.add_argument("--mode", choices=("pretrain", "sft"), default="pretrain")
    parser.add_argument("--schedule", choices=("wsd", "cosine"), default="wsd")
    parser.add_argument("--chips", type=int, default=1, help="Expected TPU chip count (1, 4, 8, or 0 for auto single-host)")
    parser.add_argument("--allow-sft-epochs", action="store_true", help="Allow >1 epoch traversal in --mode sft only")
    parser.add_argument("--train", action="store_true", help="Explicitly enable TPU updates")
    parser.add_argument("--steps", type=int, required=True, help="Total steps including resumed steps")
    parser.add_argument("--seq-len", type=int, default=4096)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--accum", type=int, default=64)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--lr", type=float, default=5e-5)
    parser.add_argument("--weight-decay", type=float, default=0.1)
    parser.add_argument("--warmup", type=int)
    parser.add_argument("--decay", type=int)
    parser.add_argument("--save-every", type=int, default=150)
    parser.add_argument("--eval-every", type=int, default=300)
    parser.add_argument("--eval-batches", type=int, default=16)
    parser.add_argument("--window-offset", type=int, default=0, help="Skip consumed permutation windows for zero-replay hot-pivot")
    parser.add_argument("--train-only-layers", help="Optional comma-separated block indices to update (freezes all other weights)")
    args = parser.parse_args(argv)
    if args.window_offset < 0 or (args.window_offset and args.mode != "pretrain"):
        parser.error("--window-offset must be >= 0 and is only supported with --mode pretrain")
    try:
        parse_layer_indices(args.train_only_layers)
    except ValueError as exc:
        parser.error(str(exc))
    if args.snapshot_uri and (not args.attempt or not args.snapshot_uri.startswith("gs://")):
        parser.error("Remote snapshots require a GCS path and attempt ID")
    if args.train and not args.output_dir:
        parser.error("--train requires --output-dir")
    if min(args.steps, args.batch_size, args.accum, args.eval_every, args.eval_batches,
           args.save_every, args.seq_len) <= 0 or not 0 < args.lr < 1 or not 0 <= args.weight_decay <= 1 or args.chips < 0:
        parser.error("Positive sizes, nonnegative --chips, and valid learning rate / weight decay are required")
    if args.chips > 0 and args.accum % args.chips != 0:
        parser.error("--accum must be divisible by --chips")
    if args.allow_sft_epochs and args.mode != "sft":
        parser.error("--allow-sft-epochs is only permitted with --mode sft")
    if args.warmup is None:
        args.warmup = min(150, args.steps // 10)
    if args.decay is None:
        args.decay = 0 if args.schedule == "cosine" else args.steps // 4
    if min(args.warmup, args.decay) < 0 or args.warmup + args.decay > args.steps:
        parser.error("Invalid warmup or decay")
    return args


def shard_signature(root, paths):
    # The same filenames and sizes can describe a different packing after a rebuild.
    signature = []
    for path in paths:
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        signature.append([str(path.relative_to(root)), path.stat().st_size, digest])
    return signature


def main(argv=None):
    a = parse_args(argv)
    source = a.resume or a.init_from
    cfg = checkpoint.inspect_model(source)
    active_layers = parse_layer_indices(a.train_only_layers)
    if active_layers is not None and active_layers[-1] >= cfg.n_layer:
        raise ValueError(f"--train-only-layers index {active_layers[-1]} >= n_layer ({cfg.n_layer})")
    if a.seq_len > cfg.max_seq_len or a.seq_len % 128:
        raise ValueError("Invalid TPU context length")
    manifest = a.data_dir / "manifest.json"
    if manifest.exists():
        m_obj = json.loads(manifest.read_text())
        if m_obj.get("seq_len", a.seq_len) != a.seq_len:
            raise ValueError("Context length differs from packed shard manifest")
        if "mode" in m_obj and m_obj["mode"] != a.mode:
            raise ValueError(f"Dataset manifest mode {m_obj['mode']!r} differs from --mode {a.mode!r}")
    ds_cls = PackedSFTShardDataset if a.mode == "sft" else PretrainShardDataset
    train = ds_cls(a.data_dir / "train", a.seq_len)
    val = ds_cls(a.data_dir / ("val" if (a.data_dir / "val").is_dir()
                               else "validation"), a.seq_len)
    span = a.batch_size * a.accum
    index = (train.permutation(a.seed, a.steps * span, allow_epochs=a.allow_sft_epochs)
             if a.mode == "sft" else train.permutation(a.seed, a.window_offset + a.steps * span))
    if len(val) < a.batch_size:
        raise ValueError("Insufficient validation data")
    spec = {k: getattr(a, k) for k in ("steps", "seq_len", "batch_size", "accum",
                                       "seed", "lr", "warmup", "decay")}
    if a.window_offset:
        spec["window_offset"] = a.window_offset
    if a.mode != "pretrain":
        spec["mode"] = a.mode
    if a.schedule != "wsd":
        spec["schedule"] = a.schedule
    if a.allow_sft_epochs:
        spec["allow_sft_epochs"] = True
    if a.weight_decay != 0.1:
        spec["weight_decay"] = a.weight_decay
    if active_layers is not None:
        spec["train_only_layers"] = list(active_layers)
    signature = shard_signature(a.data_dir, train.paths + val.paths)
    if manifest.exists():
        expected = m_obj.get("files", [])
        if expected and all(isinstance(x, dict) and "sha256" in x for x in expected):
            if sorted(signature) != sorted([x["path"], x["bytes"], x["sha256"]] for x in expected):
                raise ValueError("Shard content differs from manifest")
        if a.mode == "sft":
            for split, entry in m_obj.get("splits", {}).items():
                if "sha256" in entry:
                    actual = [sha for name, _, sha in signature if name.startswith(split + "/")]
                    if actual != [entry["sha256"]]:
                        raise ValueError(f"{split} SFT data differs from manifest")
    if a.resume or a.train:
        spec["shards"] = signature
    opt = make_optimizer(a.steps, a.warmup, a.decay, a.lr, schedule_kind=a.schedule, weight_decay=a.weight_decay)
    step, seen = 0, 0
    if a.resume:
        meta = json.loads((source / "metadata.json").read_text())
        if meta.get("spec") != spec or not (source / "optimizer.safetensors").is_file():
            raise ValueError("Resume requires matching TPU schedule, shards and optimizer")
        step, seen = meta["step"], meta["tokens_seen"]
        if not 0 <= step < a.steps or not 0 <= seen <= step * span * a.seq_len:
            raise ValueError("Invalid or already complete resume step")
        shapes = {k: jax.ShapeDtypeStruct(v, jnp.float32) for k, v in cfg.shapes().items()}
        checkpoint.inspect_optimizer(source, jax.eval_shape(opt.init, shapes), step)

    def step_batch(position):
        base_pos = a.window_offset + position * span
        batch = train.batch(index(i) for i in range(base_pos, base_pos + span))
        if not np.any(batch["labels"] != -100):
            raise ValueError(f"Step {position} has no supervised targets")
        return batch

    step_batch(step)
    print(json.dumps(dict(mode=a.mode, schedule=a.schedule, chips=a.chips,
                          train_windows=len(train), val_windows=len(val), start_step=step,
                          requested_windows=a.steps * span, input_positions=a.steps * span * a.seq_len,
                          parameters=sum(int(np.prod(s)) for s in cfg.shapes().values()),
                          preflight_only=not a.train)), flush=True)
    if not a.train:
        return
    print(json.dumps(dict(event="device_discovery", jax=jax.__version__, optax=optax.__version__)), flush=True)
    n_dev = jax.local_device_count()
    print(json.dumps(dict(event="devices", devices=list(map(str, jax.local_devices())))), flush=True)
    expected_chips = n_dev if a.chips == 0 else a.chips
    if jax.default_backend() != "tpu" or jax.process_count() != 1 or n_dev != expected_chips:
        raise RuntimeError(f"Expected {expected_chips} single-host TPU chip(s); got backend={jax.default_backend()} devices={n_dev} processes={jax.process_count()}")
    if a.accum % n_dev != 0:
        raise ValueError(f"--accum ({a.accum}) must be divisible by active TPU chips ({n_dev})")
    root = a.output_dir
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("Use a new empty output directory, including for a resume")
    if shutil.disk_usage(root).free < 34 << 30:
        raise OSError("Need space for three snapshots plus the 20 GiB free space floor")
    if a.export_bf16_dir and a.export_bf16_dir.exists():
        raise ValueError("--export-bf16-dir must not already exist")
    if a.compile_cache_dir:
        a.compile_cache_dir.mkdir(parents=True, exist_ok=True)
        jax_cc.set_cache_dir(str(a.compile_cache_dir))

    stop_state = {"stop": False}

    def _handle_preempt_signal(signum, _frame):
        stop_state["stop"] = True

    prev_term = signal.signal(signal.SIGTERM, _handle_preempt_signal)
    prev_int = signal.signal(signal.SIGINT, _handle_preempt_signal)

    params = checkpoint.read_arrays(source / "model.safetensors")
    state = (checkpoint.restore_optimizer(source, jax.eval_shape(opt.init, params))
             if a.resume else opt.init(params))
    loss = make_loss(cfg, a.seq_len)
    mesh = jax.make_mesh((n_dev,), ("dp",)) if n_dev > 1 else None
    if mesh is not None:
        replicated = jax.sharding.NamedSharding(mesh, jax.sharding.PartitionSpec())
        params, state = jax.device_put((params, state), replicated)
    trainable_mask = build_trainable_mask(cfg.shapes().keys(), active_layers)
    update = make_step(loss, opt, mesh=mesh, trainable_mask=trainable_mask)
    evaluate = make_eval_step(loss, mesh=mesh)
    eval_step_bs = n_dev * a.batch_size
    if len(val) < eval_step_bs:
        raise ValueError(f"Insufficient validation data ({len(val)}) for {n_dev}-chip eval batch ({eval_step_bs})")
    dp_sharding = jax.sharding.NamedSharding(mesh, jax.sharding.PartitionSpec("dp")) if mesh is not None else None
    compiled = None
    snapshots = []
    started, initial = time.monotonic(), seen
    while step < a.steps:
        begin = time.monotonic()
        batch = step_batch(step)
        seen += int(np.count_nonzero(batch["input_ids"] != 32767))
        batches = {k: x.reshape(a.accum, a.batch_size, a.seq_len) for k, x in batch.items()}
        if mesh is not None:
            batches = jax.device_put(batches, jax.sharding.NamedSharding(
                mesh, jax.sharding.PartitionSpec("dp")))
        if compiled is None:
            print(json.dumps(dict(event="compile_start", step=step)), flush=True)
            compiled = update.lower(params, state, batches).compile()
            print(json.dumps(dict(event="compile_complete", seconds=time.monotonic()-begin)), flush=True)
            begin = time.monotonic()
        if stop_state["stop"]:
            raise SystemExit(75)
        params, state, v_val, g_val = compiled(params, state, batches)
        value, norm = float(v_val), float(g_val)
        if not np.isfinite([value, norm]).all():
            raise FloatingPointError("Invalid update, use previous complete snapshot")
        step += 1
        metrics = dict(step=step, loss=value, grad_norm=norm, tokens_seen=seen,
                       chips=n_dev, step_seconds=time.monotonic() - begin)
        print(json.dumps(dict(event="step_complete", **metrics)), flush=True)
        if not stop_state["stop"] and (step % a.eval_every == 0 or step == a.steps):
            total = count = 0
            n_eval_calls = min(len(val), max(eval_step_bs, a.eval_batches * a.batch_size)) // eval_step_bs
            for i in range(n_eval_calls):
                start = i * eval_step_bs
                vb = val.batch(range(start, start + eval_step_bs))
                if dp_sharding is not None:
                    vb = jax.device_put(vb, dp_sharding)
                v, n = evaluate(params, vb)
                total += float(v)
                count += int(n)
            if not count or not np.isfinite(total):
                raise FloatingPointError("Invalid validation loss")
            metrics["val_loss"] = total / count
        if step % a.save_every == 0 or step == a.steps or stop_state["stop"]:
            snapshots.append(checkpoint.save(root, cfg, params, state, dict(metrics, spec=spec)))
            if a.snapshot_uri and step < a.steps:
                from .worker import publish_snapshot
                publish_snapshot(snapshots[-1], a.snapshot_uri, a.attempt)
            if len(snapshots) > 2:
                shutil.rmtree(snapshots.pop(0))
        metrics["tokens_per_sec"] = (seen - initial) / (time.monotonic() - started)
        print(json.dumps(metrics), flush=True)
        if stop_state["stop"] and step < a.steps:
            signal.signal(signal.SIGTERM, prev_term)
            signal.signal(signal.SIGINT, prev_int)
            print(json.dumps({"preempt_signal_saved_step": step}), flush=True)
            raise SystemExit(75)
    signal.signal(signal.SIGTERM, prev_term)
    signal.signal(signal.SIGINT, prev_int)
    if a.export_bf16_dir:
        checkpoint.save_bf16_export(a.export_bf16_dir, cfg, params, dict(metrics, spec=spec))


if __name__ == "__main__":
    main()
