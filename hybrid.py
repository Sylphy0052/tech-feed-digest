"""Local multilingual retrieval. Only load inference dependencies when requested."""
from collections import OrderedDict
from functools import lru_cache
from hashlib import sha256
import sys

from setup_hybrid import HOME, MODEL, PACKAGES

SETUP = "python3 setup_hybrid.pyを実行し、アプリを再起動してください。"
BATCH_SIZE = 8
MAX_BATCHES = 1280
_passage_cache = OrderedDict()


def clear_passage_cache():
    # ANSWER_LOCK serializes searches. A concurrent deletion must also detach
    # any search still computing vectors from the previous saved state.
    global _passage_cache
    _passage_cache = OrderedDict()


@lru_cache(maxsize=1)
def encoder():
    if not PACKAGES.is_dir() or not all((HOME / file).is_file() for file in (MODEL, "tokenizer.json")):
        raise ValueError("ハイブリッド検索が未設定です。" + SETUP)
    # Keep optional dependencies isolated from the normal startup path.
    sys.path.insert(0, str(PACKAGES))
    try:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
    except (ImportError, OSError) as exc:
        raise ValueError("推論用パッケージを読み込めません。" + SETUP) from exc
    finally:
        sys.path.remove(str(PACKAGES))

    tokenizer = Tokenizer.from_file(str(HOME / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=512)
    tokenizer.enable_padding(pad_id=tokenizer.token_to_id("<pad>"), pad_token="<pad>")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    model = ort.InferenceSession(str(HOME / MODEL), options, providers=["CPUExecutionProvider"])

    def encode(texts):
        batch = tokenizer.encode_batch(texts)
        ids = np.asarray([x.ids for x in batch], dtype=np.int64)
        mask = np.asarray([x.attention_mask for x in batch], dtype=np.int64)
        hidden, = model.run(["last_hidden_state"], {
            "input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)})
        # E5 mean pooling followed by L2 normalization cancels the token count.
        pooled = (hidden * mask[:, :, None].astype(np.float32)).sum(axis=1)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        if not np.isfinite(norms).all() or (norms == 0).any():
            raise ValueError("資料のベクトルを計算できません。")
        return pooled / norms

    return encode


def vectors(texts):
    try:
        return encoder()(texts)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("ローカルで意味検索を実行できません。" + SETUP) from exc


class SearchCache:
    """One question, including both periods of a comparison."""

    def __init__(self):
        self.cache = _passage_cache
        self.used = set()
        self.displaced = {}

    def passages(self, texts):
        # Quantized inference can depend on the other inputs in the batch.
        key = tuple(sha256(text.encode()).digest() for text in texts)
        batch = self.cache.get(key)
        if batch is None:
            batch = self.displaced.get(key)
        if batch is None:
            batch = vectors(texts)
        # Pin the first distinct batches across both periods.
        if len(self.used) < MAX_BATCHES:
            self.used.add(key)
            self.cache[key] = batch
            self.cache.move_to_end(key)
            if len(self.cache) > MAX_BATCHES:
                # A new prefix may evict the very next hit in a full cache.
                old_key, old_batch = self.cache.popitem(last=False)
                self.displaced[old_key] = old_batch
        return batch


def similarities(question, rows, check, cache=None):
    if cache is None:
        cache = SearchCache()
    query = vectors(["query: " + question])[0]
    scores = []
    # New items are prepended. Keep full batches aligned with the oldest end.
    first_size = len(rows) % BATCH_SIZE or BATCH_SIZE
    for end in range(first_size, len(rows) + 1, BATCH_SIZE):
        if check is not None:
            check()
        texts = ["passage: " + row["info"] + "\n" + (row["text"] or row.get("body", "")[:700])
                 for row in rows[max(0, end - BATCH_SIZE):end]]
        batch = cache.passages(texts)
        scores.extend((batch @ query).tolist())
    return scores


def rank(rows, question, check, cache=None):
    if not rows:
        return []
    scores = similarities(question, rows, check, cache)
    lexical = sorted((i for i, row in enumerate(rows) if row["score"]), key=lambda i: -rows[i]["score"])
    semantic = sorted(range(len(rows)), key=lambda i: -scores[i])
    # A small RRF constant keeps a top semantic hit competitive even when
    # incidental character overlaps give unrelated rows two rankings.
    combined = [0.0] * len(rows)
    for ranking in (lexical, semantic):
        for position, i in enumerate(ranking, 1):
            combined[i] += 1 / (1 + position)
    return [rows[i] for i in sorted(semantic, key=lambda i: -combined[i])[:10]]
