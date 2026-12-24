"""Pre-call account brief built only from stored signals.

No model call and no network access. Every statement is assembled from fields on stored
`Signal` rows (or the score derived from them) and carries the signal ID and source URL of
each row it came from. Anything the signals do not contain is listed as unknown.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from revenue_agent.ingest.openfda import normalize_company_name
from revenue_agent.models import Account, Signal
from revenue_agent.scoring import score_signals

MAX_DETAILED_RECORDS = 10

# Things a seller would want before a call that stored signals can never establish.
ALWAYS_UNKNOWN = (
    "Named contacts and decision makers",
    "Contact email addresses and phone numbers",
    "Company size, revenue and industry profile",
    "Budget and purchase intent",
    "Current tools and vendors",
    "Prior relationship, open opportunities and CRM history",
    "Remediation progress and recall status after the fetch date",
    "Business or financial impact of the recall",
)


class Citation(BaseModel):
    signal_id: str = Field(min_length=1)
    external_id: str = Field(min_length=1)
    source_url: str = Field(min_length=1)


class BriefStatement(BaseModel):
    text: str = Field(min_length=1)
    citations: list[Citation] = Field(min_length=1)


class BriefSection(BaseModel):
    title: str
    statements: list[BriefStatement]


class BriefUnknown(BaseModel):
    item: str
    status: Literal["unknown"] = "unknown"
    reason: str


class PreCallBrief(BaseModel):
    account_id: str
    account_name: str
    basis: Literal["stored_signals_only"] = "stored_signals_only"
    signal_count: int
    sections: list[BriefSection]
    unknowns: list[BriefUnknown]


def find_account(session: Session, reference: str) -> Account | None:
    """Look an account up by ID, falling back to its name (case and punctuation ignored)."""
    account = session.get(Account, reference)
    if account is not None:
        return account
    return session.scalar(
        select(Account).where(Account.normalized_name == normalize_company_name(reference))
    )


def account_signals(session: Session, account: Account) -> list[Signal]:
    """Stored signals for one account, newest first, in a stable order."""
    signals = session.scalars(select(Signal).where(Signal.account_id == account.id))
    return sorted(
        signals,
        key=lambda item: (item.occurred_on or date.min, item.external_id),
        reverse=True,
    )


def _statement(text: str, signals: Sequence[Signal]) -> BriefStatement:
    return BriefStatement(
        text=text,
        citations=[
            Citation(signal_id=item.id, external_id=item.external_id, source_url=item.source_url)
            for item in signals
        ],
    )


def _raw(signal: Signal, key: str) -> str | None:
    value = str(signal.raw_payload.get(key) or "").strip()
    return value or None


def _raw_date(signal: Signal, key: str) -> str | None:
    value = _raw(signal, key)
    if value is None or len(value) != 8 or not value.isdigit():
        return value
    return f"{value[:4]}-{value[4:6]}-{value[6:]}"


def _reason(signal: Signal) -> str | None:
    # "Reason not supplied" is the ingestion placeholder, not something openFDA said.
    return None if signal.evidence == "Reason not supplied" else signal.evidence


def _account_section(signals: list[Signal]) -> BriefSection:
    statements: list[BriefStatement] = []

    names: dict[str, list[Signal]] = {}
    locations: dict[str, list[Signal]] = {}
    for item in signals:
        if name := _raw(item, "recalling_firm"):
            names.setdefault(name, []).append(item)
        parts = [_raw(item, key) for key in ("city", "state", "country")]
        if location := ", ".join(part for part in parts if part):
            locations.setdefault(location, []).append(item)
    for name, group in names.items():
        statements.append(_statement(f'openFDA lists the recalling firm as "{name}".', group))
    for location, group in locations.items():
        statements.append(_statement(f"Recall record location for the firm: {location}.", group))

    events = {str(item.raw_payload.get("event_id", item.external_id)) for item in signals}
    statements.append(
        _statement(
            f"Stored recall records: {len(signals)}, across {len(events)} enforcement event(s).",
            signals,
        )
    )
    newest = max(item.fetched_at for item in signals)
    # SQLite returns naive UTC values; Postgres returns them in the session time zone.
    fetched = (newest.astimezone(UTC) if newest.tzinfo else newest).date().isoformat()
    statements.append(_statement(f"Most recent fetch of these records: {fetched}.", signals))
    ongoing = [item for item in signals if (item.status or "").lower() == "ongoing"]
    if ongoing:
        statements.append(
            _statement(
                f'Records with status "Ongoing" when fetched: {len(ongoing)} of {len(signals)}.',
                ongoing,
            )
        )
    return BriefSection(title="Account snapshot", statements=statements)


def _score_section(account: Account, signals: list[Signal]) -> BriefSection | None:
    """Explain the stored score, or return None if the stored signals do not reproduce it."""
    stored: dict[str, Any] = account.score_breakdown or {}
    if not stored.get("as_of"):
        return None
    as_of = date.fromisoformat(stored["as_of"])
    total, breakdown = score_signals(signals, as_of=as_of)
    if total != account.score or breakdown != stored:
        return None

    statements = [
        _statement(
            f"Trigger intensity score: {total}/100 (policy {breakdown['policy_version']}, "
            f"computed as of {as_of.isoformat()}). It measures recall-trigger intensity, "
            "not purchase intent or company quality.",
            signals,
        )
    ]

    severity_points = {"Class I": 35, "Class II": 22, "Class III": 10}
    top = [
        item
        for item in signals
        if breakdown["severity"]
        and severity_points.get(item.classification or "") == breakdown["severity"]
    ]
    severity_note = (
        f"highest stored classification is {top[0].classification}"
        if top
        else "no stored record has a recognised classification"
    )
    statements.append(
        _statement(f"Severity +{breakdown['severity']}/35: {severity_note}.", top or signals)
    )

    latest_date = breakdown["latest_signal_date"]
    latest = [
        item
        for item in signals
        if item.occurred_on and item.occurred_on.isoformat() == latest_date
    ]
    recency_note = (
        f"latest report date is {latest_date}" if latest else "no stored record has a report date"
    )
    statements.append(
        _statement(f"Recency +{breakdown['recency']}/25: {recency_note}.", latest or signals)
    )
    statements.append(
        _statement(
            f"Event frequency +{breakdown['frequency']}/20: "
            f"{breakdown['distinct_events']} distinct event(s).",
            signals,
        )
    )

    ongoing = [item for item in signals if (item.status or "").lower() == "ongoing"]
    ongoing_note = (
        "at least one record was ongoing" if ongoing else "no stored record has status Ongoing"
    )
    statements.append(
        _statement(
            f"Ongoing status +{breakdown['ongoing']}/10: {ongoing_note}.", ongoing or signals
        )
    )

    keywords: list[str] = breakdown["matched_keywords"]
    matched = [
        item for item in signals if any(word in item.evidence.lower() for word in keywords)
    ]
    keyword_note = (
        f"matched {', '.join(keywords)}" if keywords else "no policy keyword matched"
    )
    statements.append(
        _statement(
            f"Quality keyword +{breakdown['quality_keyword']}/10: {keyword_note}.",
            matched or signals,
        )
    )
    return BriefSection(title="Why this account is ranked", statements=statements)


def _records_section(signals: list[Signal], unknowns: list[BriefUnknown]) -> BriefSection:
    # Records that share event-level facts are described once, then listed per product.
    groups: dict[tuple[str | None, ...], list[Signal]] = {}
    for item in signals[:MAX_DETAILED_RECORDS]:
        key: tuple[str | None, ...] = (
            _raw(item, "event_id"),
            item.classification,
            item.status,
            item.occurred_on.isoformat() if item.occurred_on else None,
            _raw_date(item, "recall_initiation_date"),
            _raw(item, "voluntary_mandated"),
            _reason(item),
            _raw(item, "distribution_pattern"),
        )
        groups.setdefault(key, []).append(item)

    statements: list[BriefStatement] = []
    for key, group in groups.items():
        event_id, classification, status, reported, initiated, voluntary, reason, spread = key
        ids = ", ".join(item.external_id for item in group)
        label = f"Event {event_id}" if event_id else f"Record {ids}"
        facts = [
            f"classification {classification or 'unknown'}",
            f"status {status or 'unknown'} when fetched",
            f"report date {reported or 'unknown'}",
            f"recall initiation date {initiated or 'unknown'}",
        ]
        if voluntary:
            facts.append(voluntary)
        statements.append(_statement(f"{label} ({ids}): {'; '.join(facts)}.", group))
        if reason:
            statements.append(_statement(f'{label} stated reason: "{reason}"', group))
        if spread:
            statements.append(_statement(f'{label} stated distribution: "{spread}"', group))
        for item in group:
            if product := _raw(item, "product_description"):
                statements.append(_statement(f'{item.external_id} product: "{product}"', [item]))

        missing = {
            "Event ID": event_id,
            "Classification": classification,
            "Status": status,
            "Report date": reported,
            "Recall initiation date": initiated,
            "Voluntary or mandated": voluntary,
            "Reason for recall": reason,
            "Distribution pattern": spread,
        }
        for field, value in missing.items():
            if not value:
                unknowns.append(
                    BriefUnknown(
                        item=f"{field} ({ids})", reason="Not supplied in the stored record."
                    )
                )
        unknowns.extend(
            BriefUnknown(
                item=f"Product description ({item.external_id})",
                reason="Not supplied in the stored record.",
            )
            for item in group
            if not _raw(item, "product_description")
        )

    if older := signals[MAX_DETAILED_RECORDS:]:
        statements.append(
            _statement(f"Older stored records not detailed in this brief: {len(older)}.", older)
        )
    return BriefSection(title="Recall records", statements=statements)


def build_brief(session: Session, account: Account) -> PreCallBrief:
    signals = account_signals(session, account)
    sections: list[BriefSection] = []
    unknowns: list[BriefUnknown] = []

    if signals:
        sections.append(_account_section(signals))
        if score := _score_section(account, signals):
            sections.append(score)
        else:
            unknowns.append(
                BriefUnknown(
                    item="Trigger score",
                    reason="No stored score matches the stored signals; rerun the pipeline.",
                )
            )
        sections.append(_records_section(signals, unknowns))
        if not any(_raw(item, key) for item in signals for key in ("city", "state", "country")):
            unknowns.append(
                BriefUnknown(item="Location", reason="Not supplied in the stored records.")
            )
    else:
        unknowns.append(BriefUnknown(item="Recall history", reason="No stored signals."))

    unknowns.extend(
        BriefUnknown(item=item, reason="Not established by stored signals.")
        for item in ALWAYS_UNKNOWN
    )
    return PreCallBrief(
        account_id=account.id,
        account_name=account.name,
        signal_count=len(signals),
        sections=sections,
        unknowns=unknowns,
    )


def _one_line(text: str) -> str:
    # Source text must not be able to start a new Markdown block.
    return " ".join(text.split())


def render_markdown(brief: PreCallBrief) -> str:
    """Render for a seller: short [S1] markers that resolve in the Sources list."""
    refs: dict[str, str] = {}
    sources: list[str] = []
    body: list[str] = []
    for section in brief.sections:
        body += ["", f"## {section.title}", ""]
        for statement in section.statements:
            markers = []
            for citation in statement.citations:
                if citation.signal_id not in refs:
                    refs[citation.signal_id] = f"S{len(refs) + 1}"
                    sources.append(
                        f"- [{refs[citation.signal_id]}] {citation.external_id} · "
                        f"signal ID `{citation.signal_id}` · <{citation.source_url}>"
                    )
                markers.append(f"[{refs[citation.signal_id]}]")
            body.append(f"- {_one_line(statement.text)} {''.join(markers)}")

    lines = [
        f"# Pre-call brief: {_one_line(brief.account_name)}",
        "",
        "Built only from stored public signals. No model call. Quoted text is the source's own.",
        *body,
        "",
        "## Unknown",
        "",
        *(f"- {item.item}: unknown. {item.reason}" for item in brief.unknowns),
    ]
    if sources:
        lines += ["", "## Sources", "", *sources]
    return "\n".join(lines) + "\n"
