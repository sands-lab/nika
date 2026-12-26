"""Provider usage records share one accounting contract on both sides of the sandbox."""

from types import SimpleNamespace

import pytest

from agent.runtime.contract import normalize_usage

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "usage,expected",
    [
        pytest.param(
            {
                "input_tokens": 100,
                "cache_creation_input_tokens": 30,
                "cache_read_input_tokens": 5,
                "output_tokens": 500,
                "output_tokens_details": {"thinking_tokens": 400},
            },
            (135, 500, 400),
            id="anthropic",
        ),
        pytest.param(
            {
                "prompt_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 80},
                "completion_tokens": 200,
                "completion_tokens_details": {"reasoning_tokens": 150},
            },
            (100, 200, 150),
            id="openai-chat",
        ),
        pytest.param(
            SimpleNamespace(
                input_tokens=10,
                output_tokens=4,
                output_tokens_details=SimpleNamespace(reasoning_tokens=3),
            ),
            (10, 4, 3),
            id="openai-responses",
        ),
        pytest.param(
            {
                "input_tokens": 100,
                "input_token_details": {"cache_read": 80, "cache_creation": 10},
                "output_tokens": 20,
                "output_token_details": {"reasoning": 7},
            },
            (100, 20, 7),
            id="langchain",
        ),
        pytest.param(
            SimpleNamespace(
                input_tokens=1000,
                output_tokens=50,
                reasoning_output_tokens=10,
                cached_input_tokens=100,
                total_tokens=1050,
            ),
            (1000, 50, 10),
            id="codex-response",
        ),
        pytest.param(
            {
                "last": {"input_tokens": 100, "output_tokens": 20},
                "total": {
                    "input_tokens": 999,
                    "output_tokens": 99,
                    "reasoning_output_tokens": 9,
                },
            },
            (999, 99, 9),
            id="codex-thread",
        ),
        ({"total": {"input_tokens": 40, "output_tokens": 8}}, (40, 8, 0)),
        (
            {
                "input_tokens": 1,
                "output_tokens": 2,
                "reasoning_content": "a" * 1000,
                "thinking": "b" * 1000,
            },
            (1, 2, 0),
        ),
        (
            {
                "input_tokens": "?",
                "prompt_tokens": "2",
                "output_tokens": [],
                "reasoning_tokens": 1,
            },
            (2, 0, 1),
        ),
        (None, (0, 0, 0)),
        ({}, (0, 0, 0)),
    ],
)
def test_provider_token_counts(usage, expected):
    inputs, outputs, reasoning = expected
    assert normalize_usage(usage) == {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "reasoning_tokens": reasoning,
    }
