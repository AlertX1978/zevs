"""Patch D61: the fast engine. A decoding loop that keeps what it has computed, on ONE fixed thread.

The `exact` engine (engine.py) is the 5.2a loop: every decoding step runs the whole context through the model
again, on `FORECASTER_THREADS` threads. This module is the other engine. It has its own numbers (they differ
from the exact engine in the last digits of almost every forecast, see the D61 document) and it must give
the SAME numbers wherever it runs: the live `POST /forecast` (main process) and every batch worker.

How it is faster. The model is causal: the hidden state of a position never changes when later positions are
added. So the first step runs the lookback once (and keeps the keys and values of every layer, and the
context rows of the cross attention), and every later step runs ONE new row (the token just sampled) against
the kept keys and values. That is 5 to 8 times less arithmetic for a 128-bar window and a horizon of 10.

One numeric set-up. Every tensor operation of a forecast (tokenizer encode, every decoding step including the
first, tokenizer decode) runs on `FIXED_THREADS` thread(s). The count is a constant of this module, not a
setting: it does not depend on `FORECASTER_THREADS`, on the CPUs the container has, or on whether the
forecast runs in the main process or in a worker. `pin_threads()` sets it at the start of every forecast in
the thread that runs it and refuses to go on when the library does not report it back.

The cross attention of Kronos rotates its keys with a table of length 1 (the rotary module builds the table
from the QUERY length, which is 1), that is position 0 for every key: cos = 1 and sin = 0, so the keys are
unchanged. This loop leaves them unchanged and says so here instead of multiplying by 1 and adding 0.

`fingerprint()` hashes the logits of every sampling call and the outputs of a fixed set of windows. Every
process computes it at start-up; they must agree (see app.py and batchpool.py).
"""

from __future__ import annotations

import hashlib
import threading
import time

import numpy as np
import torch
import torch.nn.functional as F

from . import engine as _eng
from .engine import CLIP, InferenceTimeout

FIXED_THREADS = 1
FAST_CODE_VERSION = "d61-1"  # in every cache key of the fast engine (with the fingerprint)
FINGERPRINT_VERSION = 1
RELEASE_ROWS = (
    1024  # samples x (lookback + horizon) from which the memory is trimmed after a forecast
)


class NumericSetupError(RuntimeError):
    """The thread count the fast engine needs is not the one the library reports."""


def pin_threads() -> None:
    """Set the one fixed thread count in the calling thread; refuse to go on when it did not take."""
    torch.set_num_threads(FIXED_THREADS)
    got = torch.get_num_threads()
    if got != FIXED_THREADS:
        raise NumericSetupError(f"expected {FIXED_THREADS} thread(s), the library reports {got}")


def tune_allocator() -> bool:
    """
    Give big tensors back to the system when they are freed (glibc): a fixed mmap threshold stops malloc from
    raising it after a big free, so the key / value rows of a 16-sample forecast (about 600 MB) do not stay in
    the worker for good. `release_memory()` also trims what is left. Touches memory use only, never a number
    (tensor storage is 64-byte aligned by the library either way). Returns False when it cannot be done.
    """
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6")
        return bool(libc.mallopt(-3, 4_194_304))  # M_MMAP_THRESHOLD
    except (OSError, AttributeError):
        return False


def release_memory() -> None:
    """Return the free heap to the system (after a forecast; see `tune_allocator`)."""
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def _rope(x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
    x1, x2 = x.chunk(2, dim=-1)
    return (x * cos) + (torch.cat((-x2, x1), dim=-1) * sin)


class FastDecoder:
    """One per process. Not thread-safe: one forecast at a time (the service runs one per process)."""

    def __init__(self, tokenizer, model, max_context: int) -> None:
        pin_threads()
        self.tokenizer = tokenizer
        self.model = model
        self.max_context = max_context
        # the tokenizer's rotary modules keep a cache that is shared state: one forecast at a time per process
        self._lock = threading.Lock()
        att = model.transformer[0].self_attn
        self.heads, self.head_dim = att.n_heads, att.head_dim
        cross = model.dep_layer.cross_attn
        self.x_heads, self.x_head_dim = cross.n_heads, cross.head_dim
        self.layers = len(model.transformer)
        self.d_model = model.d_model
        # the rotary table of the self attention, built once for the longest context
        rot = att.rotary
        t = torch.arange(max_context).type_as(rot.inv_freq)
        freqs = torch.einsum("i,j->ij", t, rot.inv_freq)
        emb = torch.cat((freqs, freqs), dim=-1)
        self.cos = emb.cos()[None, None, :, :].contiguous()
        self.sin = emb.sin()[None, None, :, :].contiguous()

    # ----------------------------------------------------------------------------------- rows
    def _rows(
        self, x: torch.Tensor, pos0: int, kc: list, vc: list
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """
        Run the rows `x` (S, R, d) that sit at positions `pos0 .. pos0 + R - 1` through every layer, keep
        their keys and values, and return the normalised hidden states (S, R, d). The first call has
        pos0 = 0 and R = lookback (causal attention); later calls have R = 1 and attend to every kept row.
        """
        m = self.model
        s, r, d = x.shape
        h, hd = self.heads, self.head_dim
        cos, sin = self.cos[:, :, pos0 : pos0 + r], self.sin[:, :, pos0 : pos0 + r]
        for li, layer in enumerate(m.transformer):
            attn = layer.self_attn
            xn = layer.norm1(x)
            q = attn.q_proj(xn).view(s, r, h, hd).transpose(1, 2)
            k = attn.k_proj(xn).view(s, r, h, hd).transpose(1, 2)
            v = attn.v_proj(xn).view(s, r, h, hd).transpose(1, 2)
            q, k = _rope(q, cos, sin), _rope(k, cos, sin)
            kc[li][:, :, pos0 : pos0 + r] = k
            vc[li][:, :, pos0 : pos0 + r] = v
            if pos0 == 0:
                a = F.scaled_dot_product_attention(q, k, v, is_causal=True)
            else:
                a = F.scaled_dot_product_attention(
                    q, kc[li][:, :, : pos0 + r], vc[li][:, :, : pos0 + r]
                )
            x = x + attn.out_proj(a.transpose(1, 2).reshape(s, r, d))
            x = x + layer.ffn(layer.norm2(x))
        return m.norm(x)

    def _cross(
        self,
        ctx: torch.Tensor,
        pos0: int,
        sample_pre: torch.Tensor,
        kx: torch.Tensor,
        vx: torch.Tensor,
    ) -> torch.Tensor:
        """The second-stage logits of the LAST row of `ctx` (S, R, d), given the sampled first-stage token."""
        m = self.model
        cross = m.dep_layer.cross_attn
        s, r, d = ctx.shape
        xh, xhd = self.x_heads, self.x_head_dim
        kx[:, :, pos0 : pos0 + r] = cross.k_proj(ctx).view(s, r, xh, xhd).transpose(1, 2)
        vx[:, :, pos0 : pos0 + r] = cross.v_proj(ctx).view(s, r, xh, xhd).transpose(1, 2)
        sib = m.embedding.emb_s1(sample_pre)  # (S, 1, d)
        q = cross.q_proj(sib).view(s, 1, xh, xhd).transpose(1, 2)
        o = F.scaled_dot_product_attention(q, kx[:, :, : pos0 + r], vx[:, :, : pos0 + r])
        o = cross.out_proj(o.transpose(1, 2).reshape(s, 1, d))
        x2 = m.dep_layer.norm(ctx[:, -1:] + o)
        return m.head.cond_forward(x2)[:, 0, :]

    # ----------------------------------------------------------------------------------- the loop
    @torch.inference_mode()
    def generate(
        self,
        x: np.ndarray,
        x_stamp: np.ndarray,
        y_stamp: np.ndarray,
        *,
        pred_len: int,
        sample_count: int,
        temperature: float,
        top_k: int,
        top_p: float,
        gen: torch.Generator,
        deadline: float | None,
        cancel=None,
    ) -> np.ndarray:
        """x: (1, L, 6) normalised; stamps (1, L|pred_len, 5). Returns (sample_count, pred_len, 6)."""
        with self._lock:
            return self._generate(
                x,
                x_stamp,
                y_stamp,
                pred_len=pred_len,
                sample_count=sample_count,
                temperature=temperature,
                top_k=top_k,
                top_p=top_p,
                gen=gen,
                deadline=deadline,
                cancel=cancel,
            )

    def _generate(
        self,
        x: np.ndarray,
        x_stamp: np.ndarray,
        y_stamp: np.ndarray,
        *,
        pred_len: int,
        sample_count: int,
        temperature: float,
        top_k: int,
        top_p: float,
        gen: torch.Generator,
        deadline: float | None,
        cancel=None,
    ) -> np.ndarray:
        pin_threads()
        m, tok = self.model, self.tokenizer
        xt = torch.from_numpy(x).float().clamp(-CLIP, CLIP)
        xs = torch.from_numpy(x_stamp).float()
        ys = torch.from_numpy(y_stamp).float()
        s = sample_count
        init_len = xt.size(1)
        total = init_len + pred_len
        if total > self.max_context:
            raise ValueError("lookback + horizon exceeds the model context")

        pre0, post0 = tok.encode(xt, half=True)  # (1, L) each, tokenised once
        stamp = torch.cat([xs, ys], dim=1).expand(s, -1, -1).contiguous()
        pre_buf = pre0.new_zeros(s, total)
        post_buf = post0.new_zeros(s, total)
        pre_buf[:, :init_len] = pre0
        post_buf[:, :init_len] = post0

        h, hd, xh, xhd = self.heads, self.head_dim, self.x_heads, self.x_head_dim
        kc = [torch.empty(s, h, total, hd) for _ in range(self.layers)]
        vc = [torch.empty(s, h, total, hd) for _ in range(self.layers)]
        kx = torch.empty(s, xh, total, xhd)
        vx = torch.empty(s, xh, total, xhd)

        for i in range(pred_len):
            if cancel is not None and cancel.is_set():
                raise InferenceTimeout(f"request cancelled at step {i}/{pred_len}")
            if deadline is not None and time.monotonic() > deadline:
                raise InferenceTimeout(f"inference exceeded its deadline at step {i}/{pred_len}")
            if i == 0:  # the lookback, once
                a, b = 0, init_len
            else:  # the token sampled in the step before
                a, b = init_len + i - 1, init_len + i
            e = m.embedding([pre_buf[:, a:b], post_buf[:, a:b]]) + m.time_emb(stamp[:, a:b])
            ctx = self._rows(e, a, kc, vc)
            sample_pre = _eng._sample(m.head(ctx[:, -1, :]), temperature, top_k, top_p, gen)
            s2 = self._cross(ctx, a, sample_pre, kx, vx)
            sample_post = _eng._sample(s2, temperature, top_k, top_p, gen)
            pre_buf[:, init_len + i] = sample_pre.squeeze(-1)
            post_buf[:, init_len + i] = sample_post.squeeze(-1)

        z = tok.decode([pre_buf, post_buf], half=True)
        out = z[:, -pred_len:, :].cpu().numpy()
        del kc, vc, kx, vx
        if s * total >= RELEASE_ROWS:  # a big forecast: hand its memory back (see `tune_allocator`)
            release_memory()
        return out


# ---------------------------------------------------------------------------------- the fingerprint
# (lookback, horizon, samples, T, top_k, top_p): both stages, several lengths, several sample counts, the
# sampling filters and a window that fills the context. Seconds on one thread, not minutes.
FINGERPRINT_CASES = (
    (128, 10, 1, 1.0, 0, 0.9),
    (40, 6, 2, 1.0, 0, 0.9),
    (250, 4, 3, 0.7, 20, 0.9),
    (16, 2, 1, 1.0, 0, 1.0),
    (97, 5, 5, 1.3, 0, 0.6),
    (500, 12, 1, 1.0, 5, 0.9),
    (
        100,
        24,
        16,
        1.0,
        0,
        0.9,
    ),  # the largest sample count and a longer horizon (the shapes of heavy forecasts)
)


_REC_LOCAL = threading.local()  # the recorder that is active in the calling thread (None = none)
_REC_LOCK = threading.Lock()
_REAL_SAMPLE: list = []  # [engine._sample as it was before the dispatcher was installed]


def _dispatching_sample(logits, temperature, top_k, top_p, gen):
    """Installed in place of `engine._sample`: records only in the thread that opened a recorder, and
    passes every other thread (a live forecast next to a fork's fingerprint, Patch K2) straight through."""
    rec = getattr(_REC_LOCAL, "rec", None)
    if rec is None:
        return _REAL_SAMPLE[0](logits, temperature, top_k, top_p, gen)
    return rec._record(logits, temperature, top_k, top_p, gen)


def _install_dispatcher() -> None:
    with _REC_LOCK:
        if not _REAL_SAMPLE:
            _REAL_SAMPLE.append(_eng._sample)
            _eng._sample = _dispatching_sample


class SamplingRecorder:
    """
    Records the input of every sampling call (the raw logits) of both engines: they all sample through
    `engine._sample`. A context manager. Patch K2: it records only the calls of the thread that entered it
    (the first use puts one dispatcher in place of `engine._sample`, which stays), so a fork's fingerprint
    can be computed while another forecast runs in the same process, and the recorded digest is the same
    as before. `digest` chains SHA-256 over every call's logits bytes; with `keep=True` the logits
    themselves are kept too (`calls`), with `tokens=True` the sampled token ids (`tokens`).
    """

    def __init__(self, keep: bool = False, tokens: bool = False) -> None:
        self.keep = keep
        self.keep_tokens = tokens
        self.tokens: list[np.ndarray] = []  # the token ids every call returned (with `tokens=True`)
        self.calls: list[torch.Tensor] = []
        self.count = 0
        self._h = hashlib.sha256()
        self._outer = None

    def _record(self, logits, temperature, top_k, top_p, gen):
        data = logits.detach().contiguous()
        self._h.update(np.asarray(data.shape, dtype=np.int64).tobytes())
        self._h.update(data.numpy().tobytes())
        self.count += 1
        if self.keep:
            self.calls.append(data.clone())
        out = _REAL_SAMPLE[0](logits, temperature, top_k, top_p, gen)
        if self.keep_tokens:
            self.tokens.append(out.detach().reshape(-1).numpy().astype(np.int32))
        return out

    def __enter__(self) -> SamplingRecorder:
        _install_dispatcher()
        self._outer = getattr(_REC_LOCAL, "rec", None)
        _REC_LOCAL.rec = self
        return self

    def __exit__(self, *_exc) -> None:
        _REC_LOCAL.rec = self._outer

    def add_output(self, out: np.ndarray) -> None:
        """Fold the final arrays of a forecast into the digest."""
        data = np.ascontiguousarray(out)
        self._h.update(np.asarray(data.shape, dtype=np.int64).tobytes())
        self._h.update(data.tobytes())

    @property
    def digest(self) -> str:
        return self._h.hexdigest()


def window_inputs(
    lookback: int, horizon: int, seed: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """A deterministic normalised window and its stamps (what the fingerprint and some tests use)."""
    rng = np.random.default_rng(seed)
    ts = 1_760_000_000 + 300 * np.arange(lookback + horizon, dtype=np.int64)
    x = np.clip(rng.normal(0, 1, (1, lookback, 6)), -CLIP, CLIP).astype(np.float32)
    xs = _eng._time_features(ts[:lookback])[np.newaxis]
    ys = _eng._time_features(ts[lookback:])[np.newaxis]
    return x, xs, ys


def fingerprint(decoder: FastDecoder, cases=FINGERPRINT_CASES) -> str:
    """
    The numeric fingerprint of this process: a SHA-256 over the logits of every sampling call and the output
    arrays of `cases`. A broken loop, another thread count, another library build or another CPU
    instruction path gives another value.
    """
    h = hashlib.sha256()
    h.update(f"d61-fingerprint-{FINGERPRINT_VERSION}".encode())
    for n, (lookback, horizon, samples, temp, top_k, top_p) in enumerate(cases):
        x, xs, ys = window_inputs(lookback, horizon, 6100 + n)
        gen = torch.Generator(device="cpu")
        gen.manual_seed(6100 + n)
        with SamplingRecorder() as rec:
            out = decoder.generate(
                x,
                xs,
                ys,
                pred_len=horizon,
                sample_count=samples,
                temperature=temp,
                top_k=top_k,
                top_p=top_p,
                gen=gen,
                deadline=None,
            )
            rec.add_output(out)
        h.update(rec.digest.encode())
    return h.hexdigest()
