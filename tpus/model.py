"""JAX port of ganesh_core.model, retaining PyTorch weight names and layout."""
from dataclasses import dataclass

import jax
import jax.numpy as jnp
from jax.experimental.pallas.ops.tpu import splash_attention as splash
import optax


@dataclass(frozen=True)
class GaneshConfig:
    vocab_size: int = 32768
    d_model: int = 1024
    n_layer: int = 24
    n_heads: int = 16
    n_kv_heads: int = 4
    ffn_dim: int = 3584
    max_seq_len: int = 4096
    rope_theta: float = 100_000.0
    norm_eps: float = 1e-6
    tie_embeddings: bool = True

    def shapes(self):
        d, f = self.d_model, self.ffn_dim
        h = d // self.n_heads
        kv = h * self.n_kv_heads
        layer = {
            "attn_norm": (d,), "ffn_norm": (d,),
            "attn.q_norm": (h,), "attn.k_norm": (h,),
            "attn.wq": (d, d), "attn.wk": (kv, d), "attn.wv": (kv, d),
            "attn.wo": (d, d), "ffn.w_up": (f, d), "ffn.w_gate": (f, d),
            "ffn.w_down": (d, f),
        }
        return {"tok_embeddings.weight": (self.vocab_size, d), "norm.weight": (d,),
                **{f"layers.{i}.{k}.weight": v for i in range(self.n_layer)
                   for k, v in layer.items()}}


_LAYER_KEYS = (
    "attn_norm", "ffn_norm", "attn.q_norm", "attn.k_norm",
    "attn.wq", "attn.wk", "attn.wv", "attn.wo",
    "ffn.w_up", "ffn.w_gate", "ffn.w_down",
)


def make_loss(cfg, length, *, interpret=False, dtype=jnp.bfloat16):
    """Create the static causal kernel once. Dynamic document IDs restrict each tile."""
    if length % 128 or not 128 <= length <= cfg.max_seq_len or not cfg.tie_embeddings:
        raise ValueError("Require tied weights and a context-aligned multiple of 128")
    h = cfg.d_model // cfg.n_heads
    mask = splash.CausalMask((length, length))
    b_sz = 512 if length % 512 == 0 else 128
    b_comp = min(256, b_sz)
    block_sizes = splash.BlockSizes(
        block_q=b_sz,
        block_kv=b_sz,
        block_kv_compute=b_comp,
        block_q_dkv=b_sz,
        block_kv_dkv=b_sz,
        block_kv_dkv_compute=b_comp,
        use_fused_bwd_kernel=True,
    )
    kernel = splash.make_splash_mha_single_device(
        splash.MultiHeadMask([mask] * cfg.n_heads), block_sizes=block_sizes, interpret=interpret)

    def attention(q, k, v, ids):
        return kernel(q * (h ** -0.5), k, v, splash.SegmentIds(ids, ids))

    def norm(x, w):
        x = x.astype(jnp.float32)
        inv = jax.lax.rsqrt(jnp.mean(x * x, -1, keepdims=True) + cfg.norm_eps)
        return (x * inv * w).astype(dtype)

    def objective(params, batch):
        ids = batch["input_ids"]
        emb = params["tok_embeddings.weight"].astype(dtype)
        x = emb[ids]
        freqs = cfg.rope_theta ** (-jnp.arange(0, h, 2, dtype=jnp.float32) / h)
        angles = batch["pos_ids"][:, None, :, None] * freqs
        cos, sin = jnp.cos(angles), jnp.sin(angles)

        def rotate(t):
            a, b = jnp.split(t, 2, axis=-1)
            return jnp.concatenate((a*cos - b*sin, b*cos + a*sin), -1).astype(dtype)

        def block(x, weights):
            def linear(z, name):
                return z @ weights[name].T

            def heads(name):
                return linear(z, "attn.w" + name).reshape(
                    x.shape[0], length, -1, h).swapaxes(1, 2)

            z = norm(x, weights["attn_norm"])
            q = rotate(norm(heads("q"), weights["attn.q_norm"]))
            k = rotate(norm(heads("k"), weights["attn.k_norm"]))
            y = jax.vmap(attention)(q, k, heads("v"), batch["doc_ids"])
            x = x + linear(y.swapaxes(1, 2).reshape(x.shape), "attn.wo")
            z = norm(x, weights["ffn_norm"])
            gated = jax.nn.silu(linear(z, "ffn.w_gate")) * linear(z, "ffn.w_up")
            return x + linear(gated, "ffn.w_down")

        # Cast 2D projection weights to compute dtype (bf16) before stacking to save 1.31 GB HBM/chip,
        # while keeping 1D RMSNorm weights in FP32 for exact scaling parity.
        stacked_layers = {
            name: jnp.stack([
                params[f"layers.{i}.{name}.weight"].astype(jnp.float32 if "norm" in name else dtype)
                for i in range(cfg.n_layer)
            ])
            for name in _LAYER_KEYS
        }
        remat_block = jax.checkpoint(block)
        x, _ = jax.lax.scan(lambda carry, w: (remat_block(carry, w), None), x, stacked_layers)
        x = norm(x, params["norm.weight"])
        labels = batch["labels"]

        # Bound logit memory while saturating 256x256 TPU MXU with 1024-token chunks when aligned.
        def chunk_loss(pair):
            hidden, target = pair
            logits = (hidden @ emb.T).astype(jnp.float32)
            ce = optax.softmax_cross_entropy_with_integer_labels(logits, jnp.maximum(target, 0))
            return jnp.where(target == -100, 0., ce).sum()

        chunk_tok = 1024 if (x.shape[0] * length) % 1024 == 0 else 128
        chunks = (x.reshape(-1, chunk_tok, cfg.d_model), labels.reshape(-1, chunk_tok))
        return jax.lax.map(jax.checkpoint(chunk_loss), chunks).sum(), (labels != -100).sum()

    return objective
