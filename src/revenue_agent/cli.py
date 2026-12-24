from __future__ import annotations

import argparse
import json

import uvicorn
from sqlalchemy import inspect, select

from revenue_agent.brief import build_brief, find_account, render_markdown
from revenue_agent.config import get_settings
from revenue_agent.db import Base, build_engine, build_read_only_engine, build_session_factory
from revenue_agent.evaluation import evaluate_completed_runs, run_adversarial_evaluation
from revenue_agent.mcp_server import run_stdio
from revenue_agent.models import Account
from revenue_agent.pipeline import PipelineService
from revenue_agent.schemas import (
    AdversarialReport,
    EvaluationReport,
    PipelineRequest,
    PipelineResult,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="revenue-agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="Start the FastAPI service")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8000)

    pipeline = subparsers.add_parser("pipeline", help="Run ingestion, scoring, and analysis")
    pipeline.add_argument("--source-mode", choices=["fixture", "live"], default="fixture")
    pipeline.add_argument("--agent-mode", choices=["none", "mock", "live"], default="mock")
    pipeline.add_argument("--limit", type=int, default=100)
    pipeline.add_argument("--analyze-top", type=int, default=3)

    evaluate = subparsers.add_parser("evaluate", help="Evaluate stored mock or live runs")
    evaluate.add_argument("--mode", choices=["mock", "live", "adversarial"], default="mock")

    brief = subparsers.add_parser("brief", help="Pre-call account brief from stored signals")
    brief.add_argument("account", help="Account ID or name")
    brief.add_argument("--format", choices=["markdown", "json"], default="markdown")

    subparsers.add_parser("mcp", help="Start the read-only MCP server on stdio")
    return parser


def print_brief(database_url: str, reference: str, output_format: str) -> None:
    try:
        engine = build_read_only_engine(database_url)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if not inspect(engine).has_table("accounts"):
        raise SystemExit("The database has no tables. Run 'revenue-agent pipeline' first.")
    with build_session_factory(engine)() as session:
        account = find_account(session, reference)
        if account is None:
            query = select(Account.name).order_by(Account.name).limit(20)
            names = "; ".join(session.scalars(query)) or "none"
            raise SystemExit(f"No account matches {reference!r}. Stored accounts: {names}")
        brief = build_brief(session, account)
    if output_format == "json":
        print(json.dumps(brief.model_dump(mode="json"), indent=2))
    else:
        print(render_markdown(brief), end="")


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "serve":
        uvicorn.run("revenue_agent.main:app", host=args.host, port=args.port)
        return

    settings = get_settings()
    # The read-only commands return here, before anything can create or change tables.
    if args.command == "brief":
        print_brief(settings.database_url, args.account, args.format)
        return
    if args.command == "mcp":
        run_stdio(settings.database_url)
        return

    engine = build_engine(settings.database_url)
    if settings.auto_create_schema:
        Base.metadata.create_all(engine)
    factory = build_session_factory(engine)
    with factory() as session:
        result: PipelineResult | EvaluationReport | AdversarialReport
        if args.command == "pipeline":
            result = PipelineService(session, settings).run(
                PipelineRequest(
                    limit=args.limit,
                    source_mode=args.source_mode,
                    agent_mode=args.agent_mode,
                    analyze_top=args.analyze_top,
                )
            )
        elif args.mode == "adversarial":
            account = session.scalar(select(Account).order_by(Account.score.desc()))
            if account is None:
                raise SystemExit(
                    "No account in the store. Run 'pipeline' first to ingest and score accounts."
                )
            result = run_adversarial_evaluation(session, account)
        else:
            result = evaluate_completed_runs(session, args.mode)
        print(json.dumps(result.model_dump(mode="json"), indent=2))


if __name__ == "__main__":
    main()
