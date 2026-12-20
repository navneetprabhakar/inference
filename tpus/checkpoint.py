"""Atomic snapshots for a persistent POSIX filesystem. Keep PyTorch model exports usable."""
from dataclasses import asdict
import json
from pathlib import Path
import shutil
import struct
import tempfile

import jax
import numpy as np
from safetensors import safe_open
from safetensors.numpy import save_file

from .model import GaneshConfig


def inspect_model(path, expected=None):
    cfg = GaneshConfig(**json.loads((path / "config.json").read_text()))
    if expected is None:
        want = GaneshConfig(n_layer=cfg.n_layer) if cfg.n_layer in (24, 34) else GaneshConfig()
    else:
        want = expected
    if cfg != want:
        raise ValueError("Checkpoint architecture differs from requested model")
    with safe_open(path / "model.safetensors", framework="numpy") as f:
        if {k: tuple(f.get_slice(k).get_shape()) for k in f.keys()} != cfg.shapes():
            raise ValueError("Unexpected checkpoint tensor layout")
    return cfg


def read_arrays(path):
    path = Path(path)
    with safe_open(path, framework="numpy") as f:
        bf16_keys = [k for k in f.keys() if f.get_slice(k).get_dtype() == "BF16"]
        if not bf16_keys:
            return {k: jax.device_put(f.get_tensor(k).astype(np.float32, copy=False))
                    for k in f.keys()}
    with path.open("rb") as fh:
        hlen = struct.unpack("<Q", fh.read(8))[0]
        hdr = json.loads(fh.read(hlen).decode("utf-8"))
        data_base = 8 + hlen
        raw_mm = np.memmap(path, dtype=np.uint8, mode="r")
    out = {}
    for k, meta in hdr.items():
        if k == "__metadata__":
            continue
        s_off, e_off = meta["data_offsets"]
        buf = raw_mm[data_base + s_off : data_base + e_off]
        dt = meta["dtype"]
        shape = tuple(meta["shape"])
        if dt == "BF16":
            u32 = np.frombuffer(buf, dtype="<u2").astype(np.uint32) << np.uint32(16)
            arr = u32.view(np.float32).reshape(shape).copy()
        elif dt == "F32":
            arr = np.frombuffer(buf, dtype="<f4").reshape(shape).astype(np.float32, copy=True)
        else:
            raise ValueError(f"Unsupported tensor dtype {dt} for {k}")
        out[k] = jax.device_put(arr)
    del raw_mm
    return out


def inspect_optimizer(path, template, step):
    """Validate the layout and both Adam and LR counters without loading the moments."""
    leaves = jax.tree.leaves(template)
    with safe_open(path / "optimizer.safetensors", framework="numpy") as f:
        if set(f.keys()) != {str(i) for i in range(len(leaves))}:
            raise ValueError("Optimizer layout mismatch")
        for i, spec in enumerate(leaves):
            tensor = f.get_slice(str(i))
            expected = {np.dtype("float32"): "F32", np.dtype("int32"): "I32"}[spec.dtype]
            if tuple(tensor.get_shape()) != spec.shape or tensor.get_dtype() != expected:
                raise ValueError("Optimizer state mismatch")
            if not spec.shape and int(f.get_tensor(str(i))) != step:
                raise ValueError("Optimizer counter differs from checkpoint step")


def restore_optimizer(path, template):
    leaves, structure = jax.tree.flatten(template)
    with safe_open(path / "optimizer.safetensors", framework="numpy") as f:
        if len(f.keys()) != len(leaves):
            raise ValueError("Optimizer layout mismatch")
        restored = []
        for i, spec in enumerate(leaves):
            value = f.get_tensor(str(i))
            if value.shape != spec.shape or value.dtype != spec.dtype:
                raise ValueError("Optimizer state mismatch")
            restored.append(jax.device_put(value))
    return jax.tree.unflatten(structure, restored)


def save(root, cfg, params, optimizer, metadata):
    step = metadata["step"]
    target = root / f"step-{step:08d}"
    leaves = jax.tree.leaves(optimizer)
    size = sum(x.nbytes for x in [*params.values(), *leaves])
    if shutil.disk_usage(root).free < size + (20 << 30) + (8 << 20):
        raise OSError("Snapshot would violate the 20 GiB free space floor")
    tmp = Path(tempfile.mkdtemp(prefix=".saving-", dir=root))
    try:
        save_file(jax.device_get(params), tmp / "model.safetensors")
        arrays = {str(i): x for i, x in enumerate(jax.device_get(leaves))}
        save_file(arrays, tmp / "optimizer.safetensors")
        (tmp / "config.json").write_text(json.dumps(asdict(cfg), indent=2))
        (tmp / "metadata.json").write_text(json.dumps(metadata, indent=2))
        tmp.rename(target)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)
    return target


def _f32_to_bf16_u16(arr: np.ndarray) -> np.ndarray:
    """IEEE-754 round-to-nearest-even FP32 -> BF16 raw uint16 bits without PyTorch/ml_dtypes."""
    f32 = np.ascontiguousarray(arr, dtype=np.float32)
    u32 = f32.view(np.uint32)
    rounding = np.uint32(0x7FFF) + ((u32 >> np.uint32(16)) & np.uint32(1))
    bf16 = ((u32 + rounding) >> np.uint32(16)).astype("<u2")
    return np.where(np.isnan(f32), np.uint16(0x7FC0), bf16).astype("<u2", copy=False)


def save_bf16_export(target, cfg, params, metadata):
    """Export compact BF16 model.safetensors (~721 MB for 360.8M) compatible with PyTorch/HF."""
    target = Path(target)
    host_params = jax.device_get(params)
    est_bytes = sum(int(np.prod(v.shape)) * 2 for v in host_params.values())
    target.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(target.parent).free < est_bytes + (20 << 30) + (8 << 20):
        raise OSError("BF16 export would violate the 20 GiB free space floor")
    if target.exists():
        raise ValueError(f"BF16 export target already exists: {target}")

    header_obj = {}
    chunks = []
    offset = 0
    for key in sorted(host_params.keys()):
        bf16_u16 = _f32_to_bf16_u16(host_params[key])
        raw = bf16_u16.tobytes()
        end = offset + len(raw)
        header_obj[key] = {"dtype": "BF16", "shape": list(bf16_u16.shape), "data_offsets": [offset, end]}
        chunks.append(raw)
        offset = end
    header_bytes = json.dumps(header_obj, separators=(",", ":")).encode("utf-8")
    pad = (8 - (len(header_bytes) % 8)) % 8
    header_padded = header_bytes + (b" " * pad)

    tmp = Path(tempfile.mkdtemp(prefix=".export-bf16-", dir=target.parent))
    try:
        with (tmp / "model.safetensors").open("wb") as fh:
            fh.write(struct.pack("<Q", len(header_padded)))
            fh.write(header_padded)
            for chunk in chunks:
                fh.write(chunk)
        (tmp / "config.json").write_text(json.dumps(asdict(cfg), indent=2) + "\n")
        (tmp / "metadata.json").write_text(json.dumps(dict(metadata, export_dtype="bfloat16"), indent=2) + "\n")
        tmp.rename(target)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)
    return target
