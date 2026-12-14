"""Centralized Google AI Studio LLM client — OpenAI-compatible, lazy-initialized.

Importing this module does not require GOOGLE_API_KEY to be set;
the key is read on first client access so test environments that stub
the client can import without crashing.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
from dataclasses import dataclass
from typing import Generic, TypeVar

from openai import APIConnectionError, APITimeoutError, OpenAI, OpenAIError, RateLimitError
from pydantic import BaseModel, ValidationError

from backend.llm import throttle

_client: OpenAI | None = None
_client_lock = threading.Lock()

GOOGLE_AI_STUDIO_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_MODEL = "gemma-4-31b-it"

# Rejected credentials or depleted billing fail every request until a human
# fixes the account, so they pause the provider like a quota error rather
# than counting against individual pages.
_ACCOUNT_ERROR_STATUS_CODES = frozenset({401, 402, 403})
ACCOUNT_ERROR_RETRY_SECONDS = 600.0


def get_client() -> OpenAI:
    """Return a shared OpenAI SDK instance pointed at Google AI Studio."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = OpenAI(
                    base_url=GOOGLE_AI_STUDIO_BASE_URL,
                    api_key=os.environ.get("GOOGLE_API_KEY"),
                    # The worker owns backoff; SDK retries otherwise issue
                    # additional requests before it can respect the quota.
                    max_retries=0,
                    timeout=300.0,
                )
                _throttle_completions(_client)
    return _client


def _throttle_completions(client: OpenAI) -> None:
    """Route every chat completion of the shared client through the limiter.

    Disambiguation and description calls use the client directly, so the
    per-minute caps are enforced here rather than in extract_json.
    """
    completions = client.chat.completions
    create = completions.create

    def throttled_create(*args, **kwargs):
        _warn_if_connection_held()
        share, lane = throttle.current_share()
        tokens = throttle.estimate_prompt_tokens(kwargs.get("messages"))
        reservation = throttle.limiter.acquire(tokens, share, lane)
        try:
            response = create(*args, **kwargs)
        except RateLimitError as e:
            # A prompt larger than the whole minute's quota is refused however
            # long everyone waits: don't hold the other callers back for it.
            if not throttle.exceeds_minute_budget(tokens, _input_token_limit(e)):
                throttle.limiter.pause(_parse_retry_after(e))
            raise
        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", None)
        throttle.limiter.settle(reservation, prompt_tokens if isinstance(prompt_tokens, int) else None)
        return response

    completions.create = throttled_create


_held_warned: set[str] = set()


def _warn_if_connection_held() -> None:
    """An LLM call takes up to the 300 s timeout: a pooled DB connection held
    across it is unavailable to everyone else that long (production, 2 Dec
    2026). Log each offending call site once."""
    try:
        from backend.database.connection import connections_held_by_current_thread
        held = connections_held_by_current_thread()
    except Exception:
        return
    new = [h for h in held if h.split(" from ", 1)[-1] not in _held_warned]
    if new:
        _held_warned.update(h.split(" from ", 1)[-1] for h in new)
        logging.warning("LLM call while holding %d DB connection(s): %s", len(held), "; ".join(held))


def get_model() -> str:
    """Return the configured LLM model. Override with LLM_MODEL env var."""
    return os.environ.get("LLM_MODEL", DEFAULT_MODEL)


T = TypeVar("T", bound=BaseModel)

_THOUGHT_BLOCK_RE = re.compile(
    r"<(thought|think|thinking)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL,
)


@dataclass
class StructuredResponse(Generic[T]):
    """Result of a schema-guided LLM call.

    `parsed` is None when the model output failed validation after all
    retries, or the API call raised. `usage` is the OpenAI-compat usage
    object from the final successful API response (or None if the API
    call itself raised). `retry_after` is set when the failure affects the
    whole provider rather than this prompt: a rate-limit error (with its
    suggested wait) or an account error such as depleted billing.
    `truncated` is set when the output hit max_tokens (finish_reason
    "length") and did not parse, or the request timed out while the model
    was still writing; repeating the same prompt would only be cut off
    again, so the caller should send less input per call instead.
    """
    parsed: T | None
    usage: object | None
    retry_after: float | None = None
    truncated: bool = False
    # A server-side (5xx) or connection failure: not this prompt's fault, so
    # it must not count toward the persisted per-page backoff.
    provider_error: bool = False
    # The request hit its timeout (also sets truncated).
    timed_out: bool = False
    # Refused (429) because the prompt alone is larger than the key's
    # per-minute input-token quota: it can never succeed as it is, so the
    # caller should send less input (retry_after stays None).
    oversized: bool = False


_SCHEMA_METADATA_KEYS = {"$defs", "title", "description", "default"}


def _inline_refs(schema: dict) -> dict:
    """Resolve $ref and strip metadata keys unsupported by Google AI Studio."""
    defs = schema.pop("$defs", {})

    def resolve(node, inside_properties=False):
        if isinstance(node, dict):
            if "$ref" in node:
                ref_name = node["$ref"].rsplit("/", 1)[-1]
                return resolve(dict(defs[ref_name]))
            result = {}
            for k, v in node.items():
                if not inside_properties and k in _SCHEMA_METADATA_KEYS:
                    continue
                result[k] = resolve(v, inside_properties=(k == "properties"))
            return result
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    return resolve(schema)


def build_json_schema_format(model_class: type[BaseModel]) -> dict:
    """Build a response_format dict for JSON-schema-guided decoding."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": model_class.__name__,
            "schema": _inline_refs(model_class.model_json_schema()),
            "strict": False,
        },
    }


def _input_token_limit(error: RateLimitError) -> int | None:
    """The per-minute input-token limit a Google 429 names, if it names one.

    The body says e.g. "Quota exceeded for metric:
    generativelanguage.googleapis.com/generate_content_paid_tier_input_token_count,
    limit: 16000".
    """
    match = re.search(r"input_token_count\b[^0-9]{0,40}?limit:\s*(\d+)", str(error))
    return int(match.group(1)) if match else None


def _parse_retry_after(error: RateLimitError) -> float:
    """Extract the retry delay from a Google AI Studio RateLimitError.

    The Google API returns retry info in error.body as a dict with
    'error.details[].retryDelay' as a string like "57s". Falls back
    to 60s if parsing fails.
    """
    delays = []
    # Google may wrap errors in a list, or the SDK may already unwrap
    # the 'error' object. Inspect RetryInfo in all supported shapes.
    def visit(value):
        if isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, dict):
            delay = value.get("retryDelay")
            if isinstance(delay, str) and re.fullmatch(r"\d+(?:\.\d+)?s", delay):
                parsed = float(delay[:-1])
                if math.isfinite(parsed):
                    delays.append(parsed)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    visit(child)
    visit(error.body)
    try:
        header = error.response.headers.get("retry-after")
        if isinstance(header, (str, int, float)):
            delay = float(header)
            if math.isfinite(delay) and delay >= 0:
                delays.append(delay)
    except (AttributeError, TypeError, ValueError):
        pass
    return max(delays) if delays else 60.0


def extract_json(
    prompt: str,
    model_class: type[T],
    *,
    max_tokens: int = 8000,
    retries: int = 1,
    temperature: float = 0.0,
    timeout: float | None = None,
) -> StructuredResponse[T]:
    """Call the LLM with JSON-schema-guided decoding and return a validated Pydantic instance.

    Uses `response_format={"type": "json_schema", ...}` so the provider
    constrains output at decode time. On Pydantic ValidationError or
    JSONDecodeError we retry up to `retries` times with a clarification
    appended to the prompt. Returns a StructuredResponse whose `parsed`
    is None on unrecoverable failure (callers treat this like an empty
    extraction). `timeout` caps this request below the client's 300 s.
    """
    client = get_client()
    extra = {"timeout": timeout} if timeout is not None else {}
    model = get_model()
    response_format = build_json_schema_format(model_class)

    attempts = retries + 1
    last_usage: object | None = None

    clarified_prompt: str | None = None
    for attempt in range(attempts):
        if attempt > 0 and clarified_prompt is None:
            clarified_prompt = (
                f"{prompt}\n\n"
                f"Your previous response did not match the required schema. "
                f"Return ONLY a JSON object matching the schema exactly. "
                f"Do not include any prose, code fences, or commentary."
            )
        message_content = prompt if attempt == 0 else clarified_prompt
        try:
            # An extraction worker lets the others save their pages meanwhile.
            with throttle.extraction_gate.released():
                completion = client.chat.completions.create(
                    model=model,
                    messages=[{"role": "user", "content": message_content}],
                    response_format=response_format,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    **extra,
                )
        except RateLimitError as e:
            prompt_tokens = throttle.estimate_prompt_tokens([{"content": message_content}])
            limit = _input_token_limit(e)
            if throttle.exceeds_minute_budget(prompt_tokens, limit):
                logging.warning("LLM refused a prompt of ~%d input tokens, more than the per-minute "
                                "limit of %d: a failure of this prompt, not a quota to wait out",
                                prompt_tokens, limit or throttle.limiter.tokens_per_minute)
                return StructuredResponse(parsed=None, usage=None, oversized=True)
            retry_delay = _parse_retry_after(e)
            logging.warning("LLM rate limited, retry after %.0fs: %s", retry_delay, e)
            return StructuredResponse(parsed=None, usage=None, retry_after=retry_delay)
        except APITimeoutError as e:
            # At ~35 output tokens/s the 300s client timeout ends long answers
            # before max_tokens does (a dense 20k-char list of ~130 papers):
            # the same "too much output" failure as finish_reason "length".
            logging.warning("LLM call timed out (output too long for the timeout?): %s", e)
            return StructuredResponse(parsed=None, usage=None, truncated=True, timed_out=True)
        except OpenAIError as e:
            if getattr(e, "status_code", None) in _ACCOUNT_ERROR_STATUS_CODES:
                logging.error(
                    "LLM account error (HTTP %s), pausing provider for %.0fs: %s",
                    e.status_code, ACCOUNT_ERROR_RETRY_SECONDS, e,
                )
                return StructuredResponse(
                    parsed=None, usage=None, retry_after=ACCOUNT_ERROR_RETRY_SECONDS,
                )
            logging.error("LLM API call failed: %s: %s", type(e).__name__, e)
            status = getattr(e, "status_code", None)
            provider_error = isinstance(e, APIConnectionError) or (
                isinstance(status, int) and status >= 500)
            return StructuredResponse(parsed=None, usage=None, provider_error=provider_error)

        last_usage = completion.usage
        choice = completion.choices[0]
        content = choice.message.content or ""

        try:
            parsed = _validate_content(model_class, content)
            return StructuredResponse(parsed=parsed, usage=last_usage)
        except (ValidationError, json.JSONDecodeError) as e:
            if getattr(choice, "finish_reason", None) == "length":
                logging.warning("LLM output cut off at max_tokens=%d; not retrying the same prompt",
                                max_tokens)
                return StructuredResponse(parsed=None, usage=last_usage, truncated=True)
            logging.warning(
                "LLM JSON validation failed (attempt %d/%d): %s",
                attempt + 1, attempts, e,
            )

    return StructuredResponse(parsed=None, usage=last_usage)


def _validate_content(model_class: type[T], content: str) -> T:
    """Validate LLM output, salvaging JSON wrapped in code fences or prose.

    Guided decoding normally yields bare JSON, but providers occasionally
    leak markdown fences or surrounding text (observed with Gemma on
    2026-06-10: valid JSON followed by a trailing ``` fence). Strict parse
    first; on failure, extract the first JSON object from the text and
    validate that. Schema violations still raise so the caller's retry/
    failure path is unchanged.
    """
    try:
        return model_class.model_validate_json(content)
    except (ValidationError, json.JSONDecodeError) as strict_err:
        # Gemma can prefix its answer with a <thought>…</thought> block
        # (issue #258); braces inside it must not be mistaken for the answer.
        content = _THOUGHT_BLOCK_RE.sub(" ", content)
        start = content.find("{")
        if start == -1:
            raise strict_err
        try:
            obj, _ = json.JSONDecoder().raw_decode(content, start)
        except ValueError:
            raise strict_err
        return model_class.model_validate(obj)
