from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client, StdioServerParameters
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from revenue_agent.db import Base, build_engine, build_read_only_engine, build_session_factory
from revenue_agent.ingest.openfda import OpenFDASource
from revenue_agent.ingest.service import IngestionService
from revenue_agent.models import Account

TOOLS = {"list_accounts", "list_signals", "get_account_brief"}
SERVER_ARGS = ["-m", "revenue_agent.cli", "mcp"]


@pytest.fixture
def database_file(tmp_path: Path) -> Path:
    path = tmp_path / "mcp.db"
    engine = build_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    with build_session_factory(engine)() as session:
        IngestionService(session, OpenFDASource()).run(limit=100, source_mode="fixture")
    engine.dispose()
    return path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class StdioSession:
    """Newline-delimited JSON-RPC over a real server subprocess, without the SDK client."""

    def __init__(self, database: Path) -> None:
        self.process = subprocess.Popen(
            [sys.executable, *SERVER_ARGS],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd=database.parent,  # keeps any local .env out of the server's settings
            env={**os.environ, "DATABASE_URL": f"sqlite:///{database}"},
        )
        self.lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.lines.put(line)

    def send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params})
        while True:
            # Every stdout line must be protocol JSON; a stray print would fail here.
            message = json.loads(self.lines.get(timeout=30))
            if message.get("id") == self.next_id:
                return message

    def close(self) -> int:
        assert self.process.stdin is not None
        self.process.stdin.close()
        return self.process.wait(timeout=30)


@pytest.fixture
def stdio(database_file: Path) -> Iterator[StdioSession]:
    session = StdioSession(database_file)
    try:
        yield session
    finally:
        session.process.kill()
        session.process.wait()


def test_stdio_initialize_list_and_call_round_trip(
    database_file: Path, stdio: StdioSession
) -> None:
    before = digest(database_file)

    initialized = stdio.request(
        "initialize",
        {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "round-trip-test", "version": "1"},
        },
    )["result"]
    assert initialized["protocolVersion"] == "2025-11-25"
    assert initialized["serverInfo"]["name"] == "revenue-agent"
    assert "tools" in initialized["capabilities"]
    stdio.send({"method": "notifications/initialized"})

    tools = stdio.request("tools/list", {})["result"]["tools"]
    assert {tool["name"] for tool in tools} == TOOLS
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False

    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return stdio.request("tools/call", {"name": name, "arguments": arguments})

    accounts = call("list_accounts", {})["result"]["structuredContent"]
    assert accounts["total"] == 5

    account_id = accounts["accounts"][0]["id"]
    signals = call("list_signals", {"account": account_id})["result"]["structuredContent"]
    assert signals["total"] == len(signals["signals"]) > 0
    assert all(item["source_url"].startswith("https://api.fda.gov/") for item in signals["signals"])

    result = call("get_account_brief", {"account": "Cipla USA, Inc."})["result"]
    assert result.get("isError", False) is False
    brief = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == brief
    for section in brief["sections"]:
        for statement in section["statements"]:
            assert statement["citations"][0]["signal_id"]
            assert statement["citations"][0]["source_url"]
    assert brief["unknowns"]

    unknown_account = call("get_account_brief", {"account": "nobody"})["result"]
    assert unknown_account["isError"] is True
    assert "No account matches" in unknown_account["content"][0]["text"]

    write_attempt = call("delete_account", {"account": account_id})
    assert "error" in write_attempt or write_attempt["result"]["isError"] is True

    assert stdio.close() == 0
    assert digest(database_file) == before


def test_sdk_client_round_trip_on_the_current_protocol(
    database_file: Path, tmp_path: Path
) -> None:
    async def scenario() -> None:
        parameters = StdioServerParameters(
            command=sys.executable,
            args=SERVER_ARGS,
            env={"DATABASE_URL": f"sqlite:///{database_file}"},
            cwd=tmp_path,
        )
        with anyio.fail_after(60):
            async with Client(parameters) as client:
                assert client.protocol_version == "2026-07-28"
                tools = await client.list_tools()
                assert {tool.name for tool in tools.tools} == TOOLS
                result = await client.call_tool("list_accounts", {"min_score": 0, "limit": 2})
                assert result.is_error is False
                assert result.structured_content is not None
                assert len(result.structured_content["accounts"]) == 2
                assert result.structured_content["total"] == 5

    anyio.run(scenario)


def test_database_connection_refuses_writes(database_file: Path) -> None:
    before = digest(database_file)
    engine = build_read_only_engine(f"sqlite:///{database_file}")

    for statement in (
        "DELETE FROM signals",
        "UPDATE accounts SET score = 0",
        "CREATE TABLE probe (id INTEGER)",
        "DROP TABLE accounts",
    ):
        with pytest.raises(DBAPIError, match="readonly"), engine.begin() as connection:
            connection.execute(text(statement))

    with build_session_factory(engine)() as session:
        account = session.scalars(select(Account)).first()
        assert account is not None
        account.score = 0
        with pytest.raises(DBAPIError, match="readonly"):
            session.commit()

    engine.dispose()
    assert digest(database_file) == before


def test_read_only_engine_never_creates_a_database(tmp_path: Path) -> None:
    missing = tmp_path / "missing.db"
    with pytest.raises(ValueError, match="No database at"):
        build_read_only_engine(f"sqlite:///{missing}")
    assert not missing.exists()

    for url in ("sqlite://", "sqlite:///:memory:", "mysql://user@localhost/db"):
        with pytest.raises(ValueError):
            build_read_only_engine(url)


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
    reason="needs a Postgres DATABASE_URL (set in CI)",
)
def test_postgres_connection_refuses_writes() -> None:
    engine = build_read_only_engine(os.environ["DATABASE_URL"])
    with pytest.raises(DBAPIError, match="read-only"), engine.begin() as connection:
        connection.execute(text("CREATE TABLE read_only_probe (id INTEGER)"))
    engine.dispose()
