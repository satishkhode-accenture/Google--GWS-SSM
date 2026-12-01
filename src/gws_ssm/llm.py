"""Running ADK agents and reading what they say.

Every agent and service that talks to Gemini goes through :func:`run_agent`, so the details of
ADK's API live in one place. ADK's ``Runner.run_async`` is a keyword-only *async generator* that needs
a session and a ``Content`` message and yields events; the final model answer is the text of the
event for which ``is_final_response()`` is true.

ADK is imported inside the functions so this module (and ``parse_json_object``) loads, and can be
tested, where ADK is not installed.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from gws_ssm.config import get_settings

logger = logging.getLogger(__name__)

APP_NAME = "gws_ssm"
USER_ID = "gws-ssm-service"


class LlmOutputError(ValueError):
    """The model's answer could not be used (e.g. it was not the JSON object we asked for)."""


def configure_vertex_env() -> None:
    """Point the Gemini client at Vertex AI using the service's own settings.

    Without these the client falls back to the public Gemini API and wants an API key, which a Cloud
    Run service account does not have. ``setdefault`` means a deployment can still override them.
    """
    s = get_settings()
    os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")
    os.environ.setdefault("GOOGLE_CLOUD_PROJECT", s.gcp_project_id)
    os.environ.setdefault("GOOGLE_CLOUD_LOCATION", s.vertex_ai_location)


async def run_agent(agent: Any, prompt: str) -> str:
    """Send ``prompt`` to ``agent`` in a fresh session and return the final answer text ("" if none)."""
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    configure_vertex_env()
    runner = InMemoryRunner(agent=agent, app_name=APP_NAME)
    try:
        session = await runner.session_service.create_session(app_name=APP_NAME, user_id=USER_ID)
        message = types.Content(role="user", parts=[types.Part(text=prompt)])
        answer = ""
        async for event in runner.run_async(user_id=USER_ID, session_id=session.id, new_message=message):
            if event.is_final_response() and event.content and event.content.parts:
                text = "".join(p.text for p in event.content.parts if getattr(p, "text", None))
                if text:
                    answer = text
        return answer.strip()
    finally:
        await runner.close()


_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)


def parse_json_object(text: str, what: str = "the model") -> dict[str, Any]:
    """Read the JSON object a model was asked to return.

    Models often wrap JSON in a ```json fence or add a sentence around it; both are tolerated.
    Anything else raises :class:`LlmOutputError` (with only a short, non-sensitive description, since
    the text may hold customer data).
    """
    candidate = (text or "").strip()
    if not candidate:
        raise LlmOutputError(f"{what} returned an empty answer")
    fenced = _FENCE_RE.match(candidate)
    if fenced:
        candidate = fenced.group(1)

    for attempt in (candidate, candidate[candidate.find("{"): candidate.rfind("}") + 1]):
        try:
            value = json.loads(attempt)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(value, dict):
            return value
        raise LlmOutputError(f"{what} returned JSON, but not an object")
    raise LlmOutputError(f"{what} did not return valid JSON")
