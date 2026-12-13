"""Regression checks at the source, search and provider boundaries."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from contracts.models import FileResult, RepositorySummary, SearchRequest, SearchResponse
from reposcope.adapters.postgres_agent import PostgresAgentRepository
from reposcope.application.agent import AgentHandler, ToolCall, estimate_tokens, initial_query
from reposcope.application.retrieval import RetrievalService
from reposcope.domain.errors import WorkError
from reposcope.domain.indexing import chunk_file
from reposcope.domain.retrieval import Candidate, RetrievalScope
from reposcope.domain.source import classify_path
from scripts.publication_guard import forbidden_paths
from tests.test_agent_tools import fixtures
from tests.test_retrieval import FakeProvider, FakeRepository


@pytest.mark.parametrize(
    "path",
    [
        "backup.env",
        "production.env",
        "deploy/Secrets/keyfile",
        "ci/api_token",
        "config/api.token",
        "settings.secret",
        "openai_api_key",
        "config/postgres_password",
    ],
)
def test_operator_paths_excluded_by_both_policies(path: str) -> None:
    assert forbidden_paths([path]) == (path,)
    assert classify_path(path) == "secret"


@pytest.mark.parametrize("name", ["search_code", "get_file", "get_repository_summary"])
@pytest.mark.asyncio
async def test_raw_tool_json_requires_the_pinned_scope(name: str) -> None:
    tools, store = fixtures(b"token = '<|endoftext|>'\n")
    scope = RetrievalScope(
        tools.repository_id, tools.generation_id, tools.commit_sha, FakeProvider.space.version
    )
    tools.retrieval = RetrievalService(FakeRepository(scope), FakeProvider())
    handler = AgentHandler(
        AsyncMock(spec=PostgresAgentRepository), tools.retrieval, tools.store, None
    )
    args: dict[str, object] = {
        "repository_id": str(scope.repository_id),
        "generation_id": str(scope.generation_id),
    }
    if name == "get_file":
        args.update(path="src/a.py", end_line=1)
    elif name == "search_code":
        args.update(query="needle")
    result = await handler._call_tool(ToolCall("one", name, json.dumps(args)), tools)
    if name == "get_file":
        assert isinstance(result, FileResult) and result.content == "token = '<|endoftext|>'"
    elif name == "search_code":
        assert isinstance(result, SearchResponse) and result.results[0].path == "a.py"
    else:
        assert isinstance(result, RepositorySummary) and result.file_count == 1
    with pytest.raises((ValidationError, WorkError)):
        await handler._call_tool(
            ToolCall("two", name, json.dumps(dict(args, unexpected=True))), tools
        )
    with pytest.raises(WorkError) as rejected:
        await handler._call_tool(
            ToolCall("three", name, json.dumps(dict(args, generation_id=str(uuid4())))), tools
        )
    assert rejected.value.code == "FORBIDDEN"
    assert store.calls == int(name == "get_file")


@pytest.mark.asyncio
async def test_literal_tokenizer_marker_is_searchable() -> None:
    text = "where is <|endoftext|>?"
    scope = RetrievalScope(uuid4(), uuid4(), "a" * 40, FakeProvider.space.version)
    result = await RetrievalService(FakeRepository(scope), FakeProvider()).search(
        SearchRequest(repository_id=scope.repository_id, query=text), uuid4()
    )
    assert result.results
    assert initial_query(text) == text
    assert estimate_tokens([{"role": "user", "content": text}]) > 2000


def test_index_admission_obeys_citation_limits() -> None:
    prefix = "a" * 200 + "/" + "b" * 200 + "/"
    assert classify_path(prefix + "c" * 110) is None
    assert classify_path(prefix + "c" * 111) == "oversized"


def test_compressible_chunks_preserve_all_source_and_fit_results() -> None:
    raw = b"needle" + b" " * 13000 + b"\n"
    chunks = chunk_file("guide.md", raw).chunks
    assert b"".join(chunk.text.encode() for chunk in chunks) == raw
    assert all(len(chunk.text) <= 12000 for chunk in chunks)


@pytest.mark.asyncio
async def test_old_unrepresentable_matches_do_not_break_safe_results() -> None:
    scope = RetrievalScope(uuid4(), uuid4(), "a" * 40, FakeProvider.space.version)
    repo = AsyncMock(spec=FakeRepository)
    repo.active_scope.return_value = scope
    repo.candidates.return_value = (
        tuple(
            Candidate(path, 0, 1, 1, content, "text")
            for path, content in (
                ("backup.env", "excluded"),
                ("a/" * 260 + "file", "long path"),
                ("doc.txt", " " * 13000),
                ("ok.py", "needle"),
            )
        ),
        (),
    )
    result = await RetrievalService(repo, FakeProvider()).search(
        SearchRequest(repository_id=scope.repository_id, query="needle"), uuid4()
    )
    assert [item.path for item in result.results] == ["ok.py"]


@pytest.mark.parametrize(
    ("name", "digest"),
    [
        ("0003_delivery", "5ee94b2ae3a6873738488ad7b0bddafee5099eefcbab0b87143c99ffd34309d2"),
        ("0004_source", "f8c1498d6213a70ccade5c89997fb232459a3a7bf811a13b77b49b42c217a7d7"),
    ],
)
def test_published_migration_checksum(name: str, digest: str) -> None:
    path = Path(f"src/reposcope/infrastructure/db/migrations/{name}.sql")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


@pytest.mark.skipif(not Path(".git").exists(), reason="Requires a Git checkout")
@pytest.mark.parametrize("name", ["0003_delivery", "0004_source"])
def test_git_clean_filter_preserves_published_migration_bytes(name: str) -> None:
    path = f"src/reposcope/infrastructure/db/migrations/{name}.sql"
    assert subprocess.check_output(["git", "hash-object", path]) == subprocess.check_output(
        ["git", "hash-object", "--no-filters", path]
    )


def test_local_import_never_opens_excluded_neighbors(tmp_path: Path) -> None:
    import io
    import threading
    from unittest.mock import patch

    from reposcope.adapters.source_storage import LocalSourceImporter, SourceStore
    from reposcope.domain.source import SourceLimits

    imports = tmp_path / "imports"
    source = imports / "sample"
    source.mkdir(parents=True)
    safe = source / "ok.py"
    safe.write_text("print(42)")
    excluded = {source / name for name in ("production.env", "config/api.token", "secrets/file")}
    for path in excluded:
        path.parent.mkdir(exist_ok=True)
        path.touch()
    importer = LocalSourceImporter(SourceStore(tmp_path / "store"), imports)
    with patch("io.open", wraps=io.open) as opened:
        snapshot = importer.acquire("sample", uuid4(), 1, SourceLimits(), threading.Event())
    paths = {call.args[0] for call in opened.call_args_list}
    assert safe in paths and excluded.isdisjoint(paths)
    assert [item.path for item in snapshot.manifest.files] == ["ok.py"]
