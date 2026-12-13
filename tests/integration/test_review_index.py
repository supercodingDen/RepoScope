"""Exercise durable cost admission, cache reuse and fenced staging."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from prometheus_client import REGISTRY

from contracts.models import AgentRequested, SearchRequest
from reposcope.adapters.embedding import MockEmbeddingProvider, OpenAIEmbeddingProvider
from reposcope.adapters.embedding_budget import PostgresEmbeddingBudget
from reposcope.adapters.postgres_agent import PostgresAgentRepository
from reposcope.adapters.postgres_delivery import PostgresDeliveryRepository
from reposcope.adapters.postgres_index import PostgresIndexRepository
from reposcope.adapters.postgres_retrieval import PostgresRetrievalRepository
from reposcope.application.index import IndexHandler
from reposcope.application.retrieval import RetrievalService
from reposcope.domain.delivery import Lease, LeaseLost, PermanentFailure, Staged
from reposcope.domain.errors import WorkError
from reposcope.domain.indexing import EmbeddingBatch, EmbeddingResponse
from reposcope.ports.embedding import EmbeddingBudgetExceeded
from tests.integration.test_index import staged_files
from tests.integration.test_work_persistence import DatabaseHarness, database, ingest, ready

pytestmark = pytest.mark.integration
__all__ = ["database"]


class CountingProvider(MockEmbeddingProvider):
    def __init__(self) -> None:
        super().__init__()
        self.sizes: list[int] = []

    async def embed(
        self, batch: EmbeddingBatch, *, lease: Lease | None = None
    ) -> EmbeddingResponse:
        self.sizes.append(len(batch.inputs))
        return await super().embed(batch)


@pytest.mark.asyncio
async def test_repeated_inputs_preserve_ordinals_but_embed_only_once(
    database: DatabaseHarness, tmp_path: Path
) -> None:
    delivery, store, event = await staged_files(
        database, tmp_path, {"repeat.py": b"log_event()\n" * 1000}
    )
    lease = await delivery.claim(event, "source", uuid4())
    assert lease is not None
    provider = CountingProvider()
    handler = IndexHandler(PostgresIndexRepository(delivery), store, provider)
    assert isinstance(await handler.handle(lease), Staged)
    cursor = await database.owner.execute(
        "SELECT count(*)::text,count(DISTINCT ordinal)::text,count(DISTINCT embedding::text)::text "
        "FROM reposcope.index_chunks WHERE generation_id=%s",
        (event.payload.generation_id,),
    )
    assert await cursor.fetchone() == ("1000", "1000", "3")
    assert provider.sizes == [3]


@pytest.mark.asyncio
async def test_failed_file_reuses_bounded_cache_without_publishing_partial_chunks(
    database: DatabaseHarness, tmp_path: Path
) -> None:
    source = "".join(f"code_{i} = {i}\n" for i in range(70)).encode()
    delivery, store, event = await staged_files(database, tmp_path, {"batches.py": source})
    lease = await delivery.claim(event, "source", uuid4())
    assert lease is not None

    class Interrupted(CountingProvider):
        async def embed(
            self, batch: EmbeddingBatch, *, lease: Lease | None = None
        ) -> EmbeddingResponse:
            if self.sizes:
                raise TimeoutError()
            return await super().embed(batch)

    repo = PostgresIndexRepository(delivery)
    with pytest.raises(TimeoutError):
        await IndexHandler(repo, store, Interrupted()).handle(lease)
    for table in ("index_files", "index_chunks"):
        cursor = await database.owner.execute(f"SELECT count(*)::text FROM reposcope.{table}")
        assert await cursor.fetchone() == ("0",)
    await delivery.release(lease, 0)
    retry = await delivery.claim(event, "source", uuid4())
    assert retry is not None
    provider = CountingProvider()
    assert isinstance(await IndexHandler(repo, store, provider).handle(retry), Staged)
    assert provider.sizes == [32, 6]


@pytest.mark.asyncio
async def test_paid_preflight_refuses_unaffordable_corpus_before_first_dispatch(
    database: DatabaseHarness, tmp_path: Path
) -> None:
    files = {"pre-a.py": b"x = 1\n", "pre-b.py": b"x = 1\n"}
    delivery, store, event = await staged_files(database, tmp_path, files)
    lease = await delivery.claim(event, "source", uuid4())
    assert lease is not None

    class NoDispatch(OpenAIEmbeddingProvider):
        async def embed(
            self, batch: EmbeddingBatch, *, lease: Lease | None = None
        ) -> EmbeddingResponse:
            pytest.fail("Unaffordable job reached provider")

    budget = PostgresEmbeddingBudget(
        database.pool, Decimal("0.000045"), Decimal(1), datetime.now(UTC).date()
    )
    provider = NoDispatch("dummy", budget)
    handler = IndexHandler(PostgresIndexRepository(delivery), store, provider)
    assert await handler.handle(lease) == PermanentFailure("EMBEDDING_BUDGET_EXCEEDED")
    cursor = await database.owner.execute(
        "SELECT count(*)::text FROM reposcope.embedding_reservations"
    )
    assert await cursor.fetchone() == ("0",)


@pytest.mark.asyncio
async def test_run_cap_counts_queries_and_model_attempts_in_either_order(
    database: DatabaseHarness,
) -> None:
    accepted = await ingest(database)
    await ready(database, accepted)
    response = await database.client.post(
        "/v1/runs",
        json={"repository_id": str(accepted.repository_id), "question": "Find code"},
        headers={"Idempotency-Key": "mixed-cost"},
    )
    run = UUID(response.json()["run_id"])
    cursor = await database.owner.execute(
        "SELECT payload::text FROM reposcope.outbox_events WHERE run_id=%s", (run,)
    )
    row = await cursor.fetchone()
    assert row
    event = AgentRequested.model_validate_json(row[0])
    delivery = PostgresDeliveryRepository(database.pool)
    lease = await delivery.claim(event, "agent", uuid4())
    assert lease is not None
    agent = PostgresAgentRepository(delivery)
    today = datetime.now(UTC).date()
    budget = PostgresEmbeddingBudget(database.pool, Decimal(1), Decimal(10), today)
    await budget.reserve(1000, lease=lease)
    assert await agent.reserved_cost(lease) == Decimal("0.02")
    with pytest.raises(WorkError) as excessive:
        await agent.reserve_model_attempt(lease, 2000, Decimal(20), Decimal(15), today)
    assert excessive.value.code == "BUDGET_EXCEEDED"
    await agent.reserve_model_attempt(lease, 2000, Decimal(10), Decimal(15), today)
    assert await agent.reserved_cost(lease) == Decimal("0.08")
    with pytest.raises(EmbeddingBudgetExceeded):
        await budget.reserve(1001, lease=lease)
    await delivery.release(lease, 0)
    with pytest.raises(LeaseLost):
        await budget.reserve(1, lease=lease)


@pytest.mark.asyncio
async def test_small_generation_takes_only_exact_path(
    database: DatabaseHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import reposcope.adapters.postgres_retrieval as adapter

    delivery, store, event = await staged_files(database, tmp_path, {"small.py": b"target = 12\n"})
    lease = await delivery.claim(event, "source", uuid4())
    assert lease
    provider = MockEmbeddingProvider()
    assert isinstance(
        await IndexHandler(PostgresIndexRepository(delivery), store, provider).handle(lease), Staged
    )

    async def unexpected(*args: object) -> None:
        pytest.fail("Small generation queried ANN before exact")

    monkeypatch.setattr(adapter, "complete_vector_candidates", unexpected)

    def observed(phase: str) -> float:
        return REGISTRY.get_sample_value("reposcope_retrieval_seconds_count", {"phase": phase}) or 0

    before = {name: observed(name) for name in ("pool", "ann", "exact", "fallback", "lexical")}
    service = RetrievalService(PostgresRetrievalRepository(database.pool), provider)
    result = await service.search(
        SearchRequest(repository_id=event.payload.repository_id, query="target"), database.principal
    )
    assert [match.path for match in result.results] == ["small.py"]
    for phase, count in before.items():
        expected = {"pool": 2, "exact": 1, "lexical": 1}.get(phase, 0)
        assert observed(phase) - count == expected


@pytest.mark.asyncio
async def test_drain_guard_covers_published_continuations_and_runs(
    database: DatabaseHarness, tmp_path: Path
) -> None:
    query = (Path(__file__).resolve().parents[2] / "scripts" / "drained.sql").read_text()

    async def drained() -> bool:
        cursor = await database.owner.execute(query)
        row = cast(tuple[bool] | None, await cursor.fetchone())
        return row == (True,)

    assert await drained()
    delivery, store, event = await staged_files(database, tmp_path, {"drain.py": b"answer = 42\n"})
    await database.owner.execute("UPDATE reposcope.outbox_events SET published_at=now()")
    assert not await drained()
    lease = await delivery.claim(event, "source", uuid4())
    assert lease
    handler = IndexHandler(PostgresIndexRepository(delivery), store, MockEmbeddingProvider())
    assert isinstance(await handler.handle(lease), Staged)
    assert await drained()
    response = await database.client.post(
        "/v1/runs",
        json={"repository_id": str(event.payload.repository_id), "question": "Find code"},
        headers={"Idempotency-Key": "queued-before-backup"},
    )
    assert response.status_code == 202
    await database.owner.execute("UPDATE reposcope.outbox_events SET published_at=now()")
    assert not await drained()


@pytest.mark.asyncio
async def test_heartbeat_can_renew_during_file_write_and_lost_lease_rolls_it_back(
    database: DatabaseHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from psycopg import AsyncCursor
    from psycopg.abc import Params

    delivery, store, event = await staged_files(
        database, tmp_path, {"checkpoint.py": b"statement()\n" * 256}
    )
    lease = await delivery.claim(event, "source", uuid4())
    assert lease is not None
    execute = AsyncCursor.execute
    renewed = False

    async def interleave(
        self: AsyncCursor[tuple[str, ...]],
        query: str,
        params: Params | None = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> AsyncCursor[tuple[str, ...]]:
        nonlocal renewed
        result = await execute(self, query, params, prepare=prepare, binary=binary)
        if (
            not renewed
            and isinstance(query, str)
            and query.startswith("INSERT INTO reposcope.index_chunks")
        ):
            async with asyncio.timeout(3):
                await delivery.renew(lease)
                await delivery.release(lease, 0)
            renewed = True
        return result

    monkeypatch.setattr(AsyncCursor, "execute", interleave)
    handler = IndexHandler(PostgresIndexRepository(delivery), store, MockEmbeddingProvider())
    with pytest.raises(LeaseLost):
        await handler.handle(lease)
    assert renewed
    cursor = await database.owner.execute(
        "SELECT (SELECT count(*) FROM reposcope.index_files)::text,"
        "(SELECT count(*) FROM reposcope.index_chunks)::text"
    )
    assert await cursor.fetchone() == ("0", "0")
