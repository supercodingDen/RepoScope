"""Embedding boundary used by indexing without importing provider SDKs."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from reposcope.domain.delivery import Lease
from reposcope.domain.indexing import EmbeddingBatch, EmbeddingResponse, EmbeddingSpace


class EmbeddingBudgetExceeded(Exception):
    """The configured daily ceiling does not admit another provider request."""


class EmbeddingPriceStale(Exception):
    """The locally authorized unit price is no longer current."""


class EmbeddingProvider(Protocol):
    space: EmbeddingSpace

    async def embed(
        self, batch: EmbeddingBatch, *, lease: Lease | None = None
    ) -> EmbeddingResponse: ...


class IndexEmbeddingProvider(EmbeddingProvider, Protocol):
    async def preflight(self, batches: AsyncIterator[int]) -> None: ...
