"""
base.py

--- CONCEPT: Shared agent infrastructure ---
Every sub-agent (flights, hotels, itinerary, budget, culture) was doing the
exact same three things:
  1. Create a Groq client
  2. Call chat.completions.create() with its own system prompt
  3. Parse the JSON response, with a fallback if parsing fails

That's duplicated across 5 files. This module centralizes it so:
  - There's ONE Groq client (created once, reused by all agents)
  - There's ONE place that handles API failures (network errors, rate
    limits, timeouts) — previously these were NOT caught anywhere, so a
    Groq hiccup would crash the whole SSE stream mid-request.
  - There's ONE place that handles malformed JSON from the model
"""

from groq import Groq
import json
import re
import logging
from pydantic import ValidationError
from config import GROQ_API_KEY, MODEL, TEMPERATURE, MAX_TOKENS
from agents.schemas import validate_agent_response


client = Groq(api_key=GROQ_API_KEY)
logger = logging.getLogger(__name__)

JSON_OUTPUT_INSTRUCTION = (
    "Return a single valid JSON object only. Do not include Markdown fences, "
    "explanations, or any text outside the JSON object."
)
MAX_RETRY_TOKENS = 2048
MAX_ATTEMPTS = 2
REQUEST_TIMEOUT_SECONDS = 30


class _ResponseParsingError(ValueError):
    def __init__(self, message: str, details: str):
        super().__init__(message)
        self.details = details


def _extract_json_object(raw: str):
    """Extract one complete object from a response that has surrounding prose."""
    candidate = raw.lstrip()
    if candidate.startswith("{"):
        start = len(raw) - len(candidate)
    elif candidate.startswith(("[", '"')):
        return None
    else:
        start = raw.find("{")
        if start == -1:
            return None

    try:
        parsed, _ = json.JSONDecoder().raw_decode(raw, start)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_json_object(raw: str) -> dict:
    if not isinstance(raw, str) or not raw.strip():
        raise _ResponseParsingError(
            "returned an empty response",
            "The model returned no response content.",
        )

    candidate = raw.strip()
    fenced = re.fullmatch(
        r"```(?:json)?\s*(.*?)\s*```",
        candidate,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if fenced:
        candidate = fenced.group(1).strip()

    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        parsed = _extract_json_object(candidate)
        if parsed is None:
            raise _ResponseParsingError(
                "returned malformed or truncated JSON",
                f"{exc.msg} at character {exc.pos}.",
            ) from exc

    if not isinstance(parsed, dict):
        raise _ResponseParsingError(
            "returned JSON that is not an object",
            f"Expected a JSON object, received {type(parsed).__name__}.",
        )
    return parsed


def call_agent(system_prompt: str, user_message: str, label: str, max_tokens: int = None) -> dict:
    """
    Calls the Groq API with a given system prompt + user message,
    and returns a parsed dict.

    label: human-readable agent name, used only in error messages.
    max_tokens: optional override of the default MAX_TOKENS from config.
                Useful for agents (like itinerary generation/refinement)
                that produce larger structured output than the rest.

    Returns either the parsed JSON dict, or {"error": ...} if the call
    failed or the model didn't return valid JSON.
    """
    token_limit = max_tokens if max_tokens is not None else MAX_TOKENS
    messages = [
        {
            "role": "system",
            "content": f"{system_prompt.strip()}\n\n{JSON_OUTPUT_INSTRUCTION}",
        },
        {"role": "user", "content": user_message},
    ]

    for attempt in range(MAX_ATTEMPTS):
        if attempt:
            token_limit = max(token_limit, min(token_limit * 2, MAX_RETRY_TOKENS))
            retry_message = (
                "Your previous response was empty or was not a complete valid JSON object. "
                "Return the complete result as one JSON object, following the required schema."
            )
            messages.append({"role": "user", "content": retry_message})

        try:
            response = client.chat.completions.create(
                model=MODEL,
                temperature=TEMPERATURE,
                max_tokens=token_limit,
                response_format={"type": "json_object"},
                messages=messages,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except Exception as e:
            # Do not retry ambiguous provider failures: the request may have
            # reached the provider and retrying can duplicate billed work.
            logger.warning("LLM request failed for agent=%s error_type=%s", label, type(e).__name__)
            return {
                "error": f"{label} agent could not reach the AI service",
                "code": "provider_unavailable",
            }

        try:
            raw = response.choices[0].message.content
        except (AttributeError, IndexError, TypeError) as e:
            parse_error = _ResponseParsingError(
                "returned an empty response",
                f"The model response did not contain message content: {e}.",
            )
        else:
            try:
                parsed = _parse_json_object(raw)
                try:
                    return validate_agent_response(label, parsed)
                except ValidationError as exc:
                    parse_error = _ResponseParsingError(
                        "returned data that did not match its response schema",
                        "; ".join(
                            f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}"
                            for issue in exc.errors()[:8]
                        ),
                    )
            except _ResponseParsingError as e:
                parse_error = e

    return {
        "error": f"{label} agent {parse_error}",
        "code": "invalid_model_response",
        "details": parse_error.details,
    }
