from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from revenue_agent.brief import (
    ALWAYS_UNKNOWN,
    PreCallBrief,
    account_signals,
    build_brief,
    find_account,
    render_markdown,
)
from revenue_agent.cli import main
from revenue_agent.config import Settings, get_settings
from revenue_agent.db import Base, build_engine, build_session_factory
from revenue_agent.ingest.openfda import OpenFDASource
from revenue_agent.ingest.service import IngestionService
from revenue_agent.main import create_app
from revenue_agent.models import Account, Signal


def cipla(session: Session) -> Account:
    account = find_account(session, "cipla usa inc")
    assert account is not None
    return account


def statements(brief: PreCallBrief) -> list:
    return [statement for section in brief.sections for statement in section.statements]


def test_every_statement_cites_a_stored_signal_of_that_account(seeded_session: Session) -> None:
    accounts = list(seeded_session.scalars(select(Account)))
    assert len(accounts) == 5
    for account in accounts:
        brief = build_brief(seeded_session, account)
        stored = {item.id: item.source_url for item in account_signals(seeded_session, account)}
        assert [section.title for section in brief.sections] == [
            "Account snapshot",
            "Why this account is ranked",
            "Recall records",
        ]
        for statement in statements(brief):
            assert statement.citations, statement.text
            for citation in statement.citations:
                assert stored[citation.signal_id] == citation.source_url


def test_quoted_text_is_verbatim_from_the_cited_signal(seeded_session: Session) -> None:
    by_id = {item.id: item for item in seeded_session.scalars(select(Signal))}
    checked = 0
    for account in seeded_session.scalars(select(Account)):
        for statement in statements(build_brief(seeded_session, account)):
            match = re.search(r' (stated reason|stated distribution|product): "(.*)"$',
                              statement.text, re.DOTALL)
            if not match:
                continue
            field = {
                "stated reason": "reason_for_recall",
                "stated distribution": "distribution_pattern",
                "product": "product_description",
            }[match.group(1)]
            for citation in statement.citations:
                assert by_id[citation.signal_id].raw_payload[field].strip() == match.group(2)
                checked += 1
    assert checked >= 11


def test_things_signals_cannot_show_are_listed_as_unknown(seeded_session: Session) -> None:
    brief = build_brief(seeded_session, cipla(seeded_session))

    assert set(ALWAYS_UNKNOWN) <= {item.item for item in brief.unknowns}
    assert all(item.status == "unknown" for item in brief.unknowns)


def test_missing_fields_become_unknowns_instead_of_statements(seeded_session: Session) -> None:
    account = cipla(seeded_session)
    for signal in account_signals(seeded_session, account):
        signal.classification = None
        signal.evidence = "Reason not supplied"
        signal.raw_payload = {
            key: value
            for key, value in signal.raw_payload.items()
            if key not in {"product_description", "city", "state", "country"}
        }
    seeded_session.flush()

    brief = build_brief(seeded_session, account)
    text = "\n".join(statement.text for statement in statements(brief))
    unknown = "\n".join(item.item for item in brief.unknowns)

    assert "stated reason" not in text
    assert "Reason not supplied" not in text
    assert "product:" not in text
    assert "location" not in text
    assert "classification unknown" in text
    for expected in ("Classification", "Reason for recall", "Product description", "Location"):
        assert expected in unknown
    # The stored score no longer follows from these signals, so it is not repeated.
    assert "Trigger intensity score" not in text
    assert "Trigger score" in unknown


def test_account_without_signals_has_no_statements(session: Session) -> None:
    account = Account(name="Empty Co", normalized_name="empty co")
    session.add(account)
    session.flush()

    brief = build_brief(session, account)

    assert brief.sections == []
    assert brief.signal_count == 0
    assert "Recall history" in {item.item for item in brief.unknowns}


def test_long_histories_are_truncated_with_citations(seeded_session: Session) -> None:
    account = cipla(seeded_session)
    template = account_signals(seeded_session, account)[0]
    for number in range(12):
        seeded_session.add(
            Signal(
                account_id=account.id,
                source="openfda",
                external_id=f"T-{number:02d}",
                signal_type=template.signal_type,
                occurred_on=date(2020, 1, 1),
                title="test record",
                evidence="test reason",
                source_url=f"https://example.test/{number}",
                raw_payload={},
            )
        )
    seeded_session.flush()

    brief = build_brief(seeded_session, account)
    last = brief.sections[-1].statements[-1]

    assert last.text == "Older stored records not detailed in this brief: 4."
    assert len(last.citations) == 4


def test_markdown_markers_resolve_to_signal_id_and_url(seeded_session: Session) -> None:
    brief = build_brief(seeded_session, cipla(seeded_session))
    markdown = render_markdown(brief)
    body = markdown.split("## Account snapshot")[1].split("## Unknown")[0]
    sources = dict(re.findall(r"^- \[(S\d+)\] (.*)$", markdown.split("## Sources")[1], re.M))

    bullets = [line for line in body.splitlines() if line.startswith("- ")]
    assert len(bullets) == len(statements(brief))
    for line in bullets:
        markers = re.findall(r"\[(S\d+)\]", line)
        assert markers, line
        assert set(markers) <= set(sources)
    for citation in (c for statement in statements(brief) for c in statement.citations):
        assert any(
            citation.signal_id in entry and citation.source_url in entry
            for entry in sources.values()
        )


@pytest.fixture
def database_file(tmp_path: Path) -> Path:
    path = tmp_path / "brief.db"
    engine = build_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    with build_session_factory(engine)() as session:
        IngestionService(session, OpenFDASource()).run(limit=100, source_mode="fixture")
    engine.dispose()
    return path


def run_cli(monkeypatch: pytest.MonkeyPatch, database: Path, *args: str) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{database}")
    monkeypatch.setattr("sys.argv", ["revenue-agent", *args])
    get_settings.cache_clear()
    try:
        main()
    finally:
        get_settings.cache_clear()


def test_cli_brief_reads_without_writing(
    database_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = hashlib.sha256(database_file.read_bytes()).hexdigest()

    run_cli(monkeypatch, database_file, "brief", "Cipla USA, Inc.", "--format", "json")
    brief = PreCallBrief.model_validate(json.loads(capsys.readouterr().out))
    run_cli(monkeypatch, database_file, "brief", brief.account_id)

    assert brief.account_name == "Cipla USA, Inc."
    assert capsys.readouterr().out.startswith("# Pre-call brief: Cipla USA, Inc.")
    assert hashlib.sha256(database_file.read_bytes()).hexdigest() == before


def test_cli_brief_fails_clearly(
    database_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(SystemExit, match="No account matches 'nobody'"):
        run_cli(monkeypatch, database_file, "brief", "nobody")

    missing = tmp_path / "missing.db"
    with pytest.raises(SystemExit, match="No database at"):
        run_cli(monkeypatch, missing, "brief", "nobody")
    assert not missing.exists()


def test_brief_api() -> None:
    settings = Settings(app_env="test", database_url="sqlite://", auto_create_schema=True)
    with TestClient(create_app(settings)) as client:
        client.post("/v1/pipeline/run", json={"limit": 11, "agent_mode": "none"})
        account = client.get("/v1/accounts").json()[0]

        response = client.get(f"/v1/accounts/{account['id']}/brief")

        assert response.status_code == 200
        assert response.json()["basis"] == "stored_signals_only"
        assert client.get("/v1/accounts/not-an-id/brief").status_code == 404
