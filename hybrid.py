"""Local multilingual retrieval. Only load inference dependencies when requested."""
from collections import OrderedDict
from contextlib import closing, contextmanager
from functools import lru_cache
from hashlib import sha256
import sqlite3
import sys

from setup_hybrid import HOME, MODEL, PACKAGES, REVISION

SETUP = "python3 setup_hybrid.pyを実行し、アプリを再起動してください。"
BATCH_SIZE = 8
MAX_BATCHES = 1280
# Bump when the input format, pooling or vector encoding changes.
CACHE_FORMAT = f"{REVISION}/{MODEL}/passage-v1".encode()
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


@contextmanager
def persistent_cache(path, version):
    with closing(sqlite3.connect(path)) as db:
        cache = SearchCache(db)
        yield cache
        cache.save(version)


class SearchCache:
    """One question, including both periods of a comparison."""

    def __init__(self, db=None):
        self.cache = _passage_cache
        self.used = set()
        self.displaced = {}
        self.db = db
        if db is not None:
            self.stored = {key for (key,) in db.execute("SELECT key FROM passage_cache")}
            self.damaged = set()

    def restore(self, key, count):
        # The query encoder has already loaded the optional dependencies.
        import numpy as np

        row = self.db.execute("SELECT data FROM passage_cache WHERE key=?", (key,)).fetchone()
        if row:
            data = row[0]
            if isinstance(data, bytes) and len(data) == 32 + count * 384 * 4:
                raw = data[32:]
                if sha256(key + raw).digest() == data[:32]:
                    batch = np.frombuffer(raw, dtype="<f4").reshape(count, 384)
                    if np.isfinite(batch).all():
                        return batch
        self.damaged.add(key)
        return None

    def save(self, version):
        if not self.used:
            return
        # Persist only inputs from this search, never unrelated memory entries.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT version FROM feed WHERE id=1").fetchone() != (version,):
                raise ValueError("保存内容が変わりました。再読み込みしてからやり直してください。")
            self.db.executemany("DELETE FROM passage_cache WHERE key=?",
                                ((key,) for key in self.stored - self.used))
            for key in self.used:
                if key in self.stored and key not in self.damaged:
                    continue
                raw = self.cache[key].astype("<f4", copy=False).tobytes()
                data = sha256(key + raw).digest() + raw
                self.db.execute("REPLACE INTO passage_cache VALUES (?,?)", (key, data))

    def passages(self, texts):
        # Quantized inference can depend on the other inputs in the batch.
        key = sha256(CACHE_FORMAT + b"".join(sha256(text.encode()).digest() for text in texts)).digest()
        batch = self.cache.get(key)
        if batch is None:
            batch = self.displaced.get(key)
        if batch is None and self.db is not None and key in self.stored:
            batch = self.restore(key, len(texts))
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
