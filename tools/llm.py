# tools/llm.py
from __future__ import annotations

import os
import hashlib

from dotenv import load_dotenv
from openai import OpenAI

from tracer import Span
from budget import BudgetExceededError

load_dotenv()

client = OpenAI(
    api_key=os.getenv("DEEPSEEK_API_KEY"),
    base_url="https://api.deepseek.com/v1",
)

LIGHT_MODEL = os.getenv("LLM_MODEL_LIGHT", "deepseek-flash")
HEAVY_MODEL = os.getenv(
    "LLM_MODEL_HEAVY",
    os.getenv("LLM_MODEL_DEFAULT", "deepseek-flash"),
)


def _select_model(span_name: str) -> str:
    if span_name.startswith(("Analyzer", "Reviewer")):
        return LIGHT_MODEL
    return HEAVY_MODEL


_FALLBACK_ELIGIBLE_ERRORS = (
    "RateLimitError",
    "APITimeoutError",
    "APIConnectionError",
    "InternalServerError",
    "ServiceUnavailableError",
)


def _is_fallback_eligible(e: Exception) -> bool:
    name = type(e).__name__
    if name in _FALLBACK_ELIGIBLE_ERRORS:
        return True
    mro_names = {c.__name__ for c in type(e).__mro__}
    return bool(mro_names & set(_FALLBACK_ELIGIBLE_ERRORS))


def _select_fallback(primary: str) -> str | None:
    fb = os.getenv("LLM_MODEL_FALLBACK", "").strip()
    if fb and fb != primary:
        return fb
    return None


def _digest(s: str) -> str:
    return hashlib.sha256(str(s).encode("utf-8")).hexdigest()[:16]


def call_llm(
    system_prompt,
    user_content,
    trace,
    span_name,
    model: str | None = None,
    max_tokens: int = 4096,
    # ---- 内部兼容注入点（tasks.py wrapper 用；直接调用可忽略）----
    _client=None,
    _select_model_fn=None,
    _is_fallback_eligible_fn=None,
    _select_fallback_fn=None,
):
    client_ = _client if _client is not None else client
    select_model = _select_model_fn or _select_model
    is_fallback_eligible = _is_fallback_eligible_fn or _is_fallback_eligible
    select_fallback = _select_fallback_fn or _select_fallback

    if model is None:
        model = select_model(span_name)

    tracker = getattr(trace, "budget_tracker", None)
    if tracker is not None:
        tracker.check_tokens(trace.total_prompt_tokens, trace.total_completion_tokens)
        tracker.check_duration()

    input_digest = _digest(f"{system_prompt}\x00{user_content}")

    candidates = [model]
    fb = select_fallback(model)
    if fb:
        candidates.append(fb)

    last_error: Exception | None = None
    for i, m in enumerate(candidates):
        span = Span(span_name)
        span.set_attribute("model", m)
        span.set_attribute("input_digest", input_digest)
        if i > 0:
            span.set_attribute("fallback_from", model)
        try:
            with span:
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ]
                response = client_.chat.completions.create(
                    model=m,
                    messages=messages,
                    temperature=0.1,
                    max_tokens=max_tokens,
                )
                completion = response.choices[0].message.content
                trace.record_tokens(
                    response.usage.prompt_tokens,
                    response.usage.completion_tokens,
                )
                span.set_attribute(
                    "tokens",
                    f"in:{response.usage.prompt_tokens}, out:{response.usage.completion_tokens}",
                )
                span.set_attribute("output_digest", _digest(completion or ""))
                span.set_attribute(
                    "budget_used",
                    f"in:{trace.total_prompt_tokens}, out:{trace.total_completion_tokens}",
                )
            trace.add_span(span)

            if tracker is not None:
                tracker.check_tokens(
                    trace.total_prompt_tokens, trace.total_completion_tokens
                )

            return completion
        except BudgetExceededError:
            span.set_attribute("error", "BudgetExceededError")
            span.set_attribute(
                "budget_used",
                f"in:{trace.total_prompt_tokens}, out:{trace.total_completion_tokens}",
            )
            trace.add_span(span)
            raise
        except Exception as e:
            span.set_attribute("error", type(e).__name__)
            span.set_attribute(
                "budget_used",
                f"in:{trace.total_prompt_tokens}, out:{trace.total_completion_tokens}",
            )
            trace.add_span(span)
            last_error = e
            if is_fallback_eligible(e) and i < len(candidates) - 1:
                print(f"⚠️ 模型 {m} 失败 ({type(e).__name__})，fallback 到 {candidates[i + 1]}")
                continue
            raise

    raise last_error if last_error else RuntimeError("call_llm 无候选模型成功")