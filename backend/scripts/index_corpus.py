"""CLI script to seed and vector-index the official IIT / ISB / ISA corpus (SA-57).

Runs the full idempotent Extract -> SHA-256 -> Chunk -> Embed (bge-m3 1024d) -> pgvector
pipeline over ``backend/data/corpus/<school>/`` and prints a structured indexing summary.

Usage:
    docker compose exec backend python scripts/index_corpus.py
    docker compose exec backend python scripts/index_corpus.py --school iit --json
    docker compose exec backend python scripts/index_corpus.py --force-reindex
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from dataclasses import asdict
from pathlib import Path

_BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))

from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings  # noqa: E402
from app.services.corpus_indexer_service import (  # noqa: E402
    DEFAULT_CORPUS_ROOT,
    seed_and_index_official_corpus,
)

logger = logging.getLogger("index_corpus")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Seed & vector-index official IIT / ISB / ISA documents into pgvector (SA-57)."
    )
    parser.add_argument(
        "--corpus-root",
        type=Path,
        default=DEFAULT_CORPUS_ROOT,
        help="Root directory containing school folders (iit/, isb/, isa/, nau_common/).",
    )
    parser.add_argument(
        "--school",
        action="append",
        dest="schools",
        help="Limit indexing to specific school folder(s), e.g. --school iit --school isb.",
    )
    parser.add_argument(
        "--force-reindex",
        action="store_true",
        help="Force full re-extraction and re-embedding even if SHA-256 is already indexed.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON summary to stdout.",
    )
    return parser


async def _async_main() -> None:
    args = _build_arg_parser().parse_args()
    logging.basicConfig(
        level=logging.WARNING if args.json else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler(sys.stderr if args.json else sys.stdout)],
    )

    engine = create_async_engine(settings.async_database_url, echo=False)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with session_factory() as db:
            summary = await seed_and_index_official_corpus(
                db,
                corpus_root=args.corpus_root,
                schools=args.schools,
                force_reindex=args.force_reindex,
            )
    finally:
        await engine.dispose()

    if args.json:
        print(json.dumps(asdict(summary), indent=2, ensure_ascii=False))
    else:
        logger.info(
            "Official Corpus Indexing Complete: schools=%s | discovered=%d | new=%d | "
            "updated=%d | unchanged=%d | indexed=%d | failed=%d | chunks_indexed=%d",
            summary.schools_scanned,
            summary.documents_discovered,
            summary.created_new,
            summary.updated_versions,
            summary.skipped_unchanged,
            summary.documents_indexed,
            summary.documents_failed,
            summary.total_chunks_indexed,
        )


if __name__ == "__main__":
    asyncio.run(_async_main())
