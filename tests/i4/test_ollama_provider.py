from __future__ import annotations

import json
import logging
import time
import asyncio

import httpx
import pytest

from datalens.infrastructure.ollama import OllamaProvider, ThoughtStreamSanitizer, strip_thought_blocks
from datalens.ports.llm import (
    LLMEmptyResponse,
    LLMInvalidResponse,
    LLMTimeout,
    OutputPolicy,
    ProviderMessage,
    TokenUsage,
    ToolCall,
)
from datalens.ports.queryforge import QueryForgeToolDefinition


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


TOOL = QueryForgeToolDefinition(
    "schema",
    "List catalog tables",
    {"type": "object", "required": ["action"], "properties": {"action": {"enum": ["list_tables"]}}},
)


def provider(response: dict, captured: list[dict] | None = None) -> tuple[OllamaProvider, httpx.AsyncClient]:
    async def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(json.loads(request.content))
        return httpx.Response(200, json=response)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OllamaProvider("http://ollama.test", "fixture-model", request_timeout_seconds=5, client=client), client


@pytest.mark.anyio
async def test_normal_answer_and_tool_schema_conversion() -> None:
    captured: list[dict] = []
    adapter, client = provider(
        {"message": {"role": "assistant", "content": "완료"}, "done_reason": "stop", "eval_count": 3},
        captured,
    )
    try:
        turn = await adapter.complete(
            [ProviderMessage("user", "테이블을 알려줘")], (TOOL,), time.monotonic() + 1, OutputPolicy(64)
        )
    finally:
        await client.aclose()
    assert turn.content == "완료"
    assert turn.tool_calls == ()
    assert turn.usage.completion_tokens == 3
    function = captured[0]["tools"][0]["function"]
    assert function == {"name": "schema", "description": "List catalog tables", "parameters": TOOL.input_schema}
    assert captured[0]["options"] == {
        "num_ctx": 8192,
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 64,
        "repeat_penalty": 1.0,        # 기본 1.0 = 끔(2026-11-07) — 항상 실리되 동작은 같다
        "num_predict": 64,
    }


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("<|channel>thought\n비공개 추론\n<channel|>최종 답변", "최종 답변"),
        ("<|channel>thought<channel|>최종 답변", "최종 답변"),
        ("태그 없는 원문", "태그 없는 원문"),
    ],
    ids=["thk-ac-1", "thk-ac-2", "thk-ac-3"],
)
def test_thk_ac1_ac2_ac3_thought_block_sanitization(content: str, expected: str) -> None:
    assert strip_thought_blocks(content) == expected


# ADR-040 — 여는 표지가 떨어진 생각 블록(trace 106·225: 최종 답이 `thought\n<channel|>` 18자)
LOST_OPEN_CASES = [
    ("thought\n<channel|>최종 답", "최종 답"),
    ("  thought\n비공개 추론\n<channel|>\n최종 답", "최종 답"),
    ("thought<channel|>최종 답", "최종 답"),
    ("thought\n<channel|>", ""),
    ("thoughtful 한 답입니다.", "thoughtful 한 답입니다."),
    ("답 중간의 thought\n<channel|> 는 그대로", "답 중간의 thought\n<channel|> 는 그대로"),
    ("thought\n닫는 표지 없는 답", "thought\n닫는 표지 없는 답"),
    ("<|channel>thought\n추론<channel|>최종 답", "최종 답"),
]


@pytest.mark.parametrize(("content", "expected"), LOST_OPEN_CASES)
def test_thk_ac4_ac7_lost_open_marker_strip(content: str, expected: str) -> None:
    assert strip_thought_blocks(content) == expected


def _stream(chunks: list[str]) -> str:
    sanitizer = ThoughtStreamSanitizer()
    return "".join(sanitizer.feed(chunk) for chunk in chunks) + sanitizer.finish()


@pytest.mark.parametrize(("content", "expected"), LOST_OPEN_CASES)
@pytest.mark.parametrize("size", [1, 2, 3, 5, 100])
def test_thk_ac4_ac5_ac7_lost_open_marker_stream(content: str, expected: str, size: int) -> None:
    chunks = [content[i:i + size] for i in range(0, len(content), size)]
    assert _stream(chunks).strip() == expected


def test_thk_ac5_split_markers_stream() -> None:
    assert _stream(["tho", "ught\n", "<chan", "nel|>답"]) == "답"


@pytest.mark.anyio
async def test_thk_ac6_lost_open_marker_only_is_an_empty_response() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        lines = [
            {"message": {"role": "assistant", "content": "thought\n"}, "done": False},
            {"message": {"role": "assistant", "content": "<channel|>"}, "done": False},
            {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop", "eval_count": 137},
        ]
        return httpx.Response(200, text="\n".join(json.dumps(line) for line in lines))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OllamaProvider("http://ollama.test", "m", request_timeout_seconds=5, client=client)
    try:
        with pytest.raises(LLMEmptyResponse):
            await provider.complete([ProviderMessage("user", "q")], (), time.monotonic() + 5, OutputPolicy())
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_opt_ac1_sampling_options_and_thinking_control_are_sent() -> None:
    captured: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "ok"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = OllamaProvider(
        "http://ollama.test",
        "model",
        request_timeout_seconds=1,
        num_ctx=16384,
        temperature=0.8,
        top_p=0.9,
        top_k=32,
        enable_thinking=True,
        client=client,
    )
    try:
        await adapter.complete(
            [ProviderMessage("system", "지침")], (), time.monotonic() + 1, OutputPolicy()
        )
    finally:
        await client.aclose()
    assert captured[0]["options"] == {
        "num_ctx": 16384,
        "temperature": 0.8,
        "top_p": 0.9,
        "top_k": 32,
        "repeat_penalty": 1.0,
        # OutputPolicy가 비어 있으면 생성 상한 기본값이 항상 실린다(ADR-033 WDG-AC-3).
        "num_predict": 2048,
    }
    assert captured[0]["messages"][0]["content"] == "<|think|>지침"


@pytest.mark.anyio
async def test_tool_call_is_normalized() -> None:
    adapter, client = provider(
        {"message": {"role": "assistant", "content": "", "tool_calls": [{"id": "one", "function": {"name": "schema", "arguments": {"action": "list_tables"}}}]}}
    )
    try:
        turn = await adapter.complete([], (TOOL,), time.monotonic() + 1, OutputPolicy())
    finally:
        await client.aclose()
    assert turn.tool_calls[0].call_id == "one"
    assert turn.tool_calls[0].name == "schema"
    assert turn.tool_calls[0].arguments == {"action": "list_tables"}


@pytest.mark.anyio
async def test_strm_ac3_ac4_stream_forwards_early_tokens_and_hides_split_thought_blocks() -> None:
    chunks = [
        b'{"message":{"content":"<|channel>tho"},"done":false}\n',
        '{"message":{"content":"ught hidden<channel|>안녕"},"done":false}\n'.encode(),
        '{"message":{"content":"하세요"},"done":true,"done_reason":"stop"}\n'.encode(),
    ]
    release_final = asyncio.Event()

    class DelayedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield chunks[0]
            yield chunks[1]
            await release_final.wait()
            yield chunks[2]

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=DelayedStream())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = OllamaProvider(
        "http://ollama.test", "fixture-model", request_timeout_seconds=5, client=client
    )
    tokens = []
    first_token = asyncio.Event()

    async def capture(token: str) -> None:
        tokens.append(token)
        first_token.set()

    pending = asyncio.create_task(
        adapter.complete_stream(
            [ProviderMessage("system", "system"), ProviderMessage("user", "hello")],
            (),
            time.monotonic() + 2,
            OutputPolicy(),
            capture,
        )
    )
    await asyncio.wait_for(first_token.wait(), 1)
    assert not pending.done()
    release_final.set()
    turn = await pending
    await client.aclose()
    assert "".join(tokens) == "안녕하세요"
    assert turn.content == "안녕하세요"
    assert "thought" not in "".join(tokens)


@pytest.mark.anyio
async def test_malformed_argument_string_is_preserved_for_agent_validation() -> None:
    adapter, client = provider(
        {"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "schema", "arguments": "{"}}]}}
    )
    try:
        turn = await adapter.complete([], (TOOL,), time.monotonic() + 1, OutputPolicy())
    finally:
        await client.aclose()
    assert turn.tool_calls[0].arguments == "{"


@pytest.mark.anyio
async def test_invalid_response_is_normalized() -> None:
    adapter, client = provider({"unexpected": True})
    try:
        with pytest.raises(LLMInvalidResponse):
            await adapter.complete([], (), time.monotonic() + 1, OutputPolicy())
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_expired_deadline_does_not_send_request() -> None:
    calls: list[dict] = []
    adapter, client = provider({"message": {"content": "never"}}, calls)
    try:
        with pytest.raises(LLMTimeout, match="before request"):
            await adapter.complete([], (), time.monotonic() - 1, OutputPolicy())
    finally:
        await client.aclose()
    assert calls == []


@pytest.mark.anyio
async def test_http_timeout_is_normalized() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("late", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = OllamaProvider("http://ollama.test", "model", request_timeout_seconds=1, client=client)
    try:
        with pytest.raises(LLMTimeout):
            await adapter.complete([], (), time.monotonic() + 1, OutputPolicy())
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_owned_client_is_closed() -> None:
    adapter = OllamaProvider("http://ollama.test", "model", request_timeout_seconds=1)
    assert not adapter._client.is_closed
    await adapter.close()
    await adapter.close()
    assert adapter._client.is_closed


@pytest.mark.anyio
async def test_tool_identity_is_preserved_in_followup_payload() -> None:
    captured: list[dict] = []
    adapter, client = provider({"message": {"content": "완료"}}, captured)
    messages = [
        ProviderMessage("assistant", "", (ToolCall("one", "schema", {"action": "list_tables"}),)),
        ProviderMessage("tool", '{"ok":true}', tool_name="schema"),
    ]
    try:
        await adapter.complete(messages, (TOOL,), time.monotonic() + 1, OutputPolicy())
    finally:
        await client.aclose()
    assert captured[0]["messages"][0]["tool_calls"][0]["function"]["name"] == "schema"
    assert captured[0]["messages"][1] == {"role": "tool", "content": '{"ok":true}', "tool_name": "schema"}


@pytest.mark.anyio
async def test_obs_ac1_completion_logs_token_usage(caplog: pytest.LogCaptureFixture) -> None:
    # complete()도 내부적으로 스트리밍 경로를 타므로 같은 llm_stream 로그로 남는다(ADR-033).
    adapter, client = provider(
        {"message": {"content": "완료"}, "done_reason": "stop", "prompt_eval_count": 7168, "eval_count": 42}
    )
    with caplog.at_level(logging.INFO, logger="datalens.llm"):
        try:
            await adapter.complete([], (), time.monotonic() + 1, OutputPolicy())
        finally:
            await client.aclose()
    records = [item for item in caplog.records if item.getMessage() == "llm_stream"]
    assert records, "LLM 완료 응답은 반드시 로깅되어야 한다"
    record = records[0]
    assert record.prompt_eval_count == 7168
    assert record.eval_count == 42
    assert record.done_reason == "stop"
    assert record.tool_call_count == 0
    assert record.elapsed_ms >= 0


def _stream_provider(stream: httpx.AsyncByteStream) -> tuple[OllamaProvider, httpx.AsyncClient]:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OllamaProvider("http://ollama.test", "fixture-model", request_timeout_seconds=5, client=client), client


async def _drop_token(token: str) -> None:
    pass


@pytest.mark.anyio
async def test_obs_ac2_stream_logs_liveness_stats_with_invisible_thinking(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # thinking 청크는 content가 비어 사용자에게 안 보인다. 계측이 이를 활동으로 계수해야
    # "ping만 보이는 턴"이 죽은 행이 아니라 생성 중이었음을 사후에 판별할 수 있다.
    class ThinkingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"message":{"thinking":"...","content":""},"done":false}\n'
            yield b'{"message":{"thinking":"...","content":""},"done":false}\n'
            yield '{"message":{"content":"답변"},"done":true,"done_reason":"stop","prompt_eval_count":7168,"eval_count":9}\n'.encode()

    adapter, client = _stream_provider(ThinkingStream())
    with caplog.at_level(logging.INFO, logger="datalens.llm"):
        try:
            turn = await adapter.complete_stream([], (), time.monotonic() + 2, OutputPolicy(), _drop_token)
        finally:
            await client.aclose()
    assert turn.content == "답변"
    record = next(item for item in caplog.records if item.getMessage() == "llm_stream")
    assert record.outcome == "completed"
    assert record.chunks == 3
    assert record.thinking_chunks == 2
    assert record.visible_chars == 2
    assert record.prompt_eval_count == 7168
    assert record.eval_count == 9
    assert record.done_reason == "stop"


@pytest.mark.anyio
async def test_wdg_ac2_stream_survives_deadline_while_chunks_flow() -> None:
    # 전역 deadline이 스트림 도중 지나가도, 청크가 흐르는 생성은 중단되지 않는다.
    # 요청 타임아웃은 deadline 잔여 시간이 아니라 유휴 기준으로 설정되어야 한다.
    captured_timeouts: list[dict] = []

    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"message":{"content":"\xeb\x8a\x90\xeb\xa6\xac"},"done":false}\n'
            await asyncio.sleep(0.15)
            yield '{"message":{"content":"지만 진행"},"done":true,"done_reason":"stop"}\n'.encode()

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_timeouts.append(dict(request.extensions.get("timeout") or {}))
        return httpx.Response(200, stream=SlowStream())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = OllamaProvider(
        "http://ollama.test", "m", request_timeout_seconds=5, idle_timeout_seconds=60, client=client
    )
    try:
        turn = await adapter.complete_stream([], (), time.monotonic() + 0.05, OutputPolicy(), _drop_token)
    finally:
        await client.aclose()
    assert turn.content == "느리지만 진행"
    assert captured_timeouts[0]["read"] == 60


@pytest.mark.anyio
async def test_wdg_ac3_length_stop_is_normal_completion() -> None:
    class LengthStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield '{"message":{"content":"부분 답변"},"done":true,"done_reason":"length"}\n'.encode()

    adapter, client = _stream_provider(LengthStream())
    try:
        turn = await adapter.complete_stream([], (), time.monotonic() + 2, OutputPolicy(), _drop_token)
    finally:
        await client.aclose()
    assert turn.content == "부분 답변"
    assert turn.stop_reason == "length"


@pytest.mark.anyio
async def test_wdg_ac5_progress_is_emitted_while_generating() -> None:
    class ThreeChunkStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"message":{"thinking":"...","content":""},"done":false}\n'
            yield b'{"message":{"thinking":"...","content":""},"done":false}\n'
            yield '{"message":{"content":"답"},"done":true,"done_reason":"stop"}\n'.encode()

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=ThreeChunkStream())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = OllamaProvider(
        "http://ollama.test", "m", request_timeout_seconds=5, progress_interval_seconds=0.0, client=client
    )
    progress: list[dict] = []

    async def capture_progress(data: dict) -> None:
        progress.append(data)

    try:
        await adapter.complete_stream([], (), time.monotonic() + 2, OutputPolicy(), _drop_token, capture_progress)
    finally:
        await client.aclose()
    assert progress, "생성 중 progress가 발행되어야 한다"
    assert progress[0]["stage"] == "llm"
    assert progress[0]["chunks"] >= 1
    assert progress[0]["thinking"] is True
    assert progress[0]["elapsed_ms"] >= 0


@pytest.mark.anyio
async def test_obs_ac3_stream_failure_still_logs_liveness_stats(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class DyingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"message":{"thinking":"...","content":""},"done":false}\n'
            raise httpx.ReadTimeout("idle stream")

    adapter, client = _stream_provider(DyingStream())
    with caplog.at_level(logging.INFO, logger="datalens.llm"):
        try:
            with pytest.raises(LLMTimeout):
                await adapter.complete_stream([], (), time.monotonic() + 2, OutputPolicy(), _drop_token)
        finally:
            await client.aclose()
    record = next(item for item in caplog.records if item.getMessage() == "llm_stream")
    assert record.outcome == "timeout"
    assert record.chunks == 1
    assert record.thinking_chunks == 1


@pytest.mark.anyio
async def test_readiness_uses_model_inventory_without_completion() -> None:
    paths = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"models": [{"name": "fixture-model"}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = OllamaProvider("http://ollama.test", "fixture-model", request_timeout_seconds=1, client=client)
    try:
        assert await adapter.ready(1) is True
    finally:
        await client.aclose()
    assert paths == ["/api/tags"]


@pytest.mark.parametrize(
    ("prompt_tokens", "num_ctx", "reserved", "expected"),
    [
        (3000, 8192, 2048, "ok"),
        (6144, 8192, 2048, "ok"),          # 정확히 들어맞는 경계는 ok
        (6145, 8192, 2048, "tight"),       # 생성 예약분이 한 토큰 모자란다
        (8191, 8192, 2048, "tight"),
        (8192, 8192, 2048, "truncated"),   # 창을 꽉 채웠다 = 앞이 잘려 들어갔다
        (None, 8192, 2048, "unknown"),     # 상류가 수치를 안 줬다
        (3000, None, 2048, "unknown"),
    ],
)
def test_context_status_is_derived_from_numbers_we_already_have(
    prompt_tokens, num_ctx, reserved, expected
) -> None:
    usage = TokenUsage(
        prompt_tokens=prompt_tokens, context_window=num_ctx, reserved_output_tokens=reserved
    )
    assert usage.context_status == expected


@pytest.mark.anyio
async def test_usage_carries_the_context_budget_without_asking_ollama() -> None:
    captured: list[dict] = []
    adapter, client = provider(
        {
            "message": {"role": "assistant", "content": "완료"},
            "done_reason": "stop",
            "prompt_eval_count": 1500,
            "eval_count": 3,
        },
        captured,
    )
    try:
        turn = await adapter.complete(
            [ProviderMessage("user", "가" * 2000)], (TOOL,), time.monotonic() + 1, OutputPolicy(64)
        )
    finally:
        await client.aclose()
    # 추가 호출은 없다 — 요청 1건으로 끝난다
    assert len(captured) == 1
    assert turn.usage.context_window == 8192
    assert turn.usage.reserved_output_tokens == 64
    assert turn.usage.prompt_chars > 2000          # 도구 정의까지 센다
    assert turn.usage.context_status == "ok"
    assert turn.usage.public() == {
        "status": "ok",
        "num_ctx": 8192,
        "prompt_tokens": 1500,
        "prompt_chars": turn.usage.prompt_chars,
        "reserved_output_tokens": 64,
        "headroom_tokens": 6692,
    }


@pytest.mark.anyio
async def test_silent_truncation_is_raised_to_a_warning_log(caplog) -> None:
    adapter, client = provider(
        {
            "message": {"role": "assistant", "content": "확인할 수 없습니다"},
            "done_reason": "stop",
            # ollama 는 창을 넘는 프롬프트를 말없이 자른다. 천장에 닿은 이 값이 유일한 흔적이다.
            "prompt_eval_count": 8192,
            "eval_count": 7,
        }
    )
    try:
        with caplog.at_level(logging.WARNING, logger="datalens.llm"):
            turn = await adapter.complete(
                [ProviderMessage("user", "증거" * 20000)], (TOOL,), time.monotonic() + 1, OutputPolicy()
            )
    finally:
        await client.aclose()
    assert turn.usage.context_status == "truncated"
    pressure = [record for record in caplog.records if record.message == "llm_context_pressure"]
    assert len(pressure) == 1
    assert pressure[0].levelno == logging.WARNING
    assert pressure[0].context_status == "truncated"
    assert pressure[0].num_ctx == 8192
    assert pressure[0].prompt_eval_count == 8192
    assert pressure[0].headroom_tokens == 0
    # 질문 본문은 로그에 실리지 않는다 — 글자 수만 남는다
    assert "증거증거" not in caplog.text
    assert pressure[0].prompt_chars > 40000


@pytest.mark.anyio
async def test_healthy_turn_logs_no_pressure_warning(caplog) -> None:
    adapter, client = provider(
        {
            "message": {"role": "assistant", "content": "완료"},
            "done_reason": "stop",
            "prompt_eval_count": 1000,
            "eval_count": 3,
        }
    )
    try:
        with caplog.at_level(logging.WARNING, logger="datalens.llm"):
            await adapter.complete(
                [ProviderMessage("user", "짧은 질문")], (TOOL,), time.monotonic() + 1, OutputPolicy()
            )
    finally:
        await client.aclose()
    assert [record for record in caplog.records if record.message == "llm_context_pressure"] == []


# ── repeat_penalty (2026-11-07 · L3 반복 억제 경로) — 기본은 끔, 켜는 길만 만든다 ───────────────

def _options(adapter_kwargs: dict, policy: OutputPolicy) -> dict:
    captured: list[dict] = []

    async def go() -> dict:
        async def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content))
            return httpx.Response(200, json={"message": {"role": "assistant", "content": "ok"}, "done_reason": "stop"})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        adapter = OllamaProvider("http://ollama.test", "m", request_timeout_seconds=5, client=client, **adapter_kwargs)
        try:
            await adapter.complete([ProviderMessage("system", "지침")], (), time.monotonic() + 1, policy)
        finally:
            await client.aclose()
        return captured[0]["options"]

    return asyncio.run(go())


def test_repeat_penalty_defaults_to_off_and_is_always_sent():
    assert _options({}, OutputPolicy())["repeat_penalty"] == 1.0


def test_repeat_penalty_from_the_startup_setting_is_sent():
    assert _options({"repeat_penalty": 1.1}, OutputPolicy())["repeat_penalty"] == 1.1


def test_a_runtime_override_beats_the_startup_setting():
    assert _options({"repeat_penalty": 1.0}, OutputPolicy(options={"repeat_penalty": 1.15}))["repeat_penalty"] == 1.15


def test_a_none_override_keeps_the_startup_setting_and_other_options_stay():
    got = _options({"repeat_penalty": 1.1, "top_k": 32}, OutputPolicy(options={"repeat_penalty": None, "temperature": 0.3}))
    assert got["repeat_penalty"] == 1.1 and got["top_k"] == 32 and got["temperature"] == 0.3
