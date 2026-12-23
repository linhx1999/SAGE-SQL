from __future__ import annotations

from core import generation_cost
from core.const import REPAIR_CONTINUATION_STAGE, REPAIR_PROBE_STAGE
from core.json_response import FORMAT_REMINDER, JSON_MAX_RETRIES, InvalidJSONObject, parse_object

import hashlib
import json
import math
import os
import threading
import time
import traceback
from datetime import datetime, timezone
from urllib.parse import urlsplit

import openai

from core.api_config import (
    API_TIMEOUT_SECONDS, LENGTH_MAX_ATTEMPTS, MODEL_NAME, OPENAI_API_BASE,
    OPENAI_API_KEY, length_retry_temperatures,
)

# A failed request leaves the question pending for the next batch invocation.
# Disable hidden SDK retries so every failed request is visible in our log.
SDK_MAX_RETRIES = 0
_max_tokens = os.getenv("MAX_TOKENS")
MAX_TOKENS = int(_max_tokens) if _max_tokens else None
TEMPERATURE = float(os.getenv("TEMPERATURE", "0"))
if not math.isfinite(TEMPERATURE) or not 0 <= TEMPERATURE <= 2:
    raise ValueError("TEMPERATURE must be a finite number between 0 and 2")


_thread_state = threading.local()
_client = None
_client_lock = threading.Lock()
_log_lock = threading.Lock()


class LLMCallError(RuntimeError):
    """Raised when an LLM call cannot produce a usable response."""


class EmptyLLMResponseError(RuntimeError):
    """Raised when a successful API response has no usable final content."""


class TokenLimitExceededError(EmptyLLMResponseError):
    """Raised whenever the server reports generation truncated by its limit."""


def _get_client():
    """Create one OpenAI 1.x/2.x client for the configured endpoint."""
    global _client
    if _client is not None:
        return _client

    with _client_lock:
        if _client is None:
            client_kwargs = {"max_retries": SDK_MAX_RETRIES, "timeout": API_TIMEOUT_SECONDS}
            if OPENAI_API_BASE:
                client_kwargs["base_url"] = OPENAI_API_BASE
                if urlsplit(OPENAI_API_BASE).hostname in {"127.0.0.1", "localhost", "::1"}:
                    client_kwargs["http_client"] = openai.DefaultHttpxClient(trust_env=False)
            if OPENAI_API_KEY:
                client_kwargs["api_key"] = OPENAI_API_KEY
            elif OPENAI_API_BASE:
                # Local OpenAI-compatible servers commonly require a non-empty
                # placeholder even when they do not authenticate requests.
                client_kwargs["api_key"] = "EMPTY"

            try:
                client_class = openai.OpenAI
            except AttributeError as ex:
                raise RuntimeError(
                    "openai>=1.0.0 is required; install the dependencies from "
                    "requirements.txt"
                ) from ex
            _client = client_class(**client_kwargs)

    return _client


def _get_thread_state():
    if not hasattr(_thread_state, "api_trace_json_path"):
        _thread_state.api_trace_json_path = None
        _thread_state.total_prompt_tokens = 0
        _thread_state.total_response_tokens = 0
        _thread_state.world_dict = {}
        _thread_state.last_call_diagnostics = {}
    return _thread_state


def init_llm_params(my_max_tokens=None):
    """Set the maximum number of output tokens for every model call."""
    global MAX_TOKENS
    if my_max_tokens is not None:
        if my_max_tokens <= 0:
            raise ValueError("max_tokens must be greater than 0")
        MAX_TOKENS = my_max_tokens
    print(f"LLM params -> max_tokens: {MAX_TOKENS}")


def init_log_path(my_log_path):
    state = _get_thread_state()
    state.total_prompt_tokens = 0
    state.total_response_tokens = 0
    state.world_dict = {}
    state.last_call_diagnostics = {}
    dir_name = os.path.dirname(my_log_path) or "."
    os.makedirs(dir_name, exist_ok=True)

    state.api_trace_json_path = os.path.join(dir_name, "api_trace.jsonl")


def _response_diagnostics(response) -> dict:
    choice = response.choices[0]
    message = choice.message
    extra = getattr(message, "model_extra", None) or {}
    reasoning = (
        extra.get("reasoning")
        or extra.get("reasoning_content")
        or getattr(message, "reasoning_content", None)
    )
    content = getattr(message, "content", None)
    tool_calls = getattr(message, "tool_calls", None) or []
    usage = getattr(response, "usage", None)
    details = getattr(usage, "completion_tokens_details", None) if usage else None
    reasoning_tokens = (
        details.get("reasoning_tokens") if isinstance(details, dict)
        else getattr(details, "reasoning_tokens", None)
    )
    return {
        "reasoning_tokens": reasoning_tokens,
        "finish_reason": getattr(choice, "finish_reason", None),
        "content_type": type(content).__name__,
        "content_chars": len(content) if isinstance(content, str) else None,
        "reasoning_chars": len(reasoning) if isinstance(reasoning, str) else None,
        "tool_call_count": len(tool_calls),
        "has_refusal": bool(getattr(message, "refusal", None)),
        "prompt_tokens": getattr(usage, "prompt_tokens", None) if usage else None,
        "completion_tokens": (
            getattr(usage, "completion_tokens", None) if usage else None
        ),
    }


def _response_text(response) -> str | None:
    content = response.choices[0].message.content
    if not isinstance(content, str):
        return None
    text = content.strip()
    return text or None


def _empty_response_error(stage: str, diagnostics: dict) -> EmptyLLMResponseError:
    error_class = (
        TokenLimitExceededError
        if diagnostics["finish_reason"] == "length"
        else EmptyLLMResponseError
    )
    return error_class(
        f"{stage} returned no usable final content: "
        f"finish_reason={diagnostics['finish_reason']!r}, "
        f"content_type={diagnostics['content_type']}, "
        f"reasoning_chars={diagnostics['reasoning_chars']}, "
        f"tool_call_count={diagnostics['tool_call_count']}, "
        f"has_refusal={diagnostics['has_refusal']}, "
        f"completion_tokens={diagnostics['completion_tokens']}"
    )


def api_func(prompt: str, system_prompt: str | None = None, *, temperature: float | None = None):
    state = _get_thread_state()
    state.last_call_diagnostics = {}
    request_kwargs = {}
    if MAX_TOKENS is not None:
        request_kwargs["max_tokens"] = MAX_TOKENS
    print(f"\nUse OpenAI model: {MODEL_NAME}\n")

    messages = [{"role": "user", "content": prompt}]
    if system_prompt:
        messages.insert(0, {"role": "system", "content": system_prompt})
    response = generation_cost.request(_get_client().chat.completions.create,
        model=MODEL_NAME,
        messages=messages,
        temperature=TEMPERATURE if temperature is None else temperature,
        **request_kwargs,
    )
    initial_diagnostics = _response_diagnostics(response)
    state.last_call_diagnostics = {"response": initial_diagnostics}
    if initial_diagnostics["finish_reason"] == "length":
        message = response.choices[0].message
        extra = getattr(message, "model_extra", None) or {}
        for field in ("reasoning", "reasoning_content", "content"):
            value = getattr(message, field, None) or extra.get(field)
            if isinstance(value, str):
                initial_diagnostics[field + "_tail"] = value[-1024:]
        raise TokenLimitExceededError(
            "LLM generation was truncated: finish_reason='length', "
            f"completion_tokens={initial_diagnostics['completion_tokens']}, "
            f"reasoning_tokens={initial_diagnostics['reasoning_tokens']}, "
            f"reasoning_chars={initial_diagnostics['reasoning_chars']}, "
            f"content_chars={initial_diagnostics['content_chars']}"
        )
    text = _response_text(response)
    if text is not None:
        return (
            text,
            initial_diagnostics["prompt_tokens"],
            initial_diagnostics["completion_tokens"],
        )

    state.last_call_diagnostics = {"response": initial_diagnostics}
    raise _empty_response_error("LLM response", initial_diagnostics)


def _format_exception(ex: Exception) -> tuple[str, str, str]:
    exception_class = type(ex).__name__
    exception_message = str(ex) or repr(ex)
    exception_traceback = "".join(
        traceback.format_exception(type(ex), ex, ex.__traceback__)
    ).strip()
    return exception_class, exception_message, exception_traceback


def _persist_call(state, record: dict) -> None:
    """Append one complete JSONL event, including when workers share a trace."""
    path = state.api_trace_json_path
    if path is None:
        return
    text = json.dumps(record, ensure_ascii=False, default=repr) + "\n"
    with _log_lock:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as fp:
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())


def _failure_kind(ex: Exception) -> str:
    if isinstance(ex, InvalidJSONObject):
        return "invalid_json"
    if isinstance(ex, TokenLimitExceededError):
        return "token_limit"
    if isinstance(ex, (TimeoutError, openai.APITimeoutError)):
        return "api_timeout"
    if isinstance(ex, EmptyLLMResponseError):
        return "empty_response"
    return "api_error"


def safe_call_llm(input_prompt: str, *, expect_json: bool = False, **kwargs) -> str | dict:
    call_id = generation_cost.begin_call(kwargs)
    state = _get_thread_state()
    state.last_call_diagnostics = {}
    started = time.monotonic()
    original_prompt = input_prompt
    json_retries = 0
    length_retries = 0
    retry_options = {}
    retry_temperatures = length_retry_temperatures(TEMPERATURE)
    length_attempts = 1 if kwargs.get("send_to") in {REPAIR_PROBE_STAGE, REPAIR_CONTINUATION_STAGE} else LENGTH_MAX_ATTEMPTS
    max_attempts = length_attempts + (JSON_MAX_RETRIES if expect_json else 0)
    metadata = {
        **kwargs,
        "call_id": call_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "model": MODEL_NAME,
        "max_tokens": MAX_TOKENS,
        "timeout_seconds": API_TIMEOUT_SECONDS,
        "sdk_max_retries": SDK_MAX_RETRIES,
        "max_attempts": max_attempts,
    }
    for attempt in range(1, max_attempts + 1):
        metadata["attempt"] = attempt
        metadata["temperature"] = retry_options.get("temperature", TEMPERATURE)
        try:
            sys_response, prompt_token, response_token = (
                api_func(input_prompt, kwargs["system_prompt"], **retry_options)
                if kwargs.get("system_prompt") else api_func(input_prompt, **retry_options)
            )
            result = parse_object(sys_response) if expect_json else sys_response
            break
        except Exception as ex:
            if expect_json and type(ex) is EmptyLLMResponseError:
                ex = InvalidJSONObject(str(ex))
            exception_class, exception_message, exception_traceback = _format_exception(ex)
            failure = {
                **metadata,
                "event": "llm_call_failure",
                "status": "failed",
                "failure_kind": _failure_kind(ex),
                "elapsed_seconds": time.monotonic() - started,
                "exception_class": exception_class,
                "exception_message": exception_message,
                "exception_traceback": exception_traceback,
                "prompt_chars": len(input_prompt),
                "prompt_sha256": hashlib.sha256(input_prompt.encode("utf-8")).hexdigest(),
                "llm_response_diagnostics": state.last_call_diagnostics,
            }
            _persist_call(state, failure)
            print(
                f"LLM call failed: idx={kwargs.get('idx')}, "
                f"stage={kwargs.get('send_to')}, {exception_class}: {exception_message}",
                flush=True,
            )
            if isinstance(ex, (InvalidJSONObject, TokenLimitExceededError)):
                diagnostics = state.last_call_diagnostics.get("response", {})
                state.total_prompt_tokens += diagnostics.get("prompt_tokens") or 0
                state.total_response_tokens += diagnostics.get("completion_tokens") or 0
                if isinstance(ex, InvalidJSONObject):
                    if json_retries >= JSON_MAX_RETRIES:
                        raise ex
                    json_retries += 1
                    input_prompt = original_prompt + FORMAT_REMINDER
                    continue
                if length_retries < length_attempts - 1:
                    retry_options["temperature"] = retry_temperatures[length_retries]
                    length_retries += 1
                    continue
            if isinstance(ex, EmptyLLMResponseError):
                raise
            raise LLMCallError(
                f"LLM call failed for model {MODEL_NAME}: "
                f"{exception_class}: {exception_message}"
            ) from ex

    state.total_prompt_tokens += prompt_token or 0
    state.total_response_tokens += response_token or 0
    record = {
        **metadata,
        "event": "llm_call_success",
        "status": "success",
        "elapsed_seconds": time.monotonic() - started,
        "response": "\n" + sys_response.strip() + "\n",
        "input_prompt": input_prompt.strip() + "\n",
        "prompt_token": prompt_token,
        "response_token": response_token,
        "cur_total_prompt_tokens": state.total_prompt_tokens,
        "cur_total_response_tokens": state.total_response_tokens,
        "llm_response_diagnostics": state.last_call_diagnostics,
    }
    _persist_call(state, record)
    return result


if __name__ == "__main__":
    from core.const import healthcheck_prompt

    res = safe_call_llm(healthcheck_prompt)
    print(res)
