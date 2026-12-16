"""NumPy pretrain (.u16) and packed SFT (.sft.u16) shard datasets and row samplers."""
from bisect import bisect_right
import math
from pathlib import Path
import random

import numpy as np

SFT_IGNORE_U16 = 65535


class PretrainShardDataset:
    def __init__(self, directory, seq_len):
        if seq_len < 1:
            raise ValueError("Invalid sequence length")
        self.seq_len = seq_len
        self.paths = sorted(Path(directory).rglob('*.u16'))
        self.ends = []
        self.strides = []
        self.maps = {}
        total = 0
        for path in self.paths:
            size = path.stat().st_size
            if size % 2:
                raise ValueError(f'Odd byte count in uint16 shard: {path}')
            n_tok = size // 2
            # Packed fixed-(T+1) ClimbMix shards align exact rows at stride (seq_len + 1).
            stride = (seq_len + 1) if (n_tok >= seq_len + 1 and n_tok % (seq_len + 1) == 0) else seq_len
            windows = (n_tok // (seq_len + 1)) if stride == (seq_len + 1) else max(0, (n_tok - 1) // seq_len)
            total += windows
            self.ends.append(total)
            self.strides.append(stride)
        if not total:
            raise ValueError(f'No complete token windows in {directory}')

    def __len__(self):
        return self.ends[-1]

    def __getitem__(self, index):
        if not 0 <= index < len(self):
            raise IndexError(index)
        shard = bisect_right(self.ends, index)
        if shard not in self.maps:
            self.maps[shard] = np.memmap(self.paths[shard], dtype='<u2', mode='r')
        offset = (index - (self.ends[shard - 1] if shard else 0)) * self.strides[shard]
        chunk = self.maps[shard][offset:offset + self.seq_len + 1]
        if chunk.max() >= 32768:
            raise ValueError(f"Invalid token in {self.paths[shard]}")
        return chunk

    def batch(self, indices):
        rows = np.stack([self[i] for i in indices]).astype(np.int32)
        x, y = rows[:, :-1], rows[:, 1:]
        bos, pad = x == 32759, x == 32767
        idx = np.arange(self.seq_len, dtype=np.int32)
        starts = np.maximum.accumulate(np.where(bos, idx, 0), axis=1)
        labels = np.where(pad | (y == 32759) | (y == 32767), -100, y)
        return dict(input_ids=x, labels=labels, pos_ids=np.where(pad, 0, idx - starts),
                    doc_ids=np.where(pad, -1, bos.cumsum(axis=1, dtype=np.int32)))

    def permutation(self, seed, requested):
        if not 0 < requested <= len(self):
            raise ValueError(f"Zero replay requires {requested} distinct windows, found {len(self)}")
        rng = random.Random(seed)
        stride = rng.randrange(1, len(self) + 1)
        while math.gcd(stride, len(self)) != 1:
            stride = stride % len(self) + 1
        first = rng.randrange(len(self))
        return lambda position: (position * stride + first) % len(self)


class PackedSFTShardDataset:
    """Memory-mapped packed SFT windows with exact -100 prompt masking and <bos> isolation.

    Each `*.sft.u16` file stores `(N, 2, seq_len)` little-endian uint16 values:
    - channel 0: `input_ids` in `[0, 32767]` (pad = `32767`, conversation start = `32759`)
    - channel 1: `labels_u16` in `[0, 32767]` for supervised assistant tokens, or `65535` for `-100`
    """

    def __init__(self, directory, seq_len):
        if seq_len < 1:
            raise ValueError("Invalid sequence length")
        self.seq_len = seq_len
        self.paths = sorted(Path(directory).rglob("*.sft.u16"))
        self.ends = []
        self.maps = {}
        row_bytes = 2 * seq_len * 2
        total = 0
        for path in self.paths:
            size = path.stat().st_size
            if size == 0 or size % row_bytes:
                raise ValueError(f"Invalid packed SFT shard byte size in {path}")
            total += size // row_bytes
            self.ends.append(total)
        if not total:
            raise ValueError(f"No packed SFT windows in {directory}")

    def __len__(self):
        return self.ends[-1]

    def __getitem__(self, index):
        if not 0 <= index < len(self):
            raise IndexError(index)
        shard = bisect_right(self.ends, index)
        if shard not in self.maps:
            self.maps[shard] = np.memmap(self.paths[shard], dtype="<u2", mode="r").reshape(-1, 2, self.seq_len)
        local = index - (self.ends[shard - 1] if shard else 0)
        pair = self.maps[shard][local]
        if pair[0].max() >= 32768:
            raise ValueError(f"Out-of-vocabulary input token in {self.paths[shard]}")
        bad_lbl = (pair[1] >= 32768) & (pair[1] != SFT_IGNORE_U16)
        if np.any(bad_lbl):
            raise ValueError(f"Invalid SFT label encoding in {self.paths[shard]}")
        return pair

    def batch(self, indices):
        pairs = np.stack([self[i] for i in indices])
        x = pairs[:, 0, :].astype(np.int32)
        raw_y = pairs[:, 1, :]
        bos, pad = x == 32759, x == 32767
        if np.any((~pad[:, 0]) & (~bos[:, 0])):
            raise ValueError("Packed SFT window must begin with <|bos|> (32759)")
        labels = np.where(pad | (raw_y == SFT_IGNORE_U16), -100, raw_y.astype(np.int32))
        idx = np.arange(self.seq_len, dtype=np.int32)
        starts = np.maximum.accumulate(np.where(bos, idx, 0), axis=1)
        pos_ids = np.where(pad, 0, idx - starts)
        doc_ids = np.where(pad, -1, bos.cumsum(axis=1, dtype=np.int32) - 1)
        return dict(input_ids=x, labels=labels, pos_ids=pos_ids, doc_ids=doc_ids)

    def permutation(self, seed, requested, *, allow_epochs=True):
        if requested <= 0:
            raise ValueError("Requested window count must be positive")
        if not allow_epochs and requested > len(self):
            raise ValueError(f"Zero replay requires {requested} distinct windows, found {len(self)}")
        n = len(self)
        epoch_cache = {}

        def index_fn(position):
            epoch, offset = divmod(position, n)
            if epoch not in epoch_cache:
                rng = random.Random(seed + epoch)
                stride = rng.randrange(1, n + 1)
                while math.gcd(stride, n) != 1:
                    stride = stride % n + 1
                epoch_cache[epoch] = (stride, rng.randrange(n))
            stride, first = epoch_cache[epoch]
            return (offset * stride + first) % n

        return index_fn
