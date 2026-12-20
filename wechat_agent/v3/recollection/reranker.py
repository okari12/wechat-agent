"""Optional second pass over a small number of already-visible, redacted messages."""

from __future__ import annotations

import math
from threading import Lock
from time import monotonic

from ..excerpts import clip
from .encoder import _session

# onnx-community/bge-reranker-v2-m3-ONNX, revision 6f5ff65298512715a1e669753bc754d2bc8f367b.
FILES = {
    "tokenizer.json": (17082900, "8bf8afbfd11306bd872018c53bfdf2e160a56f8edbcf49933324404791c148d3"),
    "model_quantized.onnx": (570727094, "912fc1215c2dbff6499700534bd8d31253af01573861abbfc43afd1fab6cce5d"),
}
TOP_K = 10
# Logits for the pinned graph, calibrated on M03 and the first colloquial set.
# Recalibrate them on model upgrades. These are not probabilities.
DIRECT = -3.5
FLOOR = -6.5
LEAD = 3.0
NEAR = 1.0


class LocalReranker:
    version = "bge-reranker-v2-m3-6f5ff65-pair-192-i8-v1"

    def __init__(self, folder):
        self._tokenizer, self._session = _session(folder, FILES, max_length=192, pad_id=1, pad_token="<pad>")
        self._lock = Lock()

    def scores(self, query, passages):
        import numpy as np

        if not 0 < len(passages) <= TOP_K:
            raise ValueError("invalid_batch")
        if not self._lock.acquire(timeout=0.05):
            raise TimeoutError("reranker_busy")
        try:
            batch = self._tokenizer.encode_batch([(query, clip(text, 512)) for text in passages])
            inputs = {
                "input_ids": np.asarray([item.ids for item in batch], dtype=np.int64),
                "attention_mask": np.asarray([item.attention_mask for item in batch], dtype=np.int64),
            }
            try:
                logits = self._session.run(["logits"], inputs)[0]
            except Exception:
                # ORT uses several native exception types. Fail back to the first pass.
                raise ValueError("scoring_failed") from None
            if logits.shape != (len(batch), 1):
                raise ValueError("invalid_scores")
            return logits[:, 0].tolist()
        finally:
            self._lock.release()


def refine(scorer, query, candidates, rows, *, deadline, baseline=()):
    """Return None on a failed pass, () when a healthy scorer rejects all candidates."""
    if not candidates or scorer is None or monotonic() >= deadline:
        return None
    ids = [seq for seq, _ in candidates[:TOP_K]]
    try:
        scores = scorer.scores(query, [rows[seq] for seq in ids])
        if (
            monotonic() >= deadline
            or len(scores) != len(ids)
            or any(type(value) not in (int, float) or not math.isfinite(value) for value in scores)
        ):
            return None
    except (ValueError, TypeError, OverflowError, RuntimeError, OSError, ImportError):
        return None
    ranked = sorted(zip(ids, scores, strict=True), key=lambda pair: pair[1], reverse=True)
    first, best = ranked[0]
    if best >= DIRECT:
        return tuple(seq for seq, score in ranked[:2] if score >= max(DIRECT, best - NEAR))
    if best < FLOOR:
        return ()
    # Short phrases can score poorly in absolute terms. Require independent support
    # before introducing a new weak hit. A single candidate has no margin.
    if first == ids[0] and len(ranked) > 1 and best - ranked[1][1] >= LEAD:
        return (first,)
    by_id = dict(ranked)
    return tuple(seq for seq in baseline if by_id[seq] >= max(FLOOR, best - NEAR))
