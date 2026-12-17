from __future__ import annotations

import asyncio
import time
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from datalens.ports.queryforge import (
    QueryForgeFailure,
    QueryForgeHttpResult,
    QueryForgeResult,
    QueryForgeToolDefinition,
    QueryForgeUnavailable,
)


DEFAULT_ALLOWED_TOOLS = frozenset({"schema", "relationship", "query", "transform", "describe"})
SENSITIVE_ERROR_KEYS = frozenset(
    {
        "authorization", "connection", "connection_string", "data", "dsn", "password",
        "preview", "row_data", "rows", "secret", "sql", "token",
    }
)


def auth_headers(api_key: str) -> dict[str, str]:
    """QueryForge 로 보내는 인증 헤더. 키 없이 쓰는 QueryForge 에는 아무것도 보내지 않는다."""
    return {"x-api-key": api_key} if api_key else {}


class McpQueryForgeClient:
    def __init__(
        self,
        endpoint: str,
        api_key: str,
        *,
        data_base_url: str | None = None,
        allowed_tools: frozenset[str] = DEFAULT_ALLOWED_TOOLS,
        default_timeout_seconds: float = 5.0,
        call_timeout_seconds: float | None = None,
        data_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._endpoint = endpoint
        self._auth = auth_headers(api_key)
        self._data_base_url = data_base_url.rstrip("/") if data_base_url else None
        self._allowed_tools = allowed_tools
        # 초기화·도구 목록·ready용 짧은 상한.
        self._default_timeout = default_timeout_seconds
        # Data API 상한. QueryForge는 Parquet을 읽고 페이지 전수 Decimal 검사를 하므로
        # 초기화와 같은 5초로 묶으면 큰 Dataset에서 끊긴다.
        self._call_timeout = call_timeout_seconds or default_timeout_seconds
        self._discovery_lock = asyncio.Lock()
        self._tools: tuple[QueryForgeToolDefinition, ...] = ()
        self._data_client = data_client or httpx.AsyncClient(headers=self._auth)
        self._owns_data_client = data_client is None
        self._closed = False

    def __repr__(self) -> str:
        return f"McpQueryForgeClient(endpoint={self._endpoint!r}, api_key=<redacted>)"

    async def connect(self, timeout_seconds: float | None = None) -> None:
        timeout = timeout_seconds or self._default_timeout
        async with self._session_scope(timeout):
            return

    @asynccontextmanager
    async def _session_scope(self, timeout: float) -> AsyncIterator[ClientSession]:
        if self._closed:
            raise QueryForgeUnavailable("QueryForge client is closed")
        async with AsyncExitStack() as stack:
            try:
                # 읽기 상한은 도구 호출 상한(`call_timeout`)이다. 전에는 httpx 기본값(전 구간 5초)이라
                # QueryForge 가 22초 걸린 query 를 끝까지 돌려 성공했는데도(`ds_000000127`) 이쪽이 5초에
                # 응답 SSE 를 끊고 `QueryForgeUnavailable` → 503 `DL_UPSTREAM_UNAVAILABLE` 로 올렸다
                # (2026-11-10 백로그 데이터 질문 9건 중 8건). 연결·쓰기는 짧은 상한 그대로 — 원천이
                # 아예 응답하지 않는 경우는 지금처럼 빨리 실패한다. 호출 전체는 `call_tool` 의
                # `wait_for(remaining)` 이 턴 마감으로 다시 묶는다
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        headers=self._auth,
                        timeout=httpx.Timeout(self._default_timeout, read=max(self._call_timeout, timeout)),
                    )
                )
                read_stream, write_stream, _ = await stack.enter_async_context(
                    streamable_http_client(self._endpoint, http_client=client)
                )
                session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
                await asyncio.wait_for(session.initialize(), timeout)
            except Exception as exc:
                raise QueryForgeUnavailable("QueryForge MCP initialization failed") from exc
            yield session

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._tools = ()
        if self._owns_data_client:
            await self._data_client.aclose()

    async def discover_tools(
        self, timeout_seconds: float | None = None, *, refresh: bool = False
    ) -> tuple[QueryForgeToolDefinition, ...]:
        timeout = timeout_seconds or self._default_timeout
        async with self._discovery_lock:
            if self._tools and not refresh:
                return deepcopy(self._tools)
            try:
                async with self._session_scope(timeout) as session:
                    listed = await asyncio.wait_for(session.list_tools(), timeout)
            except Exception as exc:
                self._tools = ()
                if isinstance(exc, QueryForgeUnavailable):
                    raise
                raise QueryForgeUnavailable("QueryForge tool discovery failed") from exc
            discovered = tuple(
                QueryForgeToolDefinition(
                    name=tool.name,
                    description=tool.description or "",
                    input_schema=deepcopy(tool.inputSchema),
                )
                for tool in listed.tools
                if tool.name in self._allowed_tools
            )
            names = {tool.name for tool in discovered}
            missing = self._allowed_tools - names
            if missing:
                raise QueryForgeUnavailable(f"QueryForge required capabilities are unavailable: {sorted(missing)!r}")
            self._tools = discovered
            return deepcopy(discovered)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        application_session_id: str | None,
        timeout_seconds: float,
    ) -> QueryForgeResult:
        if name not in self._allowed_tools:
            raise ValueError("QueryForge tool is not allowed")
        if timeout_seconds <= 0:
            raise TimeoutError("QueryForge deadline exhausted")
        deadline = time.monotonic() + timeout_seconds
        payload = deepcopy(arguments)
        if application_session_id is not None:
            payload["session_id"] = application_session_id
        try:
            async with self._session_scope(min(timeout_seconds, self._default_timeout)) as session:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("QueryForge deadline exhausted")
                called = await asyncio.wait_for(session.call_tool(name, payload), remaining)
        except asyncio.TimeoutError as exc:
            self._tools = ()
            raise TimeoutError("QueryForge call timed out") from exc
        except TimeoutError:
            self._tools = ()
            raise
        except Exception as exc:
            self._tools = ()
            if isinstance(exc, QueryForgeUnavailable):
                raise
            raise QueryForgeUnavailable("QueryForge tool call failed") from exc
        structured = deepcopy(called.structuredContent or {})
        if not isinstance(structured, dict):
            raise QueryForgeUnavailable("QueryForge returned an invalid structured response")
        error = self._normalize_error(structured.get("error"))
        return QueryForgeResult(
            ok=bool(structured.get("ok", not called.isError)),
            application_session_id=structured.get("session_id"),
            payload=structured,
            error=error,
        )

    async def ready(self, timeout_seconds: float) -> bool:
        try:
            await asyncio.wait_for(
                self.discover_tools(timeout_seconds, refresh=True), timeout_seconds
            )
            return True
        except (TimeoutError, asyncio.TimeoutError, QueryForgeUnavailable):
            return False

    async def release_application_session(
        self, application_session_id: str, timeout_seconds: float
    ) -> None:
        if not self._data_base_url:
            raise QueryForgeUnavailable("QueryForge Data API base URL is not configured")
        if timeout_seconds <= 0:
            raise TimeoutError("QueryForge release deadline exhausted")
        encoded = quote(application_session_id, safe="")
        try:
            response = await self._data_client.post(
                f"{self._data_base_url}/data/sessions/{encoded}/release",
                headers=self._auth,
                timeout=min(timeout_seconds, self._call_timeout),
            )
            if response.status_code == 404:
                return
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise TimeoutError("QueryForge session release timed out") from exc
        except httpx.HTTPError as exc:
            raise QueryForgeUnavailable("QueryForge session release failed") from exc

    async def fetch_dataset_rows(
        self,
        dataset_id: str,
        application_session_id: str,
        *,
        offset: int,
        limit: int,
        timeout_seconds: float,
    ) -> QueryForgeHttpResult:
        return await self._data_get(
            f"/data/datasets/{quote(dataset_id, safe='')}/rows",
            application_session_id,
            timeout_seconds,
            params={"offset": offset, "limit": limit},
        )

    async def fetch_dataset_meta(
        self,
        dataset_id: str,
        application_session_id: str,
        *,
        timeout_seconds: float,
    ) -> QueryForgeHttpResult:
        return await self._data_get(
            f"/data/datasets/{quote(dataset_id, safe='')}/meta",
            application_session_id,
            timeout_seconds,
        )

    async def _data_get(
        self,
        path: str,
        application_session_id: str,
        timeout_seconds: float,
        *,
        params: dict[str, int] | None = None,
    ) -> QueryForgeHttpResult:
        if not self._data_base_url:
            raise QueryForgeUnavailable("QueryForge Data API base URL is not configured")
        if timeout_seconds <= 0:
            raise TimeoutError("QueryForge data deadline exhausted")
        try:
            response = await self._data_client.get(
                f"{self._data_base_url}{path}",
                headers={**self._auth, "x-session-id": application_session_id},
                params=params,
                timeout=min(timeout_seconds, self._call_timeout),
            )
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("response must be an object")
            return QueryForgeHttpResult(response.status_code, deepcopy(payload))
        except httpx.TimeoutException as exc:
            raise TimeoutError("QueryForge data request timed out") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise QueryForgeUnavailable("QueryForge data request failed") from exc

    @staticmethod
    def _normalize_error(raw: Any) -> QueryForgeFailure | None:
        if not isinstance(raw, dict):
            return None
        details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
        raw_candidates = details.get("candidates", details.get("did_you_mean", []))
        candidates = raw_candidates if isinstance(raw_candidates, list) else []
        safe = McpQueryForgeClient._safe_error_details(details)
        return QueryForgeFailure(
            code=str(raw.get("code", "UNKNOWN")),
            message=str(raw.get("message", "QueryForge rejected the request")),
            retryable=bool(raw.get("retryable", False)),
            hint=str(raw["hint"]) if raw.get("hint") is not None else None,
            candidates=tuple(deepcopy(candidates)),
            safe_metadata=safe,
        )

    @staticmethod
    def _safe_error_details(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: McpQueryForgeClient._safe_error_details(nested)
                for key, nested in value.items()
                if str(key).lower() not in SENSITIVE_ERROR_KEYS
            }
        if isinstance(value, list):
            return [McpQueryForgeClient._safe_error_details(item) for item in value]
        return deepcopy(value)
