"""The LLM layer: reading JSON answers, running an agent through the real ADK, and its pitfalls.

Regression: every agent called ``await runner.run_async(prompt)`` and read ``.final_response``. In
ADK, ``run_async`` is a keyword-only async generator needing a session and a ``Content`` message, so
every call raised a TypeError. The earlier tests replaced the runner with a fake that shared the same
wrong assumption, which is why they passed. The ``real ADK`` tests below use the actual library and
only fake the *model*; they skip where google-adk is not installed.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

import pytest

import gws_ssm
from gws_ssm.llm import LlmOutputError, configure_vertex_env, parse_json_object

SRC = Path(gws_ssm.__file__).parent


# ── parse_json_object ────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "text, expected",
    [
        ('{"a": 1}', {"a": 1}),
        ('  {"a": 1}\n', {"a": 1}),
        ('```json\n{"a": 1}\n```', {"a": 1}),
        ('```JSON\n{"a": 1}\n```', {"a": 1}),
        ('```\n{"a": 1}\n```', {"a": 1}),
        ('Here is the result:\n{"a": {"b": [1, 2]}}\nHope that helps!', {"a": {"b": [1, 2]}}),
        ('{"text": "braces } inside { strings"}', {"text": "braces } inside { strings"}),
        ("{}", {}),
    ],
)
def test_json_objects_are_read_however_the_model_wraps_them(text, expected):
    assert parse_json_object(text) == expected


@pytest.mark.parametrize(
    "text, message",
    [
        ("", "empty answer"),
        ("   \n", "empty answer"),
        (None, "empty answer"),
        ("Sorry, I can't do that.", "did not return valid JSON"),
        ('{"a": 1', "did not return valid JSON"),
        ("{not json}", "did not return valid JSON"),
        ("[1, 2, 3]", "JSON, but not an object"),
        ('"a string"', "JSON, but not an object"),
        ("42", "JSON, but not an object"),
    ],
)
def test_unusable_answers_raise(text, message):
    with pytest.raises(LlmOutputError, match=message):
        parse_json_object(text)


def test_the_error_names_who_failed_but_never_echoes_the_answer():
    secret = "ACME CONFIDENTIAL PRICING 14.40"
    with pytest.raises(LlmOutputError) as exc:
        parse_json_object(f"I refuse. {secret}", "The reconciliation agent")
    assert "The reconciliation agent" in str(exc.value)
    assert secret not in str(exc.value)    # the text may hold customer data and ends up in logs


def test_nested_json_inside_prose_prefers_the_outermost_object():
    assert parse_json_object('x {"a": {"b": 1}} y') == {"a": {"b": 1}}


# ── Vertex AI environment ────────────────────────────────────────────────────

def test_vertex_env_is_set_from_settings_but_never_overrides_the_deployment(monkeypatch):
    for k in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"):
        monkeypatch.delenv(k, raising=False)
    configure_vertex_env()
    assert os.environ["GOOGLE_GENAI_USE_VERTEXAI"] == "TRUE"
    assert os.environ["GOOGLE_CLOUD_PROJECT"]                      # from GCP_PROJECT_ID
    assert os.environ["GOOGLE_CLOUD_LOCATION"] == "us-central1"    # from VERTEX_AI_LOCATION

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "set-by-the-deployment")
    configure_vertex_env()
    assert os.environ["GOOGLE_CLOUD_PROJECT"] == "set-by-the-deployment"


# ── every agent instruction is safe to hand to ADK ───────────────────────────

def _instructions() -> dict[str, str]:
    """Each module-level ``*_INSTRUCTION`` string, read from source (no imports needed)."""
    found: dict[str, str] = {}
    for path in sorted((SRC / "agents").glob("*.py")) + sorted((SRC / "services").glob("*.py")):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if not (isinstance(node, ast.Assign) and node.targets[0].__class__ is ast.Name):
                continue
            name = node.targets[0].id
            if not name.endswith("INSTRUCTION"):
                continue
            value = node.value
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "format":
                # e.g. """...{threshold}...""".format(threshold=...): ADK sees the *formatted* text.
                value = value.func.value
                text = ast.literal_eval(value).format(threshold=0.85)
            else:
                text = ast.literal_eval(value)
            found[f"{path.stem}.{name}"] = text
    return found


INSTRUCTIONS = _instructions()
# ADK replaces {name} (also {prefix:name}, {name?}) with a session value and raises KeyError if missing.
_ADK_PLACEHOLDER = re.compile(r"\{\s*(?:[A-Za-z_]\w*:)?[A-Za-z_]\w*\??\s*\}")


def test_every_agent_instruction_was_found():
    assert len(INSTRUCTIONS) >= 7, sorted(INSTRUCTIONS)


@pytest.mark.parametrize("name", sorted(INSTRUCTIONS))
def test_instructions_contain_no_adk_placeholders(name):
    leftovers = _ADK_PLACEHOLDER.findall(INSTRUCTIONS[name])
    assert not leftovers, f"{name}: ADK would try to fill {leftovers} from the session and raise KeyError"


# ── the real ADK, with a fake model ──────────────────────────────────────────

class _Fake:
    """Built lazily so this module imports where ADK is missing."""

    seen: list = []

    @classmethod
    def agent(cls, *replies: str | None, instruction: str = "Be brief.", name: str = "probe"):
        from google.adk.agents import LlmAgent
        from google.adk.models import BaseLlm, LlmResponse
        from google.genai import types

        queue = list(replies)

        class FakeLlm(BaseLlm):
            model: str = "fake"

            async def generate_content_async(self, llm_request, stream=False):
                cls.seen.append(llm_request)
                text = queue.pop(0) if queue else ""
                parts = [types.Part(text=text)] if text is not None else []
                yield LlmResponse(content=types.Content(role="model", parts=parts))

        return LlmAgent(name=name, model=FakeLlm(), instruction=instruction)


@pytest.fixture
def adk():
    pytest.importorskip("google.adk")
    pytest.importorskip("google.genai")
    _Fake.seen = []
    return _Fake


async def test_run_agent_returns_the_final_answer_through_the_real_adk(adk):
    from gws_ssm.llm import run_agent

    text = await run_agent(adk.agent('{"ok": true}'), "Domain: acme.com")

    assert text == '{"ok": true}'
    (request,) = adk.seen
    user_text = [p.text for c in request.contents for p in (c.parts or []) if p.text]
    assert user_text == ["Domain: acme.com"]                      # the prompt reached the model
    assert "Be brief." in str(request.config.system_instruction)  # and so did the instruction


async def test_run_agent_output_feeds_parse_json_object(adk):
    from gws_ssm.llm import run_agent

    text = await run_agent(adk.agent('```json\n{"auto_resolved": false}\n```'), "x")
    assert parse_json_object(text) == {"auto_resolved": False}


@pytest.mark.parametrize("reply", ["", None])
async def test_a_model_that_says_nothing_gives_an_empty_string_not_an_error(adk, reply):
    from gws_ssm.llm import run_agent

    assert await run_agent(adk.agent(reply), "x") == ""


async def test_each_call_gets_its_own_session(adk):
    from gws_ssm.llm import run_agent

    agent = adk.agent("first", "second")
    assert await run_agent(agent, "one") == "first"
    assert await run_agent(agent, "two") == "second"
    second_request = adk.seen[1]
    history = [p.text for c in second_request.contents for p in (c.parts or []) if p.text]
    assert history == ["two"]       # nothing from the earlier call leaked into this one (it may be another case)


@pytest.mark.parametrize("name", sorted(INSTRUCTIONS))
async def test_real_adk_accepts_every_instruction_we_ship(adk, name):
    from gws_ssm.llm import run_agent

    assert await run_agent(adk.agent("fine", instruction=INSTRUCTIONS[name]), "x") == "fine"


async def test_an_identifier_style_placeholder_really_is_a_trap(adk):
    # Documents why the guard above exists: ADK raises rather than leaving "{threshold}" alone.
    from gws_ssm.llm import run_agent

    with pytest.raises(KeyError, match="threshold"):
        await run_agent(adk.agent("x", instruction="The threshold is {threshold}."), "x")
