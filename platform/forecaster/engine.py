"""Kronos inference engine (CPU).

Wraps the vendored, unmodified Kronos `model/` package. The autoregressive sampling loop is a
re-implementation of `model.kronos.auto_regressive_inference` (same math, commit 67b630e) with four
deliberate differences, because the upstream function cannot provide them:

* per-request `torch.Generator` (deterministic per seed, safe under concurrency, no global RNG);
* returns every sample path (upstream averages them), so quantiles are possible;
* the identical lookback context is tokenised once and shared by all samples;
* a deadline is checked before every decoding step (cooperative per-request timeout).
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn.functional as F

from .download_models import PINNED, verify_files
from .schemas import PreparedInput
from .settings import Settings

CLIP = 5.0
EPS = 1e-5  # same as Kronos' predictor


def _fixed_threads() -> int:
    from .fastengine import FIXED_THREADS

    return FIXED_THREADS


class InferenceTimeout(TimeoutError):
    pass


class ModelNotReady(RuntimeError):
    pass


@dataclass
class ForecastOutput:
    mean: np.ndarray  # (pred_len, 6) denormalised, OHLC sanitised
    samples_close: np.ndarray  # (sample_count, pred_len)
    elapsed_ms: float


def _time_features(ts: np.ndarray) -> np.ndarray:
    """minute, hour, weekday, day, month (UTC), exactly the features of Kronos' calc_time_stamps."""
    s = pd.Series(pd.to_datetime(ts, unit="s"))
    return np.stack([s.dt.minute, s.dt.hour, s.dt.weekday, s.dt.day, s.dt.month], axis=1).astype(
        np.float32
    )


def _sample(
    logits: torch.Tensor, temperature: float, top_k: int, top_p: float, gen: torch.Generator
) -> torch.Tensor:
    from model.kronos import top_k_top_p_filtering  # vendored

    logits = logits / temperature
    if top_k > 0 or top_p < 1.0:
        logits = top_k_top_p_filtering(logits, top_k=top_k, top_p=top_p)
    probs = F.softmax(logits, dim=-1)
    return torch.multinomial(probs, num_samples=1, generator=gen)


@torch.inference_mode()
def generate_samples(
    tokenizer,
    model,
    x: np.ndarray,
    x_stamp: np.ndarray,
    y_stamp: np.ndarray,
    *,
    max_context: int,
    pred_len: int,
    sample_count: int,
    temperature: float,
    top_k: int,
    top_p: float,
    gen: torch.Generator,
    deadline: float | None,
    cancel: threading.Event | None = None,
) -> np.ndarray:
    """x: (1, L, 6) normalised; stamps (1, L|pred_len, 5). Returns (sample_count, pred_len, 6)."""
    xt = torch.from_numpy(x).float().clamp(-CLIP, CLIP)
    xs = torch.from_numpy(x_stamp).float()
    ys = torch.from_numpy(y_stamp).float()
    s = sample_count

    pre0, post0 = tokenizer.encode(xt, half=True)  # (1, L) each, tokenised once
    init_len = xt.size(1)
    full_stamp = torch.cat([xs, ys], dim=1).expand(s, -1, -1)

    gen_pre = pre0.new_empty(s, pred_len)
    gen_post = post0.new_empty(s, pred_len)
    pre_buf = pre0.new_zeros(s, max_context)
    post_buf = post0.new_zeros(s, max_context)
    blen = min(init_len, max_context)
    start = max(0, init_len - max_context)
    pre_buf[:, :blen] = pre0[:, start : start + blen]
    post_buf[:, :blen] = post0[:, start : start + blen]

    for i in range(pred_len):
        if cancel is not None and cancel.is_set():
            raise InferenceTimeout(f"request cancelled at step {i}/{pred_len}")
        if deadline is not None and time.monotonic() > deadline:
            raise InferenceTimeout(f"inference exceeded its deadline at step {i}/{pred_len}")
        cur = init_len + i
        win = min(cur, max_context)
        if cur <= max_context:
            in_pre, in_post = pre_buf[:, :win], post_buf[:, :win]
        else:
            in_pre, in_post = pre_buf, post_buf
        stamp = full_stamp[:, max(0, cur - max_context) : cur, :].contiguous()

        s1_logits, context = model.decode_s1(in_pre, in_post, stamp)
        sample_pre = _sample(s1_logits[:, -1, :], temperature, top_k, top_p, gen)
        s2_logits = model.decode_s2(context, sample_pre)
        sample_post = _sample(s2_logits[:, -1, :], temperature, top_k, top_p, gen)

        gen_pre[:, i] = sample_pre.squeeze(-1)
        gen_post[:, i] = sample_post.squeeze(-1)
        if cur < max_context:
            pre_buf[:, cur] = sample_pre.squeeze(-1)
            post_buf[:, cur] = sample_post.squeeze(-1)
        else:
            pre_buf.copy_(torch.roll(pre_buf, shifts=-1, dims=1))
            post_buf.copy_(torch.roll(post_buf, shifts=-1, dims=1))
            pre_buf[:, -1] = sample_pre.squeeze(-1)
            post_buf[:, -1] = sample_post.squeeze(-1)

    total = init_len + pred_len
    ctx_start = max(0, total - max_context)
    full_pre = torch.cat([pre0.expand(s, -1), gen_pre], dim=1)[:, ctx_start:total].contiguous()
    full_post = torch.cat([post0.expand(s, -1), gen_post], dim=1)[:, ctx_start:total].contiguous()
    z = tokenizer.decode([full_pre, full_post], half=True)
    return z[:, -pred_len:, :].cpu().numpy()


def _sanitize(a: np.ndarray) -> np.ndarray:
    """Model channels are independent: enforce high >= max(o,c,l), low <= min(o,c,h), vol >= 0."""
    a = a.copy()
    hi = np.maximum.reduce([a[..., 0], a[..., 1], a[..., 2], a[..., 3]])
    lo = np.minimum.reduce([a[..., 0], a[..., 1], a[..., 2], a[..., 3]])
    a[..., 1], a[..., 2] = hi, lo
    a[..., 4:] = np.maximum(a[..., 4:], 0.0)
    return a


class Engine:
    def __init__(self, settings: Settings, tokenizer, model, manifest: dict) -> None:
        self.settings = settings
        self.tokenizer = tokenizer
        self.model = model
        self.manifest = manifest
        self.fast = None  # Patch D61: the FastDecoder of the fast engine (set by `load`)
        self.fingerprint: str | None = None  # Patch D61: the numeric fingerprint (fast engine only)

    # ----------------------------------------------------------------- loading
    @classmethod
    def load(cls, settings: Settings) -> Engine:
        root = Path(settings.model_dir)
        mpath = root / "manifest.json"
        if not mpath.is_file():
            raise ModelNotReady(
                "the model files are not installed (the one-time model download is an install "
                "step, see the README)"
            )
        manifest = json.loads(mpath.read_text())
        # integrity: the manifest is only a record; the PINNED constants are the authority, and
        # the bytes on disk are re-hashed on every start (~115 MB, well under a second)
        for key, spec in PINNED.items():
            if manifest.get(key, {}).get("dir") != spec["dir"]:
                raise ModelNotReady(f"manifest {key} dir differs from the pinned one")
            if manifest.get(key, {}).get("revision") != spec["revision"]:
                raise ModelNotReady(f"manifest {key} revision differs from the pinned one")
        try:
            verify_files(root)
        except ValueError as exc:
            raise ModelNotReady(
                f"weights failed verification: {exc}; re-run the download step"
            ) from exc
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        fast = settings.engine == "fast"
        if fast:
            from .fastengine import tune_allocator

            tune_allocator()
        # Patch D61: the fast engine runs on ONE fixed thread whatever FORECASTER_THREADS says
        torch.set_num_threads(_fixed_threads() if fast else settings.threads)
        try:
            torch.set_num_interop_threads(1)
        except RuntimeError:
            pass  # already set / parallel work started
        if settings.deterministic:
            torch.use_deterministic_algorithms(True, warn_only=True)

        from model.kronos import Kronos, KronosTokenizer  # vendored

        tok = KronosTokenizer.from_pretrained(str(root / PINNED["tokenizer"]["dir"]))
        mdl = Kronos.from_pretrained(str(root / PINNED["model"]["dir"]))
        tok.eval()
        mdl.eval()
        for p in list(tok.parameters()) + list(mdl.parameters()):
            p.requires_grad_(False)
        eng = cls(settings, tok, mdl, manifest)
        if fast:
            from .fastengine import FastDecoder, fingerprint

            eng.fast = FastDecoder(tok, mdl, settings.max_context)
            eng.fingerprint = fingerprint(eng.fast)
        return eng

    @property
    def model_label(self) -> str:
        m = self.manifest["model"]
        return f"{m['repo']}@{m['revision'][:12]}"

    def info(self) -> dict:
        m, t = self.manifest["model"], self.manifest["tokenizer"]
        doc = {
            "model": m["repo"],
            "revision": m["revision"],
            "tokenizer": t["repo"],
            "tokenizer_revision": t["revision"],
            "kronos_commit": self.manifest.get("kronos_commit"),
            "context_length": self.settings.max_context,
            "torch_version": torch.__version__,
            "threads": torch.get_num_threads(),
            "interop_threads": torch.get_num_interop_threads(),
            "deterministic_algorithms": torch.are_deterministic_algorithms_enabled(),
            "limits": {
                "min_lookback": self.settings.min_lookback,
                "max_pred_len": self.settings.max_pred_len,
                "max_sample_count": self.settings.max_sample_count,
                "max_concurrency": self.settings.max_concurrency,
                "request_timeout_s": self.settings.request_timeout_s,
            },
        }
        if self.fast is not None:
            # Patch D61. `kronos_commit` is one of the seven fields an API of before D61 puts in its cache
            # keys: the suffix makes every key of an old API differ from the keys of the exact engine, so
            # fast forecasts can never be stored under today's keys. (No reader shows more than its first
            # 12 characters.) `threads` is the fixed thread count of the fast engine.
            from .fastengine import FAST_CODE_VERSION, FIXED_THREADS

            doc["kronos_commit"] = f"{doc['kronos_commit']}+{FAST_CODE_VERSION}-fast"
            doc["engine"] = "fast"
            doc["engine_version"] = FAST_CODE_VERSION
            doc["fast_threads"] = FIXED_THREADS
            doc["threads"] = FIXED_THREADS  # not the count of the thread that answers /info
            doc["fingerprint"] = self.fingerprint
        return doc

    # --------------------------------------------------------------- inference
    def forecast(
        self,
        prep: PreparedInput,
        *,
        pred_len: int,
        sample_count: int,
        temperature: float,
        top_p: float,
        top_k: int,
        seed: int,
        deadline: float | None = None,
        cancel: threading.Event | None = None,
    ) -> ForecastOutput:
        t0 = time.perf_counter()
        x = prep.x.astype(np.float32)
        mean, std = x.mean(axis=0), x.std(axis=0)
        xn = np.clip((x - mean) / (std + EPS), -CLIP, CLIP)[np.newaxis]
        x_stamp = _time_features(prep.ts)[np.newaxis]
        y_stamp = _time_features(prep.y_ts)[np.newaxis]

        gen = torch.Generator(device="cpu")
        gen.manual_seed(int(seed))
        if self.fast is not None:  # Patch D61
            out = self.fast.generate(
                xn,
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
            return self._finish(out, std, mean, t0)
        out = generate_samples(
            self.tokenizer,
            self.model,
            xn,
            x_stamp,
            y_stamp,
            max_context=self.settings.max_context,
            pred_len=pred_len,
            sample_count=sample_count,
            temperature=temperature,
            top_k=top_k,
            top_p=top_p,
            gen=gen,
            deadline=deadline,
            cancel=cancel,
        )
        return self._finish(out, std, mean, t0)

    @staticmethod
    def _finish(out: np.ndarray, std: np.ndarray, mean: np.ndarray, t0: float) -> ForecastOutput:
        paths = out.astype(np.float64) * (std + EPS) + mean  # (S, P, 6)
        if not np.all(np.isfinite(paths)):
            raise RuntimeError("model produced non-finite values")
        paths = _sanitize(paths)
        return ForecastOutput(
            mean=paths.mean(axis=0),  # Kronos' own aggregate: mean of the sample paths
            samples_close=paths[:, :, 3],
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
