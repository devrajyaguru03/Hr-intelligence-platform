"""Explicit synthetic release entry point for an operator-provisioned disposable database."""

from argparse import Namespace
from contextlib import ExitStack
from decimal import Decimal
from hashlib import sha256
from os import environ
from pathlib import Path
from uuid import uuid4

import psycopg

from evals.api_worker import ApiWorkerExecutor
from evals.fixtures import load_fixtures
from evals.postgres_environment import PostgresSuiteEnvironment
from evals.release_runner import run_suite


def release_main(args: Namespace) -> int:
    """Run the real API/worker harness only after explicit database/provider opt-in.

    Require a migrated empty hr_test_<32 hex> database. All runtime login settings
    must target it; no application database is accepted. Errors contain no DSNs,
    provider responses, questions, or source text. Return 1 for a failed gate.
    """
    if not args.allow_database:
        raise ValueError("Release runs require --allow-database on a disposable database")
    if args.judge and not args.live:
        raise ValueError("A paid judge requires --live")
    if args.output and (Path(args.output).exists() or Path(args.output).is_symlink()):
        raise ValueError("Choose a new evaluation output file")
    artifact = getattr(args, "artifact", None)
    artifact_digest = None
    if artifact:
        path = Path(artifact)
        if not path.is_file() or path.is_symlink() or path.suffix != ".whl":
            raise ValueError("A regular candidate wheel is required")
        artifact_digest = sha256(path.read_bytes()).hexdigest()
    dsn = environ.get("MIGRATION_TEST_DATABASE_URL")
    tokenizer = environ.get("HR_TEST_TOKENIZER_PATH")
    if not dsn or not tokenizer:
        raise ValueError("Configure the disposable database and local tokenizer privately")
    from psycopg.conninfo import conninfo_to_dict
    from re import fullmatch
    from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole, validate_database_transport

    settings = conninfo_to_dict(dsn)
    if not fullmatch(r"hr_test_[0-9a-f]{32}", settings.get("dbname", "")):
        raise ValueError("A disposable test database is required")
    validate_database_transport(DatabaseRole.APPLICATION, {DatabaseRole.APPLICATION.value: dsn})
    price = None
    configured_prices = (args.input_price, args.output_price, args.price_revision)
    if any(item is not None for item in configured_prices):
        if not all(item is not None for item in configured_prices):
            raise ValueError("Both token prices and a pricing revision are required")
        from evals.usage import TokenPrice

        price = TokenPrice(Decimal(args.input_price), Decimal(args.output_price), args.price_revision)
    fixtures = load_fixtures(args.split)
    with ExitStack() as stack:
        admin = stack.enter_context(psycopg.connect(dsn, autocommit=True, connect_timeout=5))
        config = None
        judge = None
        if args.live:
            from hr_intelligence_platform.backend.adapters.model_config import ModelConfig

            config = ModelConfig(max_attempts=1)
        if args.judge:
            from evals.evaluators.support import DeepEvalSupportJudge
            from evals.evaluators.google_judge import GoogleJudge
            from hr_intelligence_platform.backend.adapters.model_resources import open_google_chat
            from hr_intelligence_platform.backend.adapters.models import StructuredChat

            transport = stack.enter_context(open_google_chat(config, environ))
            judge = DeepEvalSupportJudge(lambda: GoogleJudge(StructuredChat(transport, config), config.google_chat))
        environment = stack.enter_context(PostgresSuiteEnvironment(fixtures, admin, Path(tokenizer),
                                                                   live_config=config, price=price))
        result = run_suite(ApiWorkerExecutor(fixtures, environment), split=args.split, judge=judge,
            repeats=3 if args.live else 1, model_id=config.google_chat if config else "scripted",
            execution_kind="live_chat_synthetic_embeddings" if args.live else "scripted_enforcement",
            pricing_revision=price.revision if price else None)
        from json import dumps, loads

        report = loads(result.to_json())
        report["artifact_sha256"] = artifact_digest
        payload = dumps(report, sort_keys=True, indent=2)
        if args.output:
            # Exclusive creation refuses symlinks and accidental overwrites.
            import os

            fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload + "\n")
        if args.publish:
            from evals.langsmith_release import publish_run
            from hr_intelligence_platform.backend.adapters.document_telemetry import open_langsmith

            with open_langsmith(environ) as client:
                publish_run(client, result, project=args.project, run_id=uuid4())
        print(payload)
        return 0 if result.passed else 1
