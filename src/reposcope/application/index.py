"""Bounded source-to-index orchestration over verified immutable snapshots."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from functools import partial

from contracts.models import SourceAcquired
from reposcope.domain.delivery import Lease, Outcome, PermanentFailure, Staged
from reposcope.domain.indexing import (
    CHUNK_POLICY_VERSION,
    PARSER_VERSION,
    TOKENIZER_VERSION,
    ChunkedFile,
    EmbeddingBatch,
    IndexChunk,
    chunk_file,
    embedding_input,
    embedding_key,
    validate_embedding_response,
)
from reposcope.domain.source import SourceRejected, eligible_path
from reposcope.domain.source_snapshot import SourceFile
from reposcope.ports.embedding import (
    EmbeddingBudgetExceeded,
    EmbeddingPriceStale,
    IndexEmbeddingProvider,
)
from reposcope.ports.index import IndexPreparation, IndexRepository, SourceSnapshotReader


class _IndexMonitor:
    def __init__(self, stop: threading.Event, deadline: datetime) -> None:
        self.stop = stop
        self.deadline = deadline

    def check_time(self) -> None:
        if self.stop.is_set():
            raise SourceRejected("INDEX_CANCELLED")
        if datetime.now(UTC) >= self.deadline:
            raise SourceRejected("INDEX_DEADLINE")

    def check(self) -> None:
        self.check_time()


async def _run_thread[T](operation: Callable[[], T], stop: threading.Event) -> T:
    task = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stop.set()
        while not task.done():
            try:
                await asyncio.shield(task)
            except (asyncio.CancelledError, Exception):
                pass
        if not task.cancelled():
            task.exception()
        raise


def _bounded_groups(chunks: tuple[IndexChunk, ...]) -> Iterator[tuple[IndexChunk, ...]]:
    group: list[IndexChunk] = []
    tokens = 0
    for chunk in chunks:
        if group and (len(group) == 32 or tokens + chunk.token_count > 20_000):
            yield tuple(group)
            group = []
            tokens = 0
        group.append(chunk)
        tokens += chunk.token_count
    if group:
        yield tuple(group)


class IndexHandler:
    configured = True

    def __init__(
        self,
        repository: IndexRepository,
        store: SourceSnapshotReader,
        provider: IndexEmbeddingProvider,
    ) -> None:
        self.repository = repository
        self.store = store
        self.provider = provider
        self.slots = asyncio.Semaphore(2)

    @property
    def pipeline_version(self) -> str:
        return "/".join(
            (PARSER_VERSION, TOKENIZER_VERSION, CHUNK_POLICY_VERSION, self.provider.space.version)
        )

    async def handle(self, lease: Lease) -> Outcome:
        if not isinstance(lease.event, SourceAcquired):
            return PermanentFailure("INDEX_EVENT_INVALID")
        async with self.slots:
            stop = threading.Event()
            monitor = _IndexMonitor(stop, lease.deadline)
            try:
                preparation = await self.repository.prepare(lease, self.pipeline_version)
                await _run_thread(partial(self._validate, preparation, monitor), stop)
                await self.provider.preflight(self._estimate(preparation, monitor))
                async for file, chunked in self._pending(preparation, monitor):
                    await self._embed_file(chunked, lease)
                    await self.repository.stage_file(
                        lease,
                        chunked,
                        file.sha256,
                        file.size,
                        self.provider.space.version,
                        self.pipeline_version,
                    )
                await self.repository.publish(
                    lease, len(preparation.snapshot.manifest.files), self.provider.space.version
                )
                return Staged()
            except SourceRejected as error:
                if error.code in {"INDEX_DEADLINE", "SOURCE_POLICY_CHANGED"}:
                    return PermanentFailure(error.code)
                if error.code == "INDEX_CANCELLED":
                    raise asyncio.CancelledError() from error
                return PermanentFailure("SOURCE_SNAPSHOT_CORRUPT")
            except EmbeddingBudgetExceeded:
                return PermanentFailure("EMBEDDING_BUDGET_EXCEEDED")
            except EmbeddingPriceStale:
                return PermanentFailure("EMBEDDING_PRICE_STALE")
            except (UnicodeDecodeError, ValueError):
                return PermanentFailure("INDEX_CONTENT_INVALID")

    def _validate(self, preparation: IndexPreparation, monitor: _IndexMonitor) -> None:
        # Exclude legacy snapshots before validation reads their blobs.
        for file in preparation.snapshot.manifest.files:
            monitor.check_time()
            if not eligible_path(file.path):
                raise SourceRejected("SOURCE_POLICY_CHANGED")
        self.store.validate(preparation.snapshot, monitor)

    async def _pending(
        self, preparation: IndexPreparation, monitor: _IndexMonitor
    ) -> AsyncIterator[tuple[SourceFile, ChunkedFile]]:
        for file in preparation.snapshot.manifest.files:
            if file.path in preparation.completed_paths:
                continue
            content = await _run_thread(
                partial(self.store.read_blob, preparation.snapshot, file, monitor), monitor.stop
            )
            yield (
                file,
                await _run_thread(
                    partial(chunk_file, file.path, content, monitor.check_time), monitor.stop
                ),
            )

    async def _missing(self, file: ChunkedFile) -> Iterator[tuple[IndexChunk, ...]]:
        # The path is part of embedding_input, so identical inputs cannot span files.
        unique = await asyncio.to_thread(_unique_inputs, file.chunks)
        cached = await self.repository.cached_embeddings(self.provider.space.version, tuple(unique))
        return _bounded_groups(tuple(chunk for key, chunk in unique.items() if key not in cached))

    async def _estimate(
        self, preparation: IndexPreparation, monitor: _IndexMonitor
    ) -> AsyncIterator[int]:
        async for _, chunked in self._pending(preparation, monitor):
            for group in await self._missing(chunked):
                yield sum(chunk.token_count for chunk in group)

    async def _embed_file(self, file: ChunkedFile, lease: Lease) -> None:
        for group in await self._missing(file):
            batch = EmbeddingBatch(
                tuple(embedding_input(chunk) for chunk in group),
                tuple(chunk.token_count for chunk in group),
            )
            response = await self.provider.embed(batch, lease=lease)
            if response.space != self.provider.space:
                raise ValueError("Embedding model identity changed")
            verified = validate_embedding_response(batch, self.provider.space, response.vectors)
            await self.repository.cache_batch(lease, tuple(map(embedding_key, group)), verified)


def _unique_inputs(chunks: tuple[IndexChunk, ...]) -> dict[str, IndexChunk]:
    return {embedding_key(chunk): chunk for chunk in chunks}
