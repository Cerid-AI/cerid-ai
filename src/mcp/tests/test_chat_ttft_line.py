# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""The TTFT clock starts at generated text, not the routing frame.

``tests/test_latency_slo.py`` carries ``benchmark_slo`` and is excluded
from the default run, so this contract lives here. An error frame fails
at once and names the error; a stream with no model text says so.
"""

import pytest

from tests.helpers.chat_ttft import (
    first_generated_token_line,
    served_local_chat_model,
    sse_data_is_generated_token,
)


class _RecordingLines:
    """Pulls lines one at a time and remembers how far the caller got."""

    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self.pulled: list[str] = []

    def __iter__(self) -> "_RecordingLines":
        return self

    def __next__(self) -> str:
        if len(self.pulled) >= len(self._lines):
            raise StopIteration
        line = self._lines[len(self.pulled)]
        self.pulled.append(line)
        return line


def test_a_routing_frame_is_not_a_token():
    meta = 'data: {"cerid_meta": {"requested_model": "a", "resolved_model": "b"}}'
    update = 'data: {"cerid_meta_update": {"actual_model": "b"}}'
    assert sse_data_is_generated_token(meta) is False
    assert sse_data_is_generated_token(update) is False


def test_a_role_only_delta_is_not_a_token():
    line = 'data: {"choices": [{"delta": {"role": "assistant"}}]}'
    assert sse_data_is_generated_token(line) is False


def test_an_error_frame_is_not_a_token():
    line = 'data: {"error": {"message": "upstream"}}'
    assert sse_data_is_generated_token(line) is False


def test_done_and_non_data_lines_are_not_tokens():
    assert sse_data_is_generated_token("data: [DONE]") is False
    assert sse_data_is_generated_token(": keep-alive") is False
    assert sse_data_is_generated_token("") is False


def test_delta_content_is_a_token():
    line = 'data: {"choices": [{"delta": {"content": "hi"}}]}'
    assert sse_data_is_generated_token(line) is True


def test_message_content_is_a_token():
    line = 'data: {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}'
    assert sse_data_is_generated_token(line) is True


def test_meta_then_error_fails_at_once_and_names_the_error():
    meta = 'data: {"cerid_meta": {"requested_model": "a", "resolved_model": "b"}}'
    error = 'data: {"error": {"code": 401, "message": "invalid cloud key", "type": "upstream_error"}}'
    done = "data: [DONE]"
    stream = _RecordingLines([meta, error, done])

    with pytest.raises(AssertionError) as caught:
        first_generated_token_line(stream)

    assert str(caught.value) == "stream error frame: message='invalid cloud key' type='upstream_error' code=401"
    # The error frame fails the read; [DONE] after it is never pulled.
    assert stream.pulled == [meta, error]


def test_meta_then_done_says_no_model_content():
    meta = 'data: {"cerid_meta": {"requested_model": "a", "resolved_model": "b"}}'
    done = "data: [DONE]"

    with pytest.raises(AssertionError) as caught:
        first_generated_token_line([meta, done])

    assert str(caught.value) == "stream ended with no model content (frames seen: cerid_meta, done)"


def test_content_delta_is_returned_after_metadata_not_at_meta():
    meta = 'data: {"cerid_meta": {"requested_model": "a", "resolved_model": "b"}}'
    update = 'data: {"cerid_meta_update": {"actual_model": "b"}}'
    role = 'data: {"choices": [{"delta": {"role": "assistant"}}]}'
    content = 'data: {"choices": [{"delta": {"content": "hi"}}]}'
    done = "data: [DONE]"
    # Blank lines and keep-alives sit between the frames, as on the wire.
    lines = [meta, "", update, ": keep-alive", role, content, done]
    stream = _RecordingLines(lines)

    assert first_generated_token_line(stream) == content
    # Pulled through the content line, so the clock did not stop on cerid_meta,
    # and not the trailing [DONE].
    assert stream.pulled == [meta, "", update, ": keep-alive", role, content]


# The local TTFT case takes its model from GET /providers/routing, the snapshot
# that lists what the local server actually serves, and skips when it serves
# nothing — a name guessed from config would measure a 404 or a cloud fallback.


def test_the_first_served_local_chat_model_is_the_benchmark_model():
    routing = {"ollama_available": True, "ollama_models": ["gemma-4-26b-a4b", "qwen3.5-4b-instruct"]}
    assert served_local_chat_model(routing) == "gemma-4-26b-a4b"


def test_an_unavailable_local_server_serves_no_model():
    assert served_local_chat_model({"ollama_available": False, "ollama_models": ["gemma-4-26b-a4b"]}) is None


def test_an_empty_catalog_serves_no_model():
    assert served_local_chat_model({"ollama_available": True, "ollama_models": []}) is None
    assert served_local_chat_model({}) is None
