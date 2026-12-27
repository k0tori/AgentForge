from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from src.config import has_model_credential, settings
from src.llm.errors import MESSAGES, ModelCallError

logger = logging.getLogger(__name__)

#: HTTP status the provider uses for "the account cannot pay for this request".
INSUFFICIENT_BALANCE_STATUS = 402


def _http_status(exc: BaseException) -> int | None:
    """Best-effort HTTP status of a provider error, without reading its body.

    The body can echo the request; only the numeric status is used, so no
    credential or prompt can reach a log line or a stored error.
    """
    for holder in (exc, getattr(exc, "response", None)):
        status = getattr(holder, "status_code", None)
        if isinstance(status, int):
            return status
    return None


@dataclass
class TokenUsage:
    """Token usage tracking per call."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass
class LLMClient:
    """Unified LLM client wrapping DeepSeek via OpenAI-compatible API."""

    _model: ChatOpenAI = field(init=False)
    _total_tokens: int = field(default=0, init=False)
    _max_retries: int = field(default=3, init=False)
    _base_delay: float = field(default=1.0, init=False)
    _max_delay: float = field(default=10.0, init=False)

    def __post_init__(self) -> None:
        self._model = ChatOpenAI(
            model=settings.DEEPSEEK_MODEL,
            api_key=settings.DEEPSEEK_API_KEY or "missing",
            base_url=settings.DEEPSEEK_BASE_URL,
            temperature=settings.TEMPERATURE,
            reasoning_effort=settings.DEEPSEEK_REASONING_EFFORT or None,
            max_tokens=4096,
            timeout=settings.LLM_TIMEOUT_SECONDS,
            max_retries=0,
        )

    async def _retry_with_backoff(self, func, *args, **kwargs):
        """Execute function with exponential backoff retry."""
        last_exception = None
        for attempt in range(self._max_retries):
            try:
                return await func(*args, **kwargs)
            except Exception as e:
                last_exception = e
                status = _http_status(e)
                # Retrying an invalid request, expired key or empty balance
                # cannot fix it. Avoid logging provider bodies or prompts.
                if status is not None and 400 <= status < 500 and status not in {408, 409, 429}:
                    raise
                reason = f"HTTP {status}" if status is not None else type(e).__name__
                if attempt < self._max_retries - 1:
                    delay = min(self._base_delay * (2 ** attempt), self._max_delay)
                    logger.warning(
                        "LLM call failed (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1,
                        self._max_retries,
                        delay,
                        reason,
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.error(
                        "LLM call failed after %d attempts: %s",
                        self._max_retries,
                        reason,
                    )
        raise last_exception

    async def chat(
        self,
        messages: list[BaseMessage],
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
    ) -> AIMessage:
        """Send messages to the LLM and return the response with retry."""
        if not has_model_credential():
            raise ModelCallError("missing_model_config", MESSAGES["missing_model_config"])
        kwargs: dict = {}
        if tools:
            kwargs["tools"] = tools
        if tool_choice:
            kwargs["tool_choice"] = tool_choice

        try:
            response: AIMessage = await asyncio.wait_for(
                self._retry_with_backoff(self._model.ainvoke, messages, **kwargs),
                timeout=settings.LLM_TIMEOUT_SECONDS * self._max_retries,
            )
        except TimeoutError:
            raise ModelCallError("model_timeout", MESSAGES["model_timeout"]) from None
        except ModelCallError:
            raise
        except Exception as exc:
            if _http_status(exc) == INSUFFICIENT_BALANCE_STATUS:
                raise ModelCallError(
                    "model_insufficient_balance",
                    MESSAGES["model_insufficient_balance"],
                ) from None
            raise ModelCallError("model_failed", MESSAGES["model_failed"]) from None

        # Track token usage
        if hasattr(response, "usage_metadata") and response.usage_metadata:
            usage = response.usage_metadata
            self._total_tokens += usage.get("total_tokens", 0)

        return response

    @property
    def total_tokens_used(self) -> int:
        return self._total_tokens

    def build_messages(
        self,
        system_prompt: str,
        user_content: str,
        history: list[BaseMessage] | None = None,
    ) -> list[BaseMessage]:
        """Build a message list from system prompt, optional history, and user content."""
        msgs: list[BaseMessage] = [SystemMessage(content=system_prompt)]
        if history:
            msgs.extend(history)
        msgs.append(HumanMessage(content=user_content))
        return msgs
