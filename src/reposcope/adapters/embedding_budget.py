"""Conservative durable admission for explicitly enabled paid embeddings."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_UP, Decimal
from typing import cast
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from contracts.models import AgentRequested
from reposcope.adapters.postgres_delivery import PostgresDeliveryRepository
from reposcope.domain.delivery import Lease
from reposcope.ports.embedding import EmbeddingBudgetExceeded, EmbeddingPriceStale


async def run_cost(connection: AsyncConnection[tuple[str]], run_id: UUID) -> Decimal:
    cursor = await connection.execute(
        "SELECT ((SELECT coalesce(sum(reserved_usd),0) FROM reposcope.model_attempts "
        "WHERE run_id=%s) + (SELECT coalesce(sum(reserved_usd),0) FROM "
        "reposcope.embedding_reservations WHERE run_id=%s))::text",
        (run_id, run_id),
    )
    row = await cursor.fetchone()
    assert row is not None
    return Decimal(row[0])


async def check_budget(
    connection: AsyncConnection[tuple[str]],
    today: date,
    cost: Decimal,
    daily_limit: Decimal,
    run_id: UUID | None,
) -> bool:
    """Caller holds the shared admission lock until the reservation commits."""
    if run_id is not None and await run_cost(connection, run_id) + cost > Decimal("0.10"):
        return False
    cursor = await connection.execute(
        "SELECT coalesce(sum(amount) FILTER (WHERE budget_day=%s),0)::text, "
        "coalesce(sum(amount),0)::text FROM ("
        "SELECT reserved_usd AS amount,budget_day FROM reposcope.model_attempts UNION ALL "
        "SELECT reserved_usd,budget_day FROM reposcope.embedding_reservations UNION ALL "
        "SELECT amount_usd,budget_day FROM reposcope.usage_reservations WHERE state <> 'released'"
        ") charges",
        (today,),
    )
    row = await cursor.fetchone()
    assert row is not None
    day, project = cast(tuple[str, str], row)
    return Decimal(day) + cost <= daily_limit and Decimal(project) + cost <= Decimal("4.00")


class PostgresEmbeddingBudget:
    def __init__(
        self,
        pool: AsyncConnectionPool[AsyncConnection[tuple[str]]],
        daily_limit_usd: Decimal,
        price_per_million_usd: Decimal,
        price_verified_date: date,
    ) -> None:
        self.pool = pool
        self.delivery = PostgresDeliveryRepository(pool)
        self.daily_limit_usd = daily_limit_usd
        self.price_per_million_usd = price_per_million_usd
        self.price_verified_date = price_verified_date

    def _ceiling(self, requested_tokens: int) -> Decimal:
        if not 1 <= requested_tokens <= 20_000:
            raise ValueError("Invalid embedding token count")
        return (self.price_per_million_usd * requested_tokens * 2 / Decimal(1_000_000)).quantize(
            Decimal("0.000000001"), rounding=ROUND_UP
        )

    async def preflight(self, batches: AsyncIterator[int]) -> None:
        """Check the uncached corpus before spending, without holding a lock while parsing."""
        total = Decimal(0)
        async for tokens in batches:
            total += self._ceiling(tokens)
            if total > min(self.daily_limit_usd, Decimal("4.00")):
                raise EmbeddingBudgetExceeded()
        if total:
            await self._admit(total, None, None)

    async def reserve(self, requested_tokens: int, *, lease: Lease | None = None) -> UUID:
        reservation_id = await self._admit(self._ceiling(requested_tokens), requested_tokens, lease)
        assert reservation_id is not None
        return reservation_id

    async def _admit(
        self,
        ceiling: Decimal,
        tokens: int | None,
        lease: Lease | None,
    ) -> UUID | None:
        async with self.delivery.transaction() as connection:
            await connection.execute(
                "SELECT singleton FROM reposcope.admission_lock WHERE singleton=true FOR UPDATE"
            )
            run_id = None
            if lease is not None:
                await self.delivery.lock_lease(connection, lease)
                if isinstance(lease.event, AgentRequested):
                    run_id = lease.event.payload.run_id
            today = datetime.now(UTC).date()
            if not today - timedelta(days=7) <= self.price_verified_date <= today:
                raise EmbeddingPriceStale()
            if not await check_budget(connection, today, ceiling, self.daily_limit_usd, run_id):
                raise EmbeddingBudgetExceeded()
            if tokens is None:
                return None
            reservation_id = uuid4()
            await connection.execute(
                "INSERT INTO reposcope.embedding_reservations("
                "reservation_id,budget_day,provider,model,requested_tokens,"
                "reserved_usd,state,run_id) "
                "VALUES(%s,%s,'openai','text-embedding-3-small',%s,%s,'reserved',%s)",
                (reservation_id, today, tokens, ceiling, run_id),
            )
            return reservation_id

    async def settle(self, reservation_id: UUID, actual_tokens: int) -> None:
        if actual_tokens < 0:
            raise ValueError("Invalid provider token usage")
        async with asyncio.timeout(10), self.pool.connection() as connection:
            async with connection.transaction():
                cursor = await connection.execute(
                    "UPDATE reposcope.embedding_reservations SET state='settled',"
                    "actual_tokens=%s,updated_at=clock_timestamp() "
                    "WHERE reservation_id=%s AND state='reserved' "
                    "AND requested_tokens*2 >= %s RETURNING reservation_id",
                    (actual_tokens, reservation_id, actual_tokens),
                )
                if await cursor.fetchone() is None:
                    raise RuntimeError("Embedding reservation missing")

    async def uncertain(self, reservation_id: UUID) -> None:
        async with asyncio.timeout(10), self.pool.connection() as connection:
            await connection.execute(
                "UPDATE reposcope.embedding_reservations SET state='uncertain',"
                "updated_at=clock_timestamp() WHERE reservation_id=%s AND state='reserved'",
                (reservation_id,),
            )
