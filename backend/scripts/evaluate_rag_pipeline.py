"""CLI runner for SA-66 RAG Retrieval & Faithfulness Evaluation and Weight Tuning.

Usage:
    # Run local hybrid evaluation + tuning grid on the 42 real iit.tn docs + SA-65 dataset:
    python scripts/evaluate_rag_pipeline.py --tune

    # Run against live Docker PostgreSQL 16 + pgvector + bge-m3:
    python scripts/evaluate_rag_pipeline.py --live
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

# Ensure backend/ is on sys.path when invoked as `python scripts/evaluate_rag_pipeline.py`
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.database import async_session_factory  # noqa: E402
from app.services.rag_eval_service import (  # noqa: E402
    RagEvalReport,
    RagRetrievalConfig,
    evaluate_rag_live,
    evaluate_rag_local_corpus,
    tune_hybrid_retrieval_live,
    tune_hybrid_retrieval_local,
)


def _print_report(report: RagEvalReport) -> None:
    print("=" * 96)
    print(f"SmartCampus AI — SA-66 RAG Evaluation ({report.mode})")
    print(f"Config   : {report.config.label()}")
    print(
        f"Cases    : {report.total_cases} total "
        f"({report.in_corpus_cases} in-corpus, {report.trap_cases} traps, "
        f"{report.adversarial_cases} adversarial premises)"
    )
    print("-" * 96)
    print(
        f"Recall@{report.config.top_k:<2}       : {report.recall_at_k:.4f} "
        f"(target >= 0.90 -> {'PASS' if report.meets_recall_target else 'MISS'})"
    )
    print(f"MRR            : {report.mrr:.4f}")
    print(f"Citation Rate  : {report.citation_presence_pct:.2f}%")
    print(f"Faithfulness   : {report.faithfulness_score:.4f}")
    print(
        f"Trap Refusal   : {report.trap_refusal_rate_pct:.2f}% "
        f"(target >= 95% -> {'PASS' if report.meets_refusal_target else 'MISS'})"
    )
    print(f"Adv. Refuted   : {report.adversarial_refutation_pct:.2f}%")
    print(f"Avg Latency    : {report.avg_latency_ms:.2f} ms")
    print("-" * 96)
    print(
        f"{'Language':<12} | {'Total':>5} | {'InCorp':>6} | {'Traps':>5} | "
        f"{'Recall':>7} | {'MRR':>7} | {'Cite%':>7} | {'Faith':>7} | {'Refus%':>7}"
    )
    print("-" * 96)
    for lang, m in report.by_language.items():
        print(
            f"{lang:<12} | {m.total_cases:>5} | {m.in_corpus_cases:>6} | {m.trap_cases:>5} | "
            f"{m.recall_at_k:>7.4f} | {m.mrr:>7.4f} | {m.citation_presence_pct:>6.1f}% | "
            f"{m.faithfulness_score:>7.4f} | {m.trap_refusal_rate_pct:>6.1f}%"
        )
    print("=" * 96)


def main() -> int:
    parser = argparse.ArgumentParser(description="SA-66 RAG Evaluation & Tuning CLI")
    parser.add_argument(
        "--live", action="store_true", help="Run against live PostgreSQL + pgvector"
    )
    parser.add_argument("--tune", action="store_true", help="Run grid tuning over hybrid weights")
    parser.add_argument(
        "--iit-only",
        action="store_true",
        help="Evaluate only cases backed by the 42 scraped iit.tn corpus docs + traps",
    )
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--dense-weight", type=float, default=0.55)
    parser.add_argument("--lexical-weight", type=float, default=0.45)
    parser.add_argument("--rrf-k", type=int, default=60)
    parser.add_argument(
        "--retrieval-only",
        action="store_true",
        help="In --live mode, benchmark pgvector+FTS retrieval & CRAG refusal without LLM calls",
    )
    parser.add_argument(
        "--full-qa",
        action="store_true",
        help="In --live --tune mode, invoke the full LLM QA pipeline for every grid config",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to export JSON metrics report",
    )
    args = parser.parse_args()

    if args.live and args.tune:

        async def _run_live_tune() -> tuple[RagEvalReport, list[RagEvalReport]]:
            async with async_session_factory() as session:
                return await tune_hybrid_retrieval_live(
                    session,
                    iit_corpus_only=args.iit_only,
                    retrieval_only=not args.full_qa,
                )

        best, all_reports = asyncio.run(_run_live_tune())
        print("\n=== Live pgvector + FTS Grid Tuning Comparison ===")
        for idx, r in enumerate(all_reports, start=1):
            print(
                f"[{idx}] {r.config.label()} -> "
                f"Recall@{r.config.top_k}={r.recall_at_k:.4f}, MRR={r.mrr:.4f}, "
                f"Faithfulness={r.faithfulness_score:.4f}, "
                f"TrapRefusal={r.trap_refusal_rate_pct:.1f}%"
            )
        print("\n=== Best Live Configuration ===")
        _print_report(best)
        if args.output_json:
            payload = {
                "generated_at": datetime.now(UTC).isoformat(),
                "best": best.to_dict(),
                "grid": [r.to_dict() for r in all_reports],
            }
            args.output_json.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        return 0

    if args.live:

        async def _run_live() -> RagEvalReport:
            cfg = RagRetrievalConfig(
                top_k=args.top_k,
                dense_weight=args.dense_weight,
                lexical_weight=args.lexical_weight,
                rrf_k=args.rrf_k,
            )
            async with async_session_factory() as session:
                return await evaluate_rag_live(
                    session,
                    config=cfg,
                    iit_corpus_only=args.iit_only,
                    retrieval_only=args.retrieval_only,
                )

        report = asyncio.run(_run_live())
        _print_report(report)
        if args.output_json:
            args.output_json.write_text(
                json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
            )
        return 0

    if args.tune:
        best, all_reports = tune_hybrid_retrieval_local(iit_corpus_only=args.iit_only)
        print("\n=== Grid Tuning Comparison ===")
        for idx, r in enumerate(all_reports, start=1):
            print(
                f"[{idx}] {r.config.label()} -> "
                f"Recall@{r.config.top_k}={r.recall_at_k:.4f}, MRR={r.mrr:.4f}, "
                f"Faithfulness={r.faithfulness_score:.4f}, "
                f"TrapRefusal={r.trap_refusal_rate_pct:.1f}%"
            )
        print("\n=== Best Configuration ===")
        _print_report(best)
        if args.output_json:
            payload = {
                "generated_at": datetime.now(UTC).isoformat(),
                "best": best.to_dict(),
                "grid": [r.to_dict() for r in all_reports],
            }
            args.output_json.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        return 0

    cfg = RagRetrievalConfig(
        top_k=args.top_k,
        dense_weight=args.dense_weight,
        lexical_weight=args.lexical_weight,
        rrf_k=args.rrf_k,
    )
    report = evaluate_rag_local_corpus(config=cfg, iit_corpus_only=args.iit_only)
    _print_report(report)
    if args.output_json:
        args.output_json.write_text(
            json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
