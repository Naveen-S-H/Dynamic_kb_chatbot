import argparse
import asyncio
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from typing import Any, Literal

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
from pydantic import BaseModel, Field
from qdrant_client import AsyncQdrantClient

from app.config import PROJECT_ROOT, Settings, get_settings
from app.core.chat.pipeline import stream_chat_reply
from app.core.llm.base import ChatMessage, LLMProvider
from app.core.llm.factory import get_embedding_provider, get_llm_provider
from app.core.retrieval.rewriter import rewrite_query
from app.core.retrieval.search import retrieve_context

DEFAULT_DATASET_PATH = Path(__file__).resolve().parent / "questions.jsonl"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "docs" / "eval_results.md"


class EvalCase(BaseModel):
    """Single evaluation prompt and ground-truth expectations."""

    id: str
    category: Literal["direct", "followup", "unanswerable"]
    history: list[ChatMessage] = Field(default_factory=list)
    question: str
    expected_urls: list[str] = Field(default_factory=list)
    expected_keywords: list[str] = Field(default_factory=list)
    should_abstain: bool = False


class EvalCaseResult(BaseModel):
    """Scored outcome for one evaluation case."""

    id: str
    category: str
    should_abstain: bool
    passed: bool
    recall_hit: bool | None = None
    citation_hit: bool | None = None
    keyword_hit: bool | None = None
    abstention_correct: bool | None = None
    latency_ms: int = 0
    cost_usd: float = 0.0
    cost_inr: float = 0.0
    retrieved_urls: list[str] = Field(default_factory=list)
    returned_citations: list[str] = Field(default_factory=list)
    answer_preview: str = ""
    failure_reason: str = ""


def load_eval_cases(
    path: Path = DEFAULT_DATASET_PATH,
    *,
    tag: str | None = None,
    limit: int | None = None,
) -> list[EvalCase]:
    """Load JSONL evaluation cases with optional category filter and count limit."""
    cases: list[EvalCase] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        case = EvalCase.model_validate_json(stripped)
        if tag and case.category != tag:
            continue
        cases.append(case)
        if limit is not None and len(cases) >= limit:
            break
    return cases


def percentile(values: list[float], pct: float) -> float:
    """Compute nearest-rank percentile (0-100) over a numeric list."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil((pct / 100.0) * len(ordered)))
    return float(ordered[rank - 1])


def compute_eval_summary(
    results: list[EvalCaseResult],
    mode: Literal["retrieval", "full"],
) -> dict[str, Any]:
    """Aggregate per-case results into standard RAG quality & latency metrics."""
    answerable = [r for r in results if not r.should_abstain]
    unanswerable = [r for r in results if r.should_abstain]

    def _pct(hits: list[bool | None]) -> float | None:
        valid = [h for h in hits if h is not None]
        if not valid:
            return None
        return round((sum(1 for h in valid if h) / len(valid)) * 100.0, 2)

    latencies = [float(r.latency_ms) for r in results]
    avg_cost_usd = round(sum(r.cost_usd for r in results) / len(results), 8) if results else 0.0
    avg_cost_inr = round(sum(r.cost_inr for r in results) / len(results), 8) if results else 0.0

    return {
        "mode": mode,
        "total_cases": len(results),
        "passed_cases": sum(1 for r in results if r.passed),
        "answerable_cases": len(answerable),
        "unanswerable_cases": len(unanswerable),
        "retrieval_recall_at_k": _pct([r.recall_hit for r in answerable]),
        "citation_accuracy": _pct([r.citation_hit for r in answerable])
        if mode == "full"
        else None,
        "keyword_grounding_rate": _pct([r.keyword_hit for r in answerable])
        if mode == "full"
        else None,
        "abstention_accuracy": _pct([r.abstention_correct for r in unanswerable]),
        "p50_latency_ms": round(percentile(latencies, 50), 2),
        "p95_latency_ms": round(percentile(latencies, 95), 2),
        "avg_cost_usd": avg_cost_usd,
        "avg_cost_inr": avg_cost_inr,
    }


def _has_url_overlap(actual_urls: list[str], expected_urls: list[str]) -> bool:
    actual_set = {u.rstrip("/") for u in actual_urls if u}
    expected_set = {u.rstrip("/") for u in expected_urls if u}
    return bool(actual_set & expected_set)


def _matches_keywords(answer_text: str, expected_keywords: list[str]) -> bool:
    if not expected_keywords:
        return True
    lowered = answer_text.lower()
    return all(kw.lower() in lowered for kw in expected_keywords)


async def evaluate_dataset(
    cases: list[EvalCase],
    *,
    mode: Literal["retrieval", "full"],
    db: AsyncIOMotorDatabase | None,
    qdrant: AsyncQdrantClient,
    llm_provider: LLMProvider,
    embedding_provider: LLMProvider,
    settings: Settings,
) -> tuple[list[EvalCaseResult], dict[str, Any]]:
    """Run either fast `retrieval` evaluation or end-to-end `full` chat evaluation."""
    results: list[EvalCaseResult] = []
    eval_user_id = "eval-runner"

    for case in cases:
        start = time.perf_counter()

        if mode == "retrieval":
            rewritten, _ = await rewrite_query(case.question, case.history, llm_provider)
            ret = await retrieve_context(
                rewritten,
                qdrant=qdrant,
                embedding_provider=embedding_provider,
                settings=settings,
            )
            elapsed = max(0, int(round((time.perf_counter() - start) * 1000)))
            retrieved_urls = [c.url for c in ret.chunks]

            if case.should_abstain:
                abstention_ok = not ret.has_sufficient_evidence
                failure = "" if abstention_ok else f"False positive retrieval on {retrieved_urls}"
                results.append(
                    EvalCaseResult(
                        id=case.id,
                        category=case.category,
                        should_abstain=True,
                        passed=abstention_ok,
                        abstention_correct=abstention_ok,
                        latency_ms=elapsed,
                        retrieved_urls=retrieved_urls,
                        failure_reason=failure,
                    )
                )
            else:
                recall_ok = _has_url_overlap(retrieved_urls, case.expected_urls)
                failure = "" if recall_ok else "Expected URL missing from retrieved chunks"
                results.append(
                    EvalCaseResult(
                        id=case.id,
                        category=case.category,
                        should_abstain=False,
                        passed=recall_ok,
                        recall_hit=recall_ok,
                        latency_ms=elapsed,
                        retrieved_urls=retrieved_urls,
                        failure_reason=failure,
                    )
                )
            continue

        # mode == "full"
        assert db is not None, "MongoDB database handle is required for full evaluation mode."
        conv_id: str | None = None
        if case.history:
            from bson import ObjectId

            conv_oid = ObjectId()
            conv_id = str(conv_oid)
            now = datetime.now(timezone.utc)
            await db["conversations"].insert_one(
                {
                    "_id": conv_oid,
                    "user_id": eval_user_id,
                    "title": f"eval-{case.id}",
                    "created_at": now,
                    "updated_at": now,
                }
            )
            for idx, hist_msg in enumerate(case.history):
                await db["messages"].insert_one(
                    {
                        "_id": ObjectId(),
                        "conversation_id": conv_id,
                        "user_id": eval_user_id,
                        "role": hist_msg.role,
                        "content": hist_msg.content,
                        "citations": [],
                        "tools_used": [],
                        "created_at": now,
                    }
                )

        # Also inspect standalone retrieval recall for diagnostics
        rewritten, _ = await rewrite_query(case.question, case.history, llm_provider)
        diag_ret = await retrieve_context(
            rewritten,
            qdrant=qdrant,
            embedding_provider=embedding_provider,
            settings=settings,
        )
        retrieved_urls = [c.url for c in diag_ret.chunks]

        returned_citations: list[str] = []
        abstained = False
        deltas: list[str] = []
        cost_usd = 0.0
        cost_inr = 0.0
        latency_ms = 0
        created_conv_id = conv_id

        async for event in stream_chat_reply(
            user_id=eval_user_id,
            conversation_id=conv_id,
            user_message=case.question,
            db=db,
            qdrant=qdrant,
            llm_provider=llm_provider,
            embedding_provider=embedding_provider,
            settings=settings,
        ):
            if event["type"] == "metadata":
                created_conv_id = event.get("conversation_id", created_conv_id)
                returned_citations = [c["url"] for c in event.get("citations", [])]
                abstained = bool(event.get("abstained", False))
            elif event["type"] == "content":
                deltas.append(event.get("delta", ""))
            elif event["type"] == "end":
                usage = event.get("usage") or {}
                cost_usd = float(usage.get("cost_usd", 0.0))
                cost_inr = float(usage.get("cost_inr", 0.0))
                latency_ms = int(event.get("latency_ms", 0))

        # Clean up synthetic eval conversation/messages/usage records from MongoDB
        if created_conv_id:
            from bson import ObjectId

            await db["messages"].delete_many({"conversation_id": created_conv_id})
            await db["conversations"].delete_many({"_id": ObjectId(created_conv_id)})
            await db["usage_logs"].delete_many({"conversation_id": created_conv_id})

        answer_text = "".join(deltas).strip()
        preview = answer_text[:180].replace("\n", " ")

        if case.should_abstain:
            fallback_prefix = settings.fallback_message[:35].lower()
            emitted_fallback = abstained or (fallback_prefix in answer_text.lower())
            abstention_ok = emitted_fallback and len(returned_citations) == 0
            reasons = []
            if not emitted_fallback:
                reasons.append("Did not abstain with fallback message")
            if returned_citations:
                reasons.append(f"Hallucinated citations: {returned_citations}")
            results.append(
                EvalCaseResult(
                    id=case.id,
                    category=case.category,
                    should_abstain=True,
                    passed=abstention_ok,
                    abstention_correct=abstention_ok,
                    latency_ms=latency_ms,
                    cost_usd=cost_usd,
                    cost_inr=cost_inr,
                    retrieved_urls=retrieved_urls,
                    returned_citations=returned_citations,
                    answer_preview=preview,
                    failure_reason="; ".join(reasons),
                )
            )
        else:
            recall_ok = _has_url_overlap(retrieved_urls, case.expected_urls)
            citation_ok = _has_url_overlap(returned_citations, case.expected_urls)
            keyword_ok = _matches_keywords(answer_text, case.expected_keywords)
            passed = recall_ok and citation_ok and keyword_ok
            reasons = []
            if not recall_ok:
                reasons.append("Retrieval miss")
            if not citation_ok:
                reasons.append("Missing expected citation")
            if not keyword_ok:
                reasons.append(f"Missing expected keywords {case.expected_keywords}")
            results.append(
                EvalCaseResult(
                    id=case.id,
                    category=case.category,
                    should_abstain=False,
                    passed=passed,
                    recall_hit=recall_ok,
                    citation_hit=citation_ok,
                    keyword_hit=keyword_ok,
                    latency_ms=latency_ms,
                    cost_usd=cost_usd,
                    cost_inr=cost_inr,
                    retrieved_urls=retrieved_urls,
                    returned_citations=returned_citations,
                    answer_preview=preview,
                    failure_reason="; ".join(reasons),
                )
            )

    summary = compute_eval_summary(results, mode)
    return results, summary


def format_markdown_report(
    summary: dict[str, Any],
    results: list[EvalCaseResult],
    settings: Settings,
    *,
    note: str = "",
) -> str:
    """Format a Markdown evaluation report section suitable for docs/eval_results.md."""
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        f"## Eval Run — {timestamp} (`mode={summary['mode']}`)",
        "",
        f"- **Config:** `similarity_threshold={settings.similarity_threshold}`, "
        f"`rag_top_k={settings.rag_top_k}`, `chunk_max_chars={settings.chunk_max_chars}`, "
        f"`model={settings.gemini_model}`",
    ]
    if note:
        lines.append(f"- **Note:** {note}")
    lines.extend(
        [
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| Cases Passed | {summary['passed_cases']} / {summary['total_cases']} |",
            f"| Retrieval Recall@K | {summary['retrieval_recall_at_k']}% |",
            f"| Citation Accuracy | {summary['citation_accuracy'] if summary['citation_accuracy'] is not None else 'N/A'} |",
            f"| Keyword Grounding Rate | {summary['keyword_grounding_rate'] if summary['keyword_grounding_rate'] is not None else 'N/A'} |",
            f"| Abstention Accuracy | {summary['abstention_accuracy']}% |",
            f"| P50 Latency | {summary['p50_latency_ms']} ms |",
            f"| P95 Latency | {summary['p95_latency_ms']} ms |",
            f"| Avg Cost / Query | ${summary['avg_cost_usd']:.8f} (INR {summary['avg_cost_inr']:.6f}) |",
            "",
        ]
    )

    failures = [r for r in results if not r.passed]
    if failures:
        lines.append("### Failed Cases")
        lines.append("")
        for f in failures:
            lines.append(
                f"- **`{f.id}`** ({f.category}): {f.failure_reason} | "
                f"retrieved={f.retrieved_urls[:2]} | preview=`{f.answer_preview[:100]}`"
            )
        lines.append("")
    else:
        lines.append("All cases passed.")
        lines.append("")

    return "\n".join(lines)


def _print_console_summary(summary: dict[str, Any], results: list[EvalCaseResult]) -> None:
    print("\n=== RAG EVALUATION SUMMARY ===")
    for k, v in summary.items():
        print(f"  {k:26s}: {v}")

    failures = [r for r in results if not r.passed]
    if failures:
        print(f"\n=== FAILED CASES ({len(failures)}) ===")
        for f in failures:
            print(f"  - [{f.id}] ({f.category}): {f.failure_reason}")
            if f.answer_preview:
                print(f"      preview: {f.answer_preview}")
    else:
        print("\nAll evaluation cases passed!")


async def _run_cli(args: argparse.Namespace) -> int:
    settings = get_settings()
    if args.threshold is not None:
        settings = settings.model_copy(update={"similarity_threshold": args.threshold})

    cases = load_eval_cases(Path(args.dataset), tag=args.tag, limit=args.limit)
    if not cases:
        print("No evaluation cases matched filters.")
        return 1

    llm = get_llm_provider(None, settings)
    embedder = get_embedding_provider(settings)
    qdrant = AsyncQdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key, timeout=30.0)
    mongo = AsyncIOMotorClient(settings.mongo_url, serverSelectionTimeoutMS=5000)
    db = mongo[settings.mongo_db_name]

    try:
        results, summary = await evaluate_dataset(
            cases,
            mode=args.mode,
            db=db,
            qdrant=qdrant,
            llm_provider=llm,
            embedding_provider=embedder,
            settings=settings,
        )
    finally:
        await qdrant.close()
        mongo.close()

    _print_console_summary(summary, results)

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    section = format_markdown_report(summary, results, settings, note=args.note or "")
    if report_path.exists():
        existing = report_path.read_text(encoding="utf-8")
        report_path.write_text(existing.rstrip() + "\n\n---\n\n" + section, encoding="utf-8")
    else:
        header = "# RAG Evaluation Results\n\n"
        report_path.write_text(header + section, encoding="utf-8")
    print(f"\nReport written to {report_path}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run RAG retrieval or end-to-end evaluation.")
    parser.add_argument("--mode", choices=["retrieval", "full"], default="retrieval")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--tag", choices=["direct", "followup", "unanswerable"], default=None)
    parser.add_argument("--threshold", type=float, default=None, help="Override SIMILARITY_THRESHOLD for tuning")
    parser.add_argument("--note", type=str, default="", help="Optional note recorded in eval_results.md")
    parser.add_argument("--dataset", type=str, default=str(DEFAULT_DATASET_PATH))
    parser.add_argument("--report", type=str, default=str(DEFAULT_REPORT_PATH))
    args = parser.parse_args()

    raise SystemExit(asyncio.run(_run_cli(args)))


if __name__ == "__main__":
    main()
