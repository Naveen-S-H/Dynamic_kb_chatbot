from collections.abc import AsyncIterator
from datetime import datetime, timezone
import json
import logging
import re
import time
from typing import Any

from bson import ObjectId
import httpx
from motor.motor_asyncio import AsyncIOMotorDatabase
from qdrant_client import AsyncQdrantClient

from app.config import Settings
from app.core.ingestion.ssrf import SSRFError
from app.core.llm.base import ChatMessage, LLMProvider, LLMProviderError, TokenUsage
from app.core.llm.pricing import compute_cost_inr, log_usage
from app.core.retrieval.rewriter import rewrite_query
from app.core.retrieval.search import RetrievalResult
from app.core.tools.registry import (
    build_tool_catalog,
    execute_webhook,
    format_retrieval_context,
    run_capture_lead,
    run_search_kb,
)

logger = logging.getLogger(__name__)

_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def _add_usage(acc: TokenUsage, delta: TokenUsage | None) -> TokenUsage:
    if delta is None:
        return acc
    return TokenUsage(
        input_tokens=acc.input_tokens + delta.input_tokens,
        output_tokens=acc.output_tokens + delta.output_tokens,
        cost_usd=round(acc.cost_usd + delta.cost_usd, 8),
        cost_inr=round(acc.cost_inr + delta.cost_inr, 8),
    )


def _parse_planner_json(raw_text: str) -> dict[str, Any] | None:
    """Parse strict JSON tool-planner output, stripping optional markdown code fences."""
    cleaned = _JSON_FENCE_RE.sub("", raw_text).strip()
    if not cleaned.startswith("{"):
        return None
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _build_planner_system_prompt(
    bot_persona: str,
    system_instructions: str,
    tools_json: str,
) -> str:
    return (
        f"You are {bot_persona}. {system_instructions}\n"
        "You decide the next step in a tool-using RAG pipeline.\n"
        "Available tools (JSON):\n"
        f"{tools_json}\n\n"
        "Respond ONLY with a single JSON object using one of these shapes:\n"
        '1) Call a tool: {"action": "tool", "tool_name": "<name>", "arguments": {<args>}}\n'
        '2) Ready to answer: {"action": "answer", "needs_kb": true}\n'
        "Rules:\n"
        "- For any product, technical, or documentation question, call `search_kb` first unless you already searched and got results.\n"
        "- Call `capture_lead` when the user provides their name and email for follow-up.\n"
        "- Only set `\"needs_kb\": false` for pure greetings/pleasantries like \"hi\" or \"thanks\"."
    )


def _build_answer_system_prompt(
    bot_persona: str,
    system_instructions: str,
) -> str:
    return (
        f"You are {bot_persona}. {system_instructions}\n"
        "Answer clearly and concisely using ONLY the verified tool results and retrieved "
        "knowledge-base context provided below.\n"
        "Cite supporting documentation facts inline using bracketed numbers like [1], [2].\n"
        "Do NOT invent facts, URLs, or capabilities not present in the context."
    )


def _derive_session_title(first_message: str) -> str:
    words = first_message.strip().split()
    if not words:
        return "New Conversation"
    snippet = " ".join(words[:5])
    return snippet[:60] + ("..." if len(words) > 5 else "")


async def _load_runtime_chat_settings(
    db: AsyncIOMotorDatabase,
    settings: Settings,
) -> dict[str, Any]:
    doc = await db["settings"].find_one({"_id": "chat_settings"})
    return {
        "persona": (doc or {}).get("persona") or "a helpful technical documentation assistant",
        "system_instructions": (doc or {}).get("system_instructions")
        or "Be accurate, concise, and transparent when information is unavailable.",
        "top_k": int((doc or {}).get("top_k") or settings.rag_top_k),
        "similarity_threshold": float(
            (doc or {}).get("similarity_threshold")
            if (doc or {}).get("similarity_threshold") is not None
            else settings.similarity_threshold
        ),
        "fallback_message": (doc or {}).get("fallback_message") or settings.fallback_message,
    }


async def stream_chat_reply(
    *,
    user_id: str,
    conversation_id: str | None,
    user_message: str,
    db: AsyncIOMotorDatabase,
    qdrant: AsyncQdrantClient,
    llm_provider: LLMProvider,
    embedding_provider: LLMProvider,
    settings: Settings,
    http_client: httpx.AsyncClient | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Decoupled RAG + tool-calling + NDJSON-event generator shared by app and future widget."""
    started_at = time.perf_counter()
    cleaned_message = user_message.strip()

    is_new_conversation = conversation_id is None
    conv_oid = ObjectId() if is_new_conversation else ObjectId(conversation_id)
    conv_id = str(conv_oid)
    assistant_msg_oid = ObjectId()
    assistant_msg_id = str(assistant_msg_oid)

    total_usage = TokenUsage()
    tools_used: list[str] = []
    assistant_chunks: list[str] = []
    citations_payload: list[dict[str, Any]] = []
    abstained = False
    errored = False

    try:
        bot_cfg = await _load_runtime_chat_settings(db, settings)
        webhooks = await db["webhooks"].find({"is_active": True}).to_list(length=50)
        webhook_map = {wh["name"]: wh for wh in webhooks}

        history_messages: list[ChatMessage] = []
        if not is_new_conversation and settings.max_history_turns > 0:
            raw_msgs = (
                await db["messages"]
                .find({"conversation_id": conv_id})
                .sort("created_at", 1)
                .to_list(length=settings.max_history_turns * 2)
            )
            for msg in raw_msgs[-(settings.max_history_turns * 2) :]:
                role = msg.get("role")
                content = str(msg.get("content") or "")
                if role in {"user", "assistant"} and content:
                    history_messages.append(ChatMessage(role=role, content=content))

        # 1. Conversational query rewrite (skipped automatically on Turn 1)
        rewritten_query, rewrite_usage = await rewrite_query(
            cleaned_message,
            history_messages,
            llm_provider,
        )
        total_usage = _add_usage(total_usage, rewrite_usage)

        # 2. Bounded agentic tool loop
        tool_catalog = build_tool_catalog(webhooks)
        tools_json = json.dumps([t.model_dump() for t in tool_catalog], indent=2)
        planner_system = _build_planner_system_prompt(
            bot_cfg["persona"],
            bot_cfg["system_instructions"],
            tools_json,
        )

        planner_messages = [
            *history_messages,
            ChatMessage(
                role="user",
                content=f"User message: {cleaned_message}\nStandalone search query: {rewritten_query}",
            ),
        ]

        latest_retrieval: RetrievalResult | None = None
        other_tool_resolved = False
        tool_observations: list[str] = []
        explicit_allow_without_kb = False

        for _ in range(settings.max_tool_iterations):
            try:
                plan_resp = await llm_provider.generate(
                    system=planner_system,
                    messages=planner_messages,
                    temperature=0.0,
                )
                total_usage = _add_usage(total_usage, plan_resp.usage)
                decision = _parse_planner_json(plan_resp.text)
            except LLMProviderError as exc:
                logger.warning("Planner step failed (%s); falling back to KB search", exc)
                decision = None

            if decision is None:
                # Non-JSON planner response (or fallback): perform KB retrieval as safe default.
                if latest_retrieval is None and not other_tool_resolved:
                    latest_retrieval = await run_search_kb(
                        rewritten_query,
                        qdrant=qdrant,
                        embedding_provider=embedding_provider,
                        settings=settings,
                        top_k=bot_cfg["top_k"],
                        similarity_threshold=bot_cfg["similarity_threshold"],
                    )
                    tools_used.append("search_kb")
                    if latest_retrieval.has_sufficient_evidence:
                        tool_observations.append(
                            "Knowledge Base Search Results:\n"
                            + format_retrieval_context(latest_retrieval)
                        )
                break

            action = str(decision.get("action", "")).lower()
            if action == "answer":
                needs_kb = decision.get("needs_kb", True)
                if needs_kb is False and latest_retrieval is None and not other_tool_resolved:
                    explicit_allow_without_kb = True
                elif latest_retrieval is None and not other_tool_resolved:
                    latest_retrieval = await run_search_kb(
                        rewritten_query,
                        qdrant=qdrant,
                        embedding_provider=embedding_provider,
                        settings=settings,
                        top_k=bot_cfg["top_k"],
                        similarity_threshold=bot_cfg["similarity_threshold"],
                    )
                    tools_used.append("search_kb")
                    if latest_retrieval.has_sufficient_evidence:
                        tool_observations.append(
                            "Knowledge Base Search Results:\n"
                            + format_retrieval_context(latest_retrieval)
                        )
                break

            if action == "tool":
                tool_name = str(decision.get("tool_name") or "").strip()
                raw_args = decision.get("arguments")
                args = raw_args if isinstance(raw_args, dict) else {}

                if tool_name == "search_kb":
                    search_query = str(args.get("query") or rewritten_query).strip()
                    latest_retrieval = await run_search_kb(
                        search_query,
                        qdrant=qdrant,
                        embedding_provider=embedding_provider,
                        settings=settings,
                        top_k=bot_cfg["top_k"],
                        similarity_threshold=bot_cfg["similarity_threshold"],
                    )
                    tools_used.append("search_kb")
                    if latest_retrieval.has_sufficient_evidence:
                        observation = (
                            "Tool `search_kb` returned:\n"
                            + format_retrieval_context(latest_retrieval)
                        )
                    else:
                        observation = (
                            "Tool `search_kb` returned NO chunks above the similarity threshold."
                        )
                    tool_observations.append(observation)
                    planner_messages.append(ChatMessage(role="assistant", content=plan_resp.text))
                    planner_messages.append(ChatMessage(role="user", content=observation))
                    continue

                if tool_name == "capture_lead":
                    try:
                        lead_result = await run_capture_lead(
                            db,
                            user_id=user_id,
                            conversation_id=conv_id,
                            name=str(args.get("name") or ""),
                            email=str(args.get("email") or ""),
                            phone=str(args.get("phone") or ""),
                            notes=str(args.get("notes") or cleaned_message),
                        )
                        tools_used.append("capture_lead")
                        other_tool_resolved = True
                        observation = f"Tool `capture_lead` succeeded: {json.dumps(lead_result)}"
                    except Exception as exc:
                        observation = f"Tool `capture_lead` validation error: {exc}"
                    tool_observations.append(observation)
                    planner_messages.append(ChatMessage(role="assistant", content=plan_resp.text))
                    planner_messages.append(ChatMessage(role="user", content=observation))
                    continue

                if tool_name in webhook_map:
                    try:
                        wh_res = await execute_webhook(
                            webhook_map[tool_name],
                            args,
                            client=http_client,
                        )
                        tools_used.append(tool_name)
                        other_tool_resolved = True
                        observation = f"Tool `{tool_name}` succeeded: {json.dumps(wh_res)}"
                    except (SSRFError, Exception) as exc:
                        observation = f"Tool `{tool_name}` failed: {exc}"
                    tool_observations.append(observation)
                    planner_messages.append(ChatMessage(role="assistant", content=plan_resp.text))
                    planner_messages.append(ChatMessage(role="user", content=observation))
                    continue

                observation = f"Unknown tool `{tool_name}`."
                planner_messages.append(ChatMessage(role="assistant", content=plan_resp.text))
                planner_messages.append(ChatMessage(role="user", content=observation))
                continue

            break

        # 3. Grounded abstention gate
        has_kb_evidence = bool(latest_retrieval and latest_retrieval.has_sufficient_evidence)
        abstained = (
            not explicit_allow_without_kb
            and not has_kb_evidence
            and not other_tool_resolved
        )

        if has_kb_evidence and latest_retrieval is not None:
            citations_payload = [c.model_dump() for c in latest_retrieval.citations]

        yield {
            "type": "metadata",
            "conversation_id": conv_id,
            "message_id": assistant_msg_id,
            "citations": citations_payload,
            "tools_used": tools_used,
            "abstained": abstained,
        }

        if abstained:
            fallback = bot_cfg["fallback_message"]
            words = fallback.split(" ")
            for idx, word in enumerate(words):
                delta = word if idx == 0 else f" {word}"
                assistant_chunks.append(delta)
                yield {"type": "content", "delta": delta}
        else:
            answer_system = _build_answer_system_prompt(
                bot_cfg["persona"],
                bot_cfg["system_instructions"],
            )
            context_block = (
                "\n\n".join(tool_observations)
                if tool_observations
                else "No external tool context required."
            )
            answer_messages = [
                *history_messages,
                ChatMessage(
                    role="user",
                    content=(
                        f"Question: {cleaned_message}\n\n"
                        f"Verified Context & Tool Outputs:\n{context_block}"
                    ),
                ),
            ]

            async for event in llm_provider.stream(
                system=answer_system,
                messages=answer_messages,
                temperature=0.2,
            ):
                if event.type == "text" and event.delta:
                    assistant_chunks.append(event.delta)
                    yield {"type": "content", "delta": event.delta}
                elif event.type == "usage" and event.usage is not None:
                    total_usage = _add_usage(total_usage, event.usage)
                elif event.type == "error":
                    errored = True
                    yield {"type": "error", "error": event.error or "Stream error"}

        # 4. Persist messages, conversation metadata, and usage logs
        now = datetime.now(timezone.utc)
        assistant_text = "".join(assistant_chunks).strip()

        if is_new_conversation:
            await db["conversations"].insert_one(
                {
                    "_id": conv_oid,
                    "user_id": user_id,
                    "title": _derive_session_title(cleaned_message),
                    "created_at": now,
                    "updated_at": now,
                }
            )
        else:
            await db["conversations"].update_one(
                {"_id": conv_oid},
                {"$set": {"updated_at": now}},
            )

        await db["messages"].insert_one(
            {
                "_id": ObjectId(),
                "conversation_id": conv_id,
                "user_id": user_id,
                "role": "user",
                "content": cleaned_message,
                "citations": [],
                "tools_used": [],
                "created_at": now,
            }
        )

        if assistant_text:
            await db["messages"].insert_one(
                {
                    "_id": assistant_msg_oid,
                    "conversation_id": conv_id,
                    "user_id": user_id,
                    "role": "assistant",
                    "content": assistant_text,
                    "citations": citations_payload,
                    "tools_used": tools_used,
                    "abstained": abstained,
                    "created_at": datetime.now(timezone.utc),
                }
            )

        latency_ms = max(0, int(round((time.perf_counter() - started_at) * 1000)))
        if total_usage.input_tokens or total_usage.output_tokens:
            cost_inr = (
                total_usage.cost_inr
                if total_usage.cost_inr > 0
                else compute_cost_inr(total_usage.cost_usd, settings.usd_to_inr_rate)
            )
            await log_usage(
                db,
                user_id=user_id,
                conversation_id=conv_id,
                provider=llm_provider.provider_name,
                model=settings.gemini_model
                if llm_provider.provider_name == "gemini"
                else settings.groq_model,
                input_tokens=total_usage.input_tokens,
                output_tokens=total_usage.output_tokens,
                cost_usd=total_usage.cost_usd,
                cost_inr=cost_inr,
                latency_ms=latency_ms,
            )

    except Exception as exc:
        errored = True
        logger.exception("Chat pipeline error for conversation %s", conv_id)
        yield {"type": "error", "error": str(exc) or exc.__class__.__name__}
    finally:
        latency_ms = max(0, int(round((time.perf_counter() - started_at) * 1000)))
        yield {
            "type": "end",
            "conversation_id": conv_id,
            "message_id": assistant_msg_id,
            "usage": total_usage.model_dump(),
            "latency_ms": latency_ms,
            "errored": errored,
        }
