"""Clean 360.8M-parameter dense causal Transformer (`GaneshLM`) from scratch.

Architecture:
- 24 layers, `d_model=1024`, `n_heads=16` (`head_dim=64`), `n_kv_heads=4` (4:1 GQA)
- QK-RMSNorm for BF16 pretraining stability without logit-softcap gradient dead-zones
- SwiGLU feed-forward network (`ffn_dim=3584`)
- RoPE (`theta=100,000`) across full `max_seq_len=4096` causal context in every layer
- Tied token embeddings and LM head (`vocab_size=32,768`) -> 90.7% active compute weights
- Intra-document causal masking (`doc_ids` + `pos_ids`) with CUDA `flex_attention` block-mask fast-path
- Native KV-cache incremental decoding and `safetensors` serialization
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import sysconfig
from typing import Any, Sequence

from safetensors.torch import load_file, save_file
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.checkpoint import checkpoint as grad_ckpt

from ganesh_core import VOCAB_SIZE
from ganesh_core.tokenizer import IGNORE_INDEX


@dataclass
class GaneshConfig:
    vocab_size: int = VOCAB_SIZE
    d_model: int = 1024
    n_layer: int = 24
    n_heads: int = 16
    n_kv_heads: int = 4
    ffn_dim: int = 3584
    max_seq_len: int = 4096
    rope_theta: float = 100_000.0
    norm_eps: float = 1e-6
    tie_embeddings: bool = True

    @property
    def head_dim(self) -> int:
        return self.d_model // self.n_heads


class RMSNorm(nn.Module):
    def __init__(self, dim: int, eps: float = 1e-6) -> None:
        super().__init__()
        self.eps = eps
        self.weight = nn.Parameter(torch.ones(dim))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return F.rms_norm(x, (x.size(-1),), self.weight.to(x.dtype), self.eps)


def precompute_rope(head_dim: int, max_seq_len: int, theta: float, device: torch.device) -> tuple[torch.Tensor, torch.Tensor]:
    freqs = 1.0 / (theta ** (torch.arange(0, head_dim, 2, dtype=torch.float32, device=device) / head_dim))
    positions = torch.arange(max_seq_len, dtype=torch.float32, device=device)
    angles = torch.outer(positions, freqs)
    return angles.cos()[None, None, :, :], angles.sin()[None, None, :, :]


def apply_rope(x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
    # x: (B, H, T, D)
    half = x.size(-1) // 2
    x1, x2 = x[..., :half], x[..., half:]
    c = cos[:, :, : x.size(2), :]
    s = sin[:, :, : x.size(2), :]
    y1 = x1.float() * c - x2.float() * s
    y2 = x1.float() * s + x2.float() * c
    return torch.cat((y1, y2), dim=-1).type_as(x)


KVCacheEntry = tuple[torch.Tensor, torch.Tensor]
_CUDA_FLEX_CACHE: dict[str, Any] = {}


def _get_cuda_flex_attention() -> tuple[Any, Any] | None:
    if "state" in _CUDA_FLEX_CACHE:
        return _CUDA_FLEX_CACHE["state"]
    inc_dir = sysconfig.get_paths().get("include", "")
    if not inc_dir or not (Path(inc_dir) / "Python.h").is_file():
        # Triton JIT requires Python.h; skip cleanly to Cutlass Memory-Efficient SDPA on minimal images.
        _CUDA_FLEX_CACHE["state"] = None
        return None
    try:
        from torch.nn.attention.flex_attention import create_block_mask, flex_attention

        compiled_flex = torch.compile(flex_attention)
        _CUDA_FLEX_CACHE["state"] = (compiled_flex, create_block_mask)
    except Exception:
        _CUDA_FLEX_CACHE["state"] = None
    return _CUDA_FLEX_CACHE["state"]


def _extract_doc_segments(doc_ids: torch.Tensor) -> list[list[tuple[int, int, bool]]]:
    """Extract contiguous `(start, end, is_valid_doc)` spans per batch row so each span dispatches
    native causal FlashAttention-2 (`attn_mask=None, is_causal=True, enable_gqa=True`) with zero
    cross-document bleed, zero upper-triangular FLOPs, and zero `T x T` mask allocation.
    """
    bsz, seq_len = doc_ids.shape
    docs_cpu = doc_ids.detach().cpu()
    segments_by_b: list[list[tuple[int, int, bool]]] = []
    for b in range(bsz):
        row = docs_cpu[b]
        if seq_len == 0:
            segments_by_b.append([])
            continue
        changes = torch.nonzero(row[1:] != row[:-1], as_tuple=False).flatten().tolist()
        bounds = [0] + [c + 1 for c in changes] + [seq_len]
        segments_by_b.append([(s0, s1, int(row[s0].item()) >= 0) for s0, s1 in zip(bounds[:-1], bounds[1:])])
    return segments_by_b


class CausalGQA(nn.Module):
    def __init__(self, cfg: GaneshConfig) -> None:
        super().__init__()
        if cfg.d_model % cfg.n_heads != 0 or cfg.n_heads % cfg.n_kv_heads != 0:
            raise ValueError("Invalid head geometry for GQA")
        self.n_heads = cfg.n_heads
        self.n_kv_heads = cfg.n_kv_heads
        self.head_dim = cfg.head_dim
        self.wq = nn.Linear(cfg.d_model, cfg.n_heads * self.head_dim, bias=False)
        self.wk = nn.Linear(cfg.d_model, cfg.n_kv_heads * self.head_dim, bias=False)
        self.wv = nn.Linear(cfg.d_model, cfg.n_kv_heads * self.head_dim, bias=False)
        self.wo = nn.Linear(cfg.n_heads * self.head_dim, cfg.d_model, bias=False)
        self.q_norm = RMSNorm(self.head_dim, cfg.norm_eps)
        self.k_norm = RMSNorm(self.head_dim, cfg.norm_eps)

    def forward(
        self,
        x: torch.Tensor,
        cos: torch.Tensor,
        sin: torch.Tensor,
        kv_cache: KVCacheEntry | None = None,
        attn_mask: torch.Tensor | None = None,
        flex_block_mask: Any = None,
        doc_segments: list[list[tuple[int, int, bool]]] | None = None,
    ) -> tuple[torch.Tensor, KVCacheEntry | None]:
        bsz, seq_len, _ = x.shape
        q = self.q_norm(self.wq(x).view(bsz, seq_len, self.n_heads, self.head_dim)).transpose(1, 2)
        k = self.k_norm(self.wk(x).view(bsz, seq_len, self.n_kv_heads, self.head_dim)).transpose(1, 2)
        v = self.wv(x).view(bsz, seq_len, self.n_kv_heads, self.head_dim).transpose(1, 2)

        q = apply_rope(q, cos, sin)
        k = apply_rope(k, cos, sin)

        if kv_cache is not None:
            prev_k, prev_v = kv_cache
            k = torch.cat((prev_k, k), dim=2)
            v = torch.cat((prev_v, v), dim=2)
            new_cache: KVCacheEntry | None = (k, v)
            is_causal = False
            if attn_mask is None and seq_len > 1:
                total_len = k.size(2)
                offset = total_len - seq_len
                row_idx = torch.arange(seq_len, device=x.device).unsqueeze(1) + offset
                col_idx = torch.arange(total_len, device=x.device).unsqueeze(0)
                attn_mask = col_idx <= row_idx
        else:
            new_cache = None
            is_causal = attn_mask is None

        use_gqa = self.n_heads != self.n_kv_heads
        if doc_segments is not None and kv_cache is None:
            rep = self.n_heads // self.n_kv_heads
            row_outs: list[torch.Tensor] = []
            for b, segs in enumerate(doc_segments):
                if len(segs) == 1 and segs[0][2]:
                    row_outs.append(
                        F.scaled_dot_product_attention(
                            q[b : b + 1], k[b : b + 1], v[b : b + 1], attn_mask=None, is_causal=True, enable_gqa=use_gqa
                        )
                    )
                    continue
                chunks: list[torch.Tensor] = []
                for s0, s1, is_valid in segs:
                    if is_valid:
                        chunks.append(
                            F.scaled_dot_product_attention(
                                q[b : b + 1, :, s0:s1, :],
                                k[b : b + 1, :, s0:s1, :],
                                v[b : b + 1, :, s0:s1, :],
                                attn_mask=None,
                                is_causal=True,
                                enable_gqa=use_gqa,
                            )
                        )
                    else:
                        v_pad = v[b : b + 1, :, s0:s1, :]
                        chunks.append(v_pad.repeat_interleave(rep, dim=1) if use_gqa else v_pad)
                row_outs.append(torch.cat(chunks, dim=2))
            y = torch.cat(row_outs, dim=0)
            y = y.transpose(1, 2).contiguous().view(bsz, seq_len, self.n_heads * self.head_dim)
            return self.wo(y), new_cache
        if flex_block_mask is not None and kv_cache is None:
            flex_pair = _get_cuda_flex_attention()
            if flex_pair is not None:
                compiled_flex, _ = flex_pair
                try:
                    y = compiled_flex(q, k, v, block_mask=flex_block_mask, enable_gqa=use_gqa)
                    y = y.transpose(1, 2).contiguous().view(bsz, seq_len, self.n_heads * self.head_dim)
                    return self.wo(y), new_cache
                except Exception:
                    _CUDA_FLEX_CACHE["state"] = None
                    if attn_mask is None:
                        is_causal = True

        # CUDA Cutlass Memory-Efficient Attention requires q.heads == k.heads and float bias mask when attn_mask is set;
        # without this, enable_gqa=True + bool attn_mask falls back to unfused Math SDPA (4 GiB/layer at T=4096).
        sdpa_mask = attn_mask
        if sdpa_mask is not None and use_gqa:
            rep = self.n_heads // self.n_kv_heads
            k = k.repeat_interleave(rep, dim=1)
            v = v.repeat_interleave(rep, dim=1)
            use_gqa = False
        if sdpa_mask is not None and sdpa_mask.dtype == torch.bool and q.device.type == "cuda":
            sdpa_mask = torch.zeros(sdpa_mask.shape, dtype=q.dtype, device=q.device).masked_fill(
                ~sdpa_mask, float("-inf")
            )

        y = F.scaled_dot_product_attention(
            q,
            k,
            v,
            attn_mask=sdpa_mask,
            is_causal=is_causal if sdpa_mask is None else False,
            enable_gqa=use_gqa,
        )
        y = y.transpose(1, 2).contiguous().view(bsz, seq_len, self.n_heads * self.head_dim)
        return self.wo(y), new_cache


class SwiGLU(nn.Module):
    def __init__(self, cfg: GaneshConfig) -> None:
        super().__init__()
        self.w_gate = nn.Linear(cfg.d_model, cfg.ffn_dim, bias=False)
        self.w_up = nn.Linear(cfg.d_model, cfg.ffn_dim, bias=False)
        self.w_down = nn.Linear(cfg.ffn_dim, cfg.d_model, bias=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.w_down(F.silu(self.w_gate(x)) * self.w_up(x))


class TransformerBlock(nn.Module):
    def __init__(self, cfg: GaneshConfig) -> None:
        super().__init__()
        self.attn_norm = RMSNorm(cfg.d_model, cfg.norm_eps)
        self.attn = CausalGQA(cfg)
        self.ffn_norm = RMSNorm(cfg.d_model, cfg.norm_eps)
        self.ffn = SwiGLU(cfg)

    def forward(
        self,
        x: torch.Tensor,
        cos: torch.Tensor,
        sin: torch.Tensor,
        kv_cache: KVCacheEntry | None = None,
        attn_mask: torch.Tensor | None = None,
        flex_block_mask: Any = None,
        doc_segments: list[list[tuple[int, int, bool]]] | None = None,
    ) -> tuple[torch.Tensor, KVCacheEntry | None]:
        attn_out, new_cache = self.attn(
            self.attn_norm(x),
            cos,
            sin,
            kv_cache=kv_cache,
            attn_mask=attn_mask,
            flex_block_mask=flex_block_mask,
            doc_segments=doc_segments,
        )
        x = x + attn_out
        x = x + self.ffn(self.ffn_norm(x))
        return x, new_cache


class GaneshLM(nn.Module):
    """~360.8M dense foundational language model (100% own weights, random init)."""

    def __init__(self, config: GaneshConfig | None = None) -> None:
        super().__init__()
        self.config = config or GaneshConfig()
        if self.config.d_model <= 0:
            raise ValueError("Invalid d_model")
        self.tok_embeddings = nn.Embedding(self.config.vocab_size, self.config.d_model)
        self.layers = nn.ModuleList([TransformerBlock(self.config) for _ in range(self.config.n_layer)])
        self.norm = RMSNorm(self.config.d_model, self.config.norm_eps)
        self.lm_head = nn.Linear(self.config.d_model, self.config.vocab_size, bias=False)
        if self.config.tie_embeddings:
            self.lm_head.weight = self.tok_embeddings.weight
        self._rope_cache: dict[tuple[int, torch.device], tuple[torch.Tensor, torch.Tensor]] = {}
        self.gradient_checkpointing: bool = False
        self.reset_parameters()

    def reset_parameters(self) -> None:
        std = 0.02
        residual_std = std / math.sqrt(2.0 * self.config.n_layer)
        with torch.no_grad():
            nn.init.normal_(self.tok_embeddings.weight, mean=0.0, std=std)
            if not self.config.tie_embeddings:
                nn.init.normal_(self.lm_head.weight, mean=0.0, std=std)
            for block in self.layers:
                nn.init.normal_(block.attn.wq.weight, mean=0.0, std=std)
                nn.init.normal_(block.attn.wk.weight, mean=0.0, std=std)
                nn.init.normal_(block.attn.wv.weight, mean=0.0, std=std)
                nn.init.normal_(block.attn.wo.weight, mean=0.0, std=residual_std)
                nn.init.normal_(block.ffn.w_gate.weight, mean=0.0, std=std)
                nn.init.normal_(block.ffn.w_up.weight, mean=0.0, std=std)
                nn.init.normal_(block.ffn.w_down.weight, mean=0.0, std=residual_std)
                block.attn_norm.weight.fill_(1.0)
                block.ffn_norm.weight.fill_(1.0)
                block.attn.q_norm.weight.fill_(1.0)
                block.attn.k_norm.weight.fill_(1.0)
            self.norm.weight.fill_(1.0)

    def parameter_summary(self) -> dict[str, int | float]:
        total = sum(p.numel() for p in self.parameters())
        emb = self.tok_embeddings.weight.numel() + (0 if self.config.tie_embeddings else self.lm_head.weight.numel())
        active_blocks = total - emb
        return {
            "total_parameters": total,
            "embedding_parameters": emb,
            "active_block_parameters": active_blocks,
            "active_ratio": round(active_blocks / max(total, 1), 4),
        }

    @torch._dynamo.disable
    def _get_rope(self, end_pos: int, device: torch.device) -> tuple[torch.Tensor, torch.Tensor]:
        cap = max(self.config.max_seq_len, end_pos)
        key = (cap, device)
        if key not in self._rope_cache:
            self._rope_cache[key] = precompute_rope(self.config.head_dim, cap, self.config.rope_theta, device)
        return self._rope_cache[key]

    def _encode_hidden(
        self,
        input_ids: torch.Tensor,
        *,
        kv_cache: list[KVCacheEntry] | None = None,
        use_cache: bool = False,
        pos_ids: torch.Tensor | None = None,
        doc_ids: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, list[KVCacheEntry]]:
        _, seq_len = input_ids.shape
        if pos_ids is not None:
            max_pos = int(pos_ids.max().item()) + 1 if pos_ids.numel() > 0 else seq_len
            cos_all, sin_all = self._get_rope(max_pos, input_ids.device)
            cos = cos_all[0, 0][pos_ids].unsqueeze(1)
            sin = sin_all[0, 0][pos_ids].unsqueeze(1)
        else:
            start_pos = kv_cache[0][0].size(2) if kv_cache else 0
            end_pos = start_pos + seq_len
            cos_all, sin_all = self._get_rope(end_pos, input_ids.device)
            cos = cos_all[:, :, start_pos:end_pos, :]
            sin = sin_all[:, :, start_pos:end_pos, :]

        doc_segments: list[list[tuple[int, int, bool]]] | None = None
        if doc_ids is not None:
            doc_segments = _extract_doc_segments(doc_ids)

        x = self.tok_embeddings(input_ids)
        next_cache: list[KVCacheEntry] = []
        use_ckpt = self.gradient_checkpointing and self.training and not use_cache and kv_cache is None
        for idx, layer in enumerate(self.layers):
            if use_ckpt:
                x = grad_ckpt(
                    lambda h, lyr=layer: lyr(h, cos, sin, doc_segments=doc_segments)[0],
                    x,
                    use_reentrant=False,
                )
                continue
            layer_cache = (
                kv_cache[idx]
                if kv_cache is not None
                else (
                    (
                        torch.empty(
                            input_ids.size(0),
                            self.config.n_kv_heads,
                            0,
                            self.config.head_dim,
                            dtype=x.dtype,
                            device=x.device,
                        ),
                        torch.empty(
                            input_ids.size(0),
                            self.config.n_kv_heads,
                            0,
                            self.config.head_dim,
                            dtype=x.dtype,
                            device=x.device,
                        ),
                    )
                    if use_cache
                    else None
                )
            )
            x, updated = layer(x, cos, sin, kv_cache=layer_cache, doc_segments=doc_segments)
            if use_cache and updated is not None:
                next_cache.append(updated)
        return self.norm(x), next_cache

    def forward(
        self,
        input_ids: torch.Tensor,
        labels: torch.Tensor | None = None,
        *,
        kv_cache: list[KVCacheEntry] | None = None,
        use_cache: bool = False,
        ignore_index: int = IGNORE_INDEX,
        pos_ids: torch.Tensor | None = None,
        doc_ids: torch.Tensor | None = None,
    ) -> torch.Tensor | tuple[torch.Tensor | None, torch.Tensor] | tuple[torch.Tensor, list[KVCacheEntry]]:
        x, next_cache = self._encode_hidden(
            input_ids, kv_cache=kv_cache, use_cache=use_cache, pos_ids=pos_ids, doc_ids=doc_ids
        )
        if labels is not None:
            flat_x = x.reshape(-1, x.size(-1))
            flat_y = labels.reshape(-1)
            valid = (flat_y != ignore_index).sum()
            if int(valid.item()) == 0:
                return None, flat_x.sum() * 0.0
            total_loss = flat_x.new_zeros((), dtype=torch.float32)
            chunk_tokens = 2048
            for start in range(0, flat_x.size(0), chunk_tokens):
                end = min(start + chunk_tokens, flat_x.size(0))
                chunk_logits = self.lm_head(flat_x[start:end]).float()
                total_loss = total_loss + F.cross_entropy(
                    chunk_logits,
                    flat_y[start:end],
                    ignore_index=ignore_index,
                    reduction="sum",
                )
            return None, total_loss / valid.to(torch.float32)
        logits = self.lm_head(x)
        if use_cache:
            return logits, next_cache
        return logits

    def sequence_logprobs(
        self,
        input_ids: torch.Tensor,
        labels: torch.Tensor,
        *,
        ignore_index: int = IGNORE_INDEX,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Return (sum_logp_per_row, valid_token_count_per_row) of shape [B] using chunked FP32 cross-entropy."""
        bsz, seq_len = input_ids.shape
        x, _ = self._encode_hidden(input_ids)
        flat_x = x.reshape(-1, x.size(-1))
        flat_y = labels.reshape(-1)
        token_nll = []
        chunk_tokens = 1024
        for start in range(0, flat_x.size(0), chunk_tokens):
            end = min(start + chunk_tokens, flat_x.size(0))
            chunk_logits = self.lm_head(flat_x[start:end]).float()
            nll = F.cross_entropy(chunk_logits, flat_y[start:end], ignore_index=ignore_index, reduction="none")
            token_nll.append(nll)
        per_tok_logp = -torch.cat(token_nll, dim=0).view(bsz, seq_len)
        valid_mask = (labels != ignore_index).to(torch.float32)
        return (per_tok_logp * valid_mask).sum(dim=-1), valid_mask.sum(dim=-1).clamp_min(1.0)

    @torch.inference_mode()
    def generate(
        self,
        prompt_ids: Sequence[int],
        *,
        max_new_tokens: int = 256,
        eos_id: int = 32760,
        temperature: float = 0.0,
        top_p: float = 0.9,
        repetition_penalty: float = 1.0,
        no_repeat_ngram_size: int = 8,
        banned_ids: Sequence[int] = (32759, 32761, 32762, 32763, 32765, 32767),
    ) -> list[int]:
        """KV-cached autoregressive generation returning newly generated token IDs."""
        device = next(self.parameters()).device
        was_training = self.training
        self.eval()
        try:
            ids = torch.tensor([list(prompt_ids)], dtype=torch.long, device=device)
            logits, cache = self.forward(ids, use_cache=True)  # type: ignore[misc]
            generated: list[int] = []
            banned = list(banned_ids)
            in_tool_call = False

            for _ in range(max_new_tokens):
                next_logits = logits[0, -1, :].float().clone()
                if banned:
                    next_logits[banned] = -float("inf")
                if not in_tool_call:
                    if repetition_penalty > 1.0 and generated:
                        seen = list(set(generated))
                        vals = next_logits[seen]
                        next_logits[seen] = torch.where(
                            vals < 0, vals * repetition_penalty, vals / repetition_penalty
                        )
                    if no_repeat_ngram_size >= 2 and len(generated) >= no_repeat_ngram_size - 1:
                        prefix = tuple(generated[-(no_repeat_ngram_size - 1):])
                        blocked = set()
                        for idx_g in range(len(generated) - no_repeat_ngram_size + 1):
                            if tuple(generated[idx_g:idx_g + no_repeat_ngram_size - 1]) == prefix:
                                blocked.add(generated[idx_g + no_repeat_ngram_size - 1])
                        if blocked:
                            next_logits[list(blocked)] = -float("inf")

                if temperature <= 0.0:
                    next_tok = int(torch.argmax(next_logits).item())
                else:
                    probs = torch.softmax(next_logits / temperature, dim=-1)
                    if 0.0 < top_p < 1.0:
                        sorted_probs, sorted_idx = torch.sort(probs, descending=True)
                        cum = torch.cumsum(sorted_probs, dim=-1)
                        mask = cum - sorted_probs > top_p
                        sorted_probs[mask] = 0.0
                        sorted_probs /= sorted_probs.sum()
                        sampled = torch.multinomial(sorted_probs.cpu(), 1).item()
                        next_tok = int(sorted_idx[int(sampled)].item())
                    else:
                        next_tok = int(torch.multinomial(probs.cpu(), 1).item())

                generated.append(next_tok)
                if next_tok == 32764:
                    in_tool_call = True
                    banned.append(32764)
                elif next_tok == 32766:
                    banned.append(32766)
                if next_tok == eos_id:
                    break
                step_in = torch.tensor([[next_tok]], dtype=torch.long, device=device)
                logits, cache = self.forward(step_in, kv_cache=cache, use_cache=True)  # type: ignore[misc]
            return generated
        finally:
            self.train(was_training)

    def save_pretrained(self, directory: Path | str, *, metadata: dict | None = None) -> Path:
        out = Path(directory)
        out.mkdir(parents=True, exist_ok=True)
        (out / "config.json").write_text(json.dumps(asdict(self.config), indent=2) + "\n", encoding="utf-8")
        if metadata is not None:
            (out / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        state = {k: v.detach().cpu().contiguous() for k, v in self.state_dict().items()}
        if self.config.tie_embeddings and "lm_head.weight" in state:
            del state["lm_head.weight"]
        save_file(state, str(out / "model.safetensors"))
        return out

    @classmethod
    def from_pretrained(cls, directory: Path | str, *, device: str | torch.device = "cpu", dtype: torch.dtype | None = None) -> "GaneshLM":
        folder = Path(directory)
        cfg = GaneshConfig(**json.loads((folder / "config.json").read_text(encoding="utf-8")))
        with torch.device("meta"):
            model = cls(cfg)
        model.to_empty(device="cpu")
        state = load_file(str(folder / "model.safetensors"), device="cpu")
        if cfg.tie_embeddings:
            state["lm_head.weight"] = state["tok_embeddings.weight"]
        model.load_state_dict(state, strict=True)
        if cfg.tie_embeddings:
            model.lm_head.weight = model.tok_embeddings.weight
        if dtype is not None:
            model = model.to(device=device, dtype=dtype)
        else:
            model = model.to(device=device)
        return model
