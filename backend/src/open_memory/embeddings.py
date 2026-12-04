"""Embeddings: a memory's text as numbers, so search can match meaning.

OpenAI's text-embedding-3-small, shortened to 512 dimensions (it shortens
natively, already normalised). Off unless OPENAI_API_KEY is set: everything
then works on words alone.
"""

import asyncio
import hashlib
import logging
import math
import os
import time
from array import array
from collections import OrderedDict

log = logging.getLogger("open_memory")

MODEL = "text-embedding-3-small"
DIMS = 512
MAX_CHARS = 6_000  # the model reads ~8k tokens; longer memories are embedded by their start
MAX_BYTES = 8_000  # a token is at least a byte, so this keeps any script under that limit
CACHE_SIZE = 1_000
CACHE_SECONDS = 24 * 3600


def memory_text(label: str, content: str | None) -> str:
    text = f"{label}\n{content or ''}".strip()[:MAX_CHARS]
    return text.encode()[:MAX_BYTES].decode(errors="ignore")


def to_pg(vector: list[float]) -> str:
    """pgvector's text form, so no extra driver package is needed."""
    return "[" + ",".join(f"{x:.6g}" for x in vector) + "]"


def to_blob(vector: list[float]) -> bytes:
    return array("f", vector).tobytes()


def from_blob(blob: bytes) -> array:
    return array("f", blob)


def cosine(a, b) -> float:
    # Vectors are stored normalised, so the dot product is the cosine.
    return sum(x * y for x, y in zip(a, b, strict=True))


def normalise(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


class Embedder:
    """Turns texts into vectors, remembering recent ones (a retried save or a
    repeated search costs nothing). Subclasses implement _embed."""

    model_id = f"{MODEL}/{DIMS}"

    def __init__(self) -> None:
        self._cache: OrderedDict[str, tuple[float, list[float]]] = OrderedDict()
        self._pending: dict[str, asyncio.Task] = {}  # texts being embedded right now

    async def embed(self, texts: list[str], within: float = 5.0) -> list[list[float]] | None:
        """One vector per text, or None if the provider failed or took longer
        than `within` seconds. A slow call isn't dropped: it finishes into the
        cache, and a later call for the same text waits for it, not a new one."""
        keys = [hashlib.sha256(f"{self.model_id}|{t}".encode()).hexdigest() for t in texts]
        now = time.monotonic()
        found = {k: self._cache[k][1] for k in keys if k in self._cache and self._cache[k][0] >= now - CACHE_SECONDS}
        missing = [i for i, k in enumerate(keys) if k not in found]
        if missing:
            new = {keys[i]: texts[i] for i in missing if keys[i] not in self._pending}
            if new:
                task = asyncio.create_task(self._fetch(new))
                task.add_done_callback(_log_failure)
                self._pending |= dict.fromkeys(new, task)
            try:
                async with asyncio.timeout(within):
                    for task in {self._pending[keys[i]] for i in missing}:
                        found |= await asyncio.shield(task)
            except TimeoutError:  # the memory still saves; search falls back to words
                log.warning(
                    "embedding took over %gs; finishing in the background",
                    within,
                    extra={"fields": {"event": "embed_slow"}},
                )
                return None
            except Exception:  # logged once, by _log_failure
                return None
        # From `found`, not the cache: calls running meanwhile may have evicted entries.
        for k, vector in found.items():
            self._cache[k] = self._cache.pop(k, (now, vector))
        out = [found[k] for k in keys]
        self._trim()
        return out

    async def _fetch(self, texts: dict[str, str]) -> dict[str, list[float]]:
        """Embed texts by cache key, into the cache (whoever is still waiting)."""
        try:
            vectors = await self._embed(list(texts.values()))
        finally:
            for k in texts:
                self._pending.pop(k, None)
        out = dict(zip(texts, vectors, strict=True))
        now = time.monotonic()
        for k, vector in out.items():
            self._cache[k] = (now, vector)
        self._trim()
        return out

    def _trim(self) -> None:
        while len(self._cache) > CACHE_SIZE:
            self._cache.popitem(last=False)

    async def warm_up(self, within: float = 10.0) -> None:
        """Make one call so the first real save doesn't pay for setup. Never raises."""
        start = time.monotonic()
        if await self.embed(["warm-up"], within=within) is not None:
            log.info("embeddings ready in %.1fs", time.monotonic() - start)

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError


class OpenAIEmbedder(Embedder):
    def __init__(self, api_key: str):
        super().__init__()
        self._api_key = api_key
        self._client = None
        self._client_lock = asyncio.Lock()

    async def _get_client(self):
        async with self._client_lock:  # calls arriving together share one client
            if self._client is None:
                # Import off the event loop to avoid blocking requests.
                self._client = await asyncio.to_thread(self._new_client)
        return self._client

    def _new_client(self):
        from openai import AsyncOpenAI

        return AsyncOpenAI(api_key=self._api_key, max_retries=1, timeout=10.0)

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        client = await self._get_client()
        res = await client.embeddings.create(model=MODEL, input=texts, dimensions=DIMS)
        return [d.embedding for d in sorted(res.data, key=lambda d: d.index)]


def _log_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.warning("embedding failed: %r", task.exception(), extra={"fields": {"event": "embed_failed"}})


def embedder_from_env() -> Embedder | None:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    return OpenAIEmbedder(key) if key else None
