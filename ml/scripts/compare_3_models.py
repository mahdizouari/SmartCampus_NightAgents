#!/usr/bin/env python3
"""Head-to-head 3-model evaluation runner for SmartCampus AI.

Compares `smartcampus-aya-v3`, `qwen3:8b`, and `ministral-3:8b` over the exact same
multilingual SmartCampus RAG + LangGraph pipeline (30 single-turn cases across Arabizi,
Tunisian Derja, French, English, and Arabic Fusha + a 2-turn user-correction probe).

Outputs:
- `ml/eval/model_comparison_3way.json`
- `ml/eval/model_comparison_3way.md`
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import statistics
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ml.scripts.evaluate_v3_metrics import (  # noqa: E402
    EVAL_CASES,
    _percentile,
    score_case,
)

ENV_PATH = REPO_ROOT / ".env"
JSON_OUT = REPO_ROOT / "ml" / "eval" / "model_comparison_3way.json"
MD_OUT = REPO_ROOT / "ml" / "eval" / "model_comparison_3way.md"
DEFAULT_MODELS = ["smartcampus-aya-v3", "qwen3:8b", "ministral-3:8b"]
LANG_ORDER = ("arabizi", "tunisian_derja", "french", "english", "arabic_fusha")

_ARABIC_OR_ARABIZI_LEAK_RE = re.compile(
    r"([\u0600-\u06FF]|\b(?:mola7dha|samahni|ma3loumet|hedhi|bellehi|mte3ha)\b)",
    re.IGNORECASE,
)


def _set_env_model(original_env: str, model_name: str) -> None:
    if re.search(r"^LLM_MODEL=.*$", original_env, flags=re.MULTILINE):
        updated = re.sub(
            r"^LLM_MODEL=.*$", f"LLM_MODEL={model_name}", original_env, flags=re.MULTILINE
        )
    else:
        updated = original_env.rstrip() + f"\nLLM_MODEL={model_name}\n"
    ENV_PATH.write_text(updated, encoding="utf-8")


def _restart_backend_and_wait(health_url: str, expected_model: str, timeout_s: int = 90) -> None:
    subprocess.run(
        ["docker", "compose", "up", "-d", "backend"],
        cwd=str(REPO_ROOT),
        check=True,
        stdout=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=3) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("model") == expected_model:
                        return
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError(f"Backend did not become healthy with model={expected_model} in {timeout_s}s")


def _post_chat_with_retry(
    api_base: str,
    prompt: str,
    *,
    session_id: str | None = None,
    max_retries: int = 3,
) -> tuple[dict[str, Any], int]:
    url = f"{api_base.rstrip('/')}/chat/message"
    body: dict[str, Any] = {"message": prompt}
    if session_id:
        body["session_id"] = session_id
    payload = json.dumps(body).encode("utf-8")

    for attempt in range(max_retries + 1):
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            return data, latency_ms
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < max_retries:
                retry_after = exc.headers.get("Retry-After")
                wait_s = int(retry_after) if retry_after and retry_after.isdigit() else 15
                print(f"  [429 rate-limit] waiting {wait_s}s before retry...")
                time.sleep(wait_s)
                continue
            raise
    raise RuntimeError("Exceeded max retries on /chat/message")


def _is_french_only(reply: str) -> bool:
    return bool(reply.strip()) and not bool(_ARABIC_OR_ARABIZI_LEAK_RE.search(reply))


def _has_followup_question(reply: str) -> bool:
    tail = reply.strip()[-220:]
    return "?" in tail


def _run_correction_probe(api_base: str) -> dict[str, Any]:
    sid = str(uuid.uuid4())
    r1, lat1 = _post_chat_with_retry(api_base, "behi fama f isa?", session_id=sid)
    time.sleep(0.5)
    r2, lat2 = _post_chat_with_retry(
        api_base,
        (
            "non, tu as oublié des filières et je veux savoir uniquement ce qui existe "
            "à l'ISA, ne répète pas la même réponse"
        ),
        session_id=sid,
    )
    txt1 = str(r1.get("reply") or r1.get("reply_text") or "").strip()
    txt2 = str(r2.get("reply") or r2.get("reply_text") or "").strip()
    sim = SequenceMatcher(None, txt1.lower(), txt2.lower()).ratio()
    low2 = txt2.lower()
    mentions_isa = ("isa" in low2) or ("architecture" in low2)
    french_ok = _is_french_only(txt2)
    passed = bool(mentions_isa and french_ok and sim < 0.85)
    return {
        "case_id": "EVAL-CORR-01",
        "passed": passed,
        "similarity_turn1_vs_turn2": round(sim, 3),
        "mentions_isa": mentions_isa,
        "french_only": french_ok,
        "latency_ms_turn1": lat1,
        "latency_ms_turn2": lat2,
        "reply_turn2_preview": txt2[:240],
    }


def _summarize_model(
    model_name: str,
    rows: list[dict[str, Any]],
    correction_probe: dict[str, Any],
) -> dict[str, Any]:
    n = len(rows)
    latencies = [int(r["latency_ms"]) for r in rows]
    fallback_count = sum(1 for r in rows if "fallback" in str(r.get("model_used", "")))
    em_pct = 100.0 * sum(r["exact_match"] for r in rows) / n
    hal_pct = 100.0 * sum(r["hallucinated"] for r in rows) / n
    avg_faith = sum(r["faithfulness"] for r in rows) / n
    avg_rel = sum(r["relevance"] for r in rows) / n
    french_only_pct = 100.0 * sum(r["french_only"] for r in rows) / n

    informative = [r for r in rows if r["category"] not in {"greeting_thanks"}]
    followup_rate_pct = (
        100.0 * sum(r["has_followup"] for r in informative) / len(informative)
        if informative
        else 0.0
    )

    composite = (
        0.30 * em_pct
        + 0.25 * (avg_faith * 100.0)
        + 0.20 * (avg_rel * 100.0)
        + 0.15 * max(0.0, 100.0 - hal_pct)
        + 0.05 * french_only_pct
        + 0.05 * followup_rate_pct
    )

    overall = {
        "model": model_name,
        "total_cases": n,
        "fallback_count": fallback_count,
        "composite_score_100": round(composite, 2),
        "hallucination_rate_pct": round(hal_pct, 2),
        "exact_match_pct": round(em_pct, 2),
        "avg_faithfulness": round(avg_faith, 4),
        "avg_relevance": round(avg_rel, 4),
        "french_only_pct": round(french_only_pct, 2),
        "followup_rate_pct": round(followup_rate_pct, 2),
        "correction_probe_passed": correction_probe["passed"],
        "avg_latency_ms": round(statistics.mean(latencies), 1),
        "p50_latency_ms": round(_percentile(latencies, 0.50), 1),
        "p95_latency_ms": round(_percentile(latencies, 0.95), 1),
    }
    by_lang: dict[str, dict[str, Any]] = {}
    for lang in LANG_ORDER:
        sub = [r for r in rows if r["language"] == lang]
        if not sub:
            continue
        by_lang[lang] = {
            "n": len(sub),
            "hallucination_rate_pct": round(
                100.0 * sum(r["hallucinated"] for r in sub) / len(sub), 2
            ),
            "exact_match_pct": round(100.0 * sum(r["exact_match"] for r in sub) / len(sub), 2),
            "avg_faithfulness": round(sum(r["faithfulness"] for r in sub) / len(sub), 4),
            "avg_relevance": round(sum(r["relevance"] for r in sub) / len(sub), 4),
            "french_only_pct": round(100.0 * sum(r["french_only"] for r in sub) / len(sub), 2),
            "avg_latency_ms": round(statistics.mean([r["latency_ms"] for r in sub]), 1),
        }
    return {
        "overall": overall,
        "by_language": by_lang,
        "correction_probe": correction_probe,
        "cases": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare 3 SmartCampus LLM candidates live.")
    parser.add_argument("--models", nargs="+", default=DEFAULT_MODELS)
    parser.add_argument("--limit", type=int, default=0, help="0 = run all cases (30 + correction)")
    parser.add_argument("--api-base", default="http://localhost:8000/api/v1")
    parser.add_argument("--health-url", default="http://localhost:8000/api/v1/chat/health")
    parser.add_argument("--delay-s", type=float, default=0.5)
    args = parser.parse_args()

    cases = EVAL_CASES[: args.limit] if args.limit and args.limit > 0 else EVAL_CASES
    original_env = ENV_PATH.read_text(encoding="utf-8")
    summaries: dict[str, dict[str, Any]] = {}

    try:
        for model_name in args.models:
            print(f"\n=== Evaluating {model_name} ({len(cases)} cases + 2-turn correction) ===")
            _set_env_model(original_env, model_name)
            _restart_backend_and_wait(args.health_url, model_name)

            rows: list[dict[str, Any]] = []
            for idx, case in enumerate(cases, 1):
                resp, latency_ms = _post_chat_with_retry(args.api_base, case.prompt)
                row = score_case(case, resp, latency_ms)
                reply = str(resp.get("reply") or resp.get("reply_text") or "").strip()
                row["french_only"] = _is_french_only(reply)
                row["has_followup"] = _has_followup_question(reply)
                rows.append(row)
                print(
                    f"[{idx:02d}/{len(cases)}] {case.case_id} ({case.language}) | "
                    f"EM={row['exact_match']} | Hal={row['hallucinated']} | "
                    f"FR={row['french_only']} | Q?={row['has_followup']} | "
                    f"Faith={row['faithfulness']:.2f} | {latency_ms}ms | model={row['model_used']}"
                )
                if args.delay_s > 0:
                    time.sleep(args.delay_s)

            corr = _run_correction_probe(args.api_base)
            print(
                f"[CORR] EVAL-CORR-01 | passed={corr['passed']} | "
                f"sim={corr['similarity_turn1_vs_turn2']} | isa={corr['mentions_isa']}"
            )
            summaries[model_name] = _summarize_model(model_name, rows, corr)
    finally:
        ENV_PATH.write_text(original_env, encoding="utf-8")
        subprocess.run(
            ["docker", "compose", "up", "-d", "backend"],
            cwd=str(REPO_ROOT),
            check=False,
            stdout=subprocess.DEVNULL,
        )

    evaluated_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    report = {"evaluated_at": evaluated_at, "models": summaries}
    JSON_OUT.parent.mkdir(parents=True, exist_ok=True)
    JSON_OUT.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    md = [
        "# SmartCampus AI — 3-Model Head-to-Head Comparison",
        "",
        f"- **Evaluated at:** {evaluated_at} | **Cases per model:** {len(cases)} + `EVAL-CORR-01`",
        "",
        "| Model | Composite (/100) | Fallbacks | Hal Rate | Exact Match | Faithfulness | Relevance | FR-Only | Follow-Up | Correction | Avg ms |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for model_name in args.models:
        ov = summaries[model_name]["overall"]
        md.append(
            f"| `{model_name}` | **{ov['composite_score_100']}** | {ov['fallback_count']} | "
            f"{ov['hallucination_rate_pct']}% | {ov['exact_match_pct']}% | {ov['avg_faithfulness']} | "
            f"{ov['avg_relevance']} | {ov['french_only_pct']}% | {ov['followup_rate_pct']}% | "
            f"{'PASS' if ov['correction_probe_passed'] else 'FAIL'} | {ov['avg_latency_ms']} |"
        )
    md.append("")
    for lang in LANG_ORDER:
        md.append(f"## Language: `{lang}`")
        md.append("| Model | Exact Match | Hal Rate | Faithfulness | Relevance | FR-Only | Avg ms |")
        md.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
        for model_name in args.models:
            st = summaries[model_name]["by_language"].get(lang)
            if not st:
                continue
            md.append(
                f"| `{model_name}` | {st['exact_match_pct']}% | {st['hallucination_rate_pct']}% | "
                f"{st['avg_faithfulness']} | {st['avg_relevance']} | {st['french_only_pct']}% | "
                f"{st['avg_latency_ms']} |"
            )
        md.append("")

    MD_OUT.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"\nSaved comparison to {MD_OUT} and {JSON_OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
