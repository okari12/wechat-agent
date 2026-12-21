"""Optional local Chinese sentence encoder. No downloads, hub clients, Python model code or callbacks."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from ..context.excerpts import clip

# Xenova/bge-small-zh-v1.5, revision 75c43b069aac4d136ba6bc1122f995fedcfd2781.
FILES = {
    "tokenizer.json": (439125, "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"),
    "model_quantized.onnx": (24010842, "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc"),
}
# The encoder, redaction method, pooling, dimension and quantization define one vector space.
VERSION = "bge-small-zh-v1.5-75c43b0-clean1-128-cls-512-i8-v1"
DIM = 512
_INLINE_LIMIT = 128 * 1024**2


def _source(folder, name, files):
    size, _ = files[name]
    source = Path(folder) / name
    if source.is_symlink() or not source.is_file() or source.stat().st_size != size:
        raise ValueError("invalid_encoder")
    return source


def _load(folder, name, files=FILES):
    size, expected = files[name]
    with _source(folder, name, files).open("rb") as stream:
        data = stream.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("invalid_encoder")
    return data


@contextmanager
def _graph(folder, files):
    """Avoid holding another 544 MiB graph in Python while ONNX loads the large scorer."""
    name = "model_quantized.onnx"
    size, expected = files[name]
    if size <= _INLINE_LIMIT:
        yield _load(folder, name, files)
        return
    source = _source(folder, name, files)
    # Do not reopen the original path after verifying it. The private snapshot is
    # bounded and is removed as soon as ONNX Runtime has loaded the pinned graph.
    with TemporaryDirectory() as temp:
        snapshot = Path(temp) / name
        digest = hashlib.sha256()
        remaining = size
        with source.open("rb") as src, snapshot.open("xb") as dst:
            while chunk := src.read(min(1024**2, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("invalid_encoder")
                digest.update(chunk)
                dst.write(chunk)
        if remaining or digest.hexdigest() != expected:
            raise ValueError("invalid_encoder")
        yield str(snapshot)


def _session(folder, files, *, max_length, pad_id=0, pad_token="[PAD]"):
    """Load only pinned bytes. Both local models use the same bounded CPU settings."""
    import onnxruntime
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_buffer(_load(folder, "tokenizer.json", files))
    tokenizer.enable_padding(pad_id=pad_id, pad_token=pad_token)
    tokenizer.enable_truncation(max_length=max_length)
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    with _graph(folder, files) as graph:
        session = onnxruntime.InferenceSession(
            graph, sess_options=options, providers=["CPUExecutionProvider"]
        )
    return tokenizer, session


class LocalEncoder:
    version = VERSION
    dimension = DIM

    def __init__(self, folder, *, reranker=None):
        self._tokenizer, self._session = _session(folder, FILES, max_length=128)
        # Changing the second-stage scorer never invalidates stored first-stage vectors.
        self.reranker = reranker
        self._lock = Lock()

    def encode(self, passages):
        import numpy as np

        if not 0 < len(passages) <= 32:
            raise ValueError("invalid_batch")
        if not self._lock.acquire(timeout=0.25):
            raise TimeoutError("encoder_busy")
        try:
            encoded = self._tokenizer.encode_batch([clip(text, 512) for text in passages])
            inputs = {
                key: np.asarray([getattr(e, attr) for e in encoded], dtype=np.int64)
                for key, attr in (
                    ("input_ids", "ids"),
                    ("attention_mask", "attention_mask"),
                    ("token_type_ids", "type_ids"),
                )
            }
            vectors = self._session.run(["last_hidden_state"], inputs)[0][:, 0, :]
        finally:
            self._lock.release()
        if vectors.shape != (len(encoded), DIM) or not np.isfinite(vectors).all():
            raise ValueError("invalid_vectors")
        scale = np.abs(vectors).max(axis=1, keepdims=True)
        if (scale <= 0).any():
            raise ValueError("empty_vector")
        return [v.tobytes() for v in np.rint(vectors * (127 / scale)).astype(np.int8)]

    def scores(self, query, encoded):
        import numpy as np

        target = np.frombuffer(self.encode([query])[0], dtype=np.int8).astype(np.float32)
        pool = np.frombuffer(b"".join(encoded), dtype=np.int8).reshape(-1, DIM).astype(np.float32)
        norms = np.linalg.norm(pool, axis=1) * np.linalg.norm(target)
        return (np.einsum("ij,j->i", pool, target) / np.maximum(norms, 1)).tolist()
