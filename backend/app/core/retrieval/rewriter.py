import logging

from app.core.llm.base import ChatMessage, LLMProvider, LLMProviderError, TokenUsage

logger = logging.getLogger(__name__)

_REWRITE_SYSTEM_PROMPT = (
    "You rewrite a user's follow-up question into a single standalone search query "
    "for a technical documentation knowledge base. Resolve pronouns and missing context "
    "using the recent conversation, keep key technical terms, and return ONLY the rewritten "
    "query text with no quotes or explanation."
)


async def rewrite_query(
    user_message: str,
    recent_messages: list[ChatMessage],
    llm_provider: LLMProvider,
) -> tuple[str, TokenUsage]:
    """Condense a follow-up question into a standalone query when history exists."""
    cleaned = user_message.strip()
    if not cleaned or not recent_messages:
        return cleaned, TokenUsage()

    history_window = recent_messages[-6:]
    history_lines = [
        f"{msg.role.upper()}: {msg.content.strip()}"
        for msg in history_window
        if msg.content.strip()
    ]
    if not history_lines:
        return cleaned, TokenUsage()

    prompt_content = (
        "Conversation history:\n"
        + "\n".join(history_lines)
        + f"\n\nFollow-up message: {cleaned}\nStandalone search query:"
    )

    try:
        response = await llm_provider.generate(
            system=_REWRITE_SYSTEM_PROMPT,
            messages=[ChatMessage(role="user", content=prompt_content)],
            temperature=0.0,
        )
        rewritten = response.text.strip().strip('"').strip("'")
        if not rewritten:
            return cleaned, response.usage
        return rewritten, response.usage
    except LLMProviderError as exc:
        logger.warning("Query rewrite failed (%s); falling back to raw query", exc)
        return cleaned, TokenUsage()
