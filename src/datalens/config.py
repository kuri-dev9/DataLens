from __future__ import annotations

from functools import lru_cache

from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DATALENS_",
        env_file=None,
        case_sensitive=False,
        extra="ignore",
    )

    http_host: str = "0.0.0.0"
    http_port: int = Field(8000, ge=1, le=65535)
    log_level: Literal["critical", "error", "warning", "info", "debug"] = "info"
    # 임시 디버그(PoC): 최근 구조화 로그를 메모리에 보관하고 /v1/debug/logs로 노출한다.
    # 데모 디버그 콘솔이 request_id로 서버 로그를 끌어오는 용도. 운영 전 제거 대상.
    debug_log_buffer: bool = False
    debug_log_buffer_size: int = Field(2000, gt=0, le=20000)
    # QueryForge query/transform 상한이 각 60초이므로(실측 최소값), 무거운 조회와 변환이
    # 한 턴에 들어가면 240초로는 답변 직전에 끊긴다.
    request_deadline_seconds: float = Field(300.0, gt=0)
    session_ttl_seconds: float = Field(1800.0, gt=0)
    country: Literal["KR", "JP"] = "KR"
    queryforge_endpoint: AnyHttpUrl = "http://127.0.0.1:20001/mcp"
    queryforge_data_base_url: AnyHttpUrl = "http://127.0.0.1:20001"
    # QueryForge 를 키 없이 띄웠으면 비운다(QueryForge ADR-039). 비어 있으면 인증 헤더를 보내지 않는다.
    queryforge_api_key: SecretStr = SecretStr("")
    # MCP 초기화·도구 목록·ready(헬스체크) 전용. 장애 감지를 늦추지 않도록 짧게 둔다.
    queryforge_timeout_seconds: float = Field(5.0, gt=0)
    # 실제 도구 호출과 Data API 상한. QueryForge 실측 최소값(query 60s, transform 60s,
    # transform 큐 대기 5s, 카탈로그 갱신 시 column_range 프로브 30s)을 덮을 수 있어야 한다.
    queryforge_call_timeout_seconds: float = Field(70.0, gt=0)
    agent_max_tool_calls: int = Field(12, gt=0)
    agent_recovery_budget: int = Field(5, ge=0)
    # 빈 출력의 생성 토큰이 이 값 이상이면 깨진 query 호출로 보고 ``format`` 강제 조회로 한 번 받는다(2026-11-10).
    # 실측 schema 호출 29~39 · query 호출 162~172 · 빈 출력 134~164 토큰. 0 이면 끈다. **초기값이다**
    agent_structured_retry_min_eval: int = Field(100, ge=0)
    # QueryForge preview.max_rows와 같은 값. 그보다 줄이면 작은 모델이 받은 몇 행을
    # 전체 결과로 오인하는 사례가 많아 QueryForge가 실측 끝에 20으로 올린 값이다.
    agent_preview_rows: int = Field(20, ge=1, le=100)
    llm_provider: Literal["ollama"] = "ollama"
    ollama_base_url: AnyHttpUrl = "http://127.0.0.1:11434"
    ollama_model: str = Field("gemma4:26b", min_length=1, max_length=128)
    ollama_request_timeout_seconds: float = Field(120.0, gt=0)
    # 유휴 판정 기준. 이 시간 동안 스트림 청크가 하나도 없을 때만 LLM 호출을 끊는다(ADR-033).
    ollama_idle_timeout_seconds: float = Field(120.0, gt=0)
    # 단일 생성의 토큰 상한. 반복 루프처럼 "살아있지만 끝나지 않는" 생성을 유일하게 끊는 장치다.
    ollama_num_predict: int = Field(2048, gt=0)
    # 질문이 think 를 켰을 때만 쓰는 상한. 생각도 이 안에서 세므로 평소 상한으로는 본문이 나오기 전에 끊긴다.
    ollama_think_num_predict: int = Field(8192, gt=0)
    # 답을 고쳐 쓸 때 마감 앞에 남겨 두는 시간 — 부르는 쪽도 같은 시각에 끊는다(ADR-049)
    agent_reply_reserve_seconds: float = Field(10.0, ge=0)
    # 생성 진행 중 progress 이벤트 발행 주기.
    llm_progress_interval_seconds: float = Field(15.0, gt=0)
    # preview 20행과 늘어난 시스템 프롬프트를 담을 수 있어야 한다.
    ollama_num_ctx: int = Field(16384, gt=0)
    ollama_temperature: float = Field(0.2, ge=0)
    ollama_top_p: float = Field(0.95, ge=0, le=1)
    ollama_top_k: int = Field(64, gt=0)
    # 1.0 = 끔(Ollama 기본 동작을 바꾸지 않는다). 증거 답의 값은 설정 화면이 모드별로 준다
    # 이 값을 .env 로 주지 않으면 agent 모드는 1.1(초기값)을 쓴다 — runtime_config._MODE_PARAM_DEFAULTS
    ollama_repeat_penalty: float = Field(1.0, ge=1.0, le=2.0)
    # 비우면 보내지 않는다(Ollama 기본 5분). 예: 30m · 2h · -1(무기한, 메모리 상시 점유) · 0(즉시 내림)
    ollama_keep_alive: str | None = None
    enable_thinking: bool = False
    # 설정 화면(/ui)이 모드별 맥락·파라미터를 저장하는 파일. 비우면 저장하지 않는다(재시작 시 초기화).
    # 메모리와 같은 볼륨(/var/lib/datalens)에 두어 컨테이너를 다시 만들어도 남게 한다.
    runtime_config_path: str = "/var/lib/datalens/runtime.json"
    # 설정 화면의 "최근 전송 원문"을 모드별로 몇 건 보관하나. 메모리에만 둔다(증거 원문이 들어 있다).
    trace_keep: int = Field(5, ge=0, le=50)
    # agent(일반 질문) 원문을 sqlite 에 몇 건 남기나 — 초기값 200(2026-11-10 사용자 결정). 0 이면 남기지 않는다
    agent_trace_keep: int = Field(200, ge=0, le=2000)
    memory_enabled: bool = True
    memory_path: str = "/var/lib/datalens/memory.sqlite3"
    # QueryForge 도구 사용 안내(ADR-042) — 마지막으로 받은 안내를 남겨 QueryForge 가 꺼져 있어도 같은 안내로 답한다
    tool_guide_cache_path: str = "/var/lib/datalens/tool_guide.json"
    # 이 간격보다 오래된 안내는 다음 요청 때 다시 받는다(guide_version 이 같으면 파일은 그대로)
    tool_guide_refresh_seconds: float = Field(300.0, gt=0)
    embedding_model: str = Field("bge-m3", min_length=1, max_length=128)
    # 비워두면 LLM과 같은 Ollama를 쓴다. CPU 전용 인스턴스를 따로 띄웠다면 그 주소를 넣는다.
    embedding_base_url: AnyHttpUrl | None = None
    embedding_api: Literal["ollama", "openai"] = "ollama"
    embedding_api_key: SecretStr | None = None
    memory_recipe_limit: int = Field(3, ge=0, le=10)
    memory_term_limit: int = Field(5, ge=0, le=20)
    memory_threshold: float = Field(0.55, ge=0, le=1)
    memory_merge_threshold: float = Field(0.93, ge=0, le=1)
    memory_max_recipes: int = Field(500, gt=0)
    memory_timeout_seconds: float = Field(5.0, gt=0)
    # 대화 영속화(ADR-038) — sqlite 면 대화(턴)를 memory_path 파일에 남겨 유휴 만료·재시작 뒤에도 같은
    # session_id 로 이어진다. memory 면 예전처럼 실행 상태와 함께 사라진다. 메모리 기능(memory_enabled)과 독립이다
    conversation_store: Literal["sqlite", "memory"] = "sqlite"
    # 보존 기간(마지막 턴 기준)·개수 상한 — 먼저 닿는 쪽으로 오래된 대화부터 지운다
    conversation_retention_days: int = Field(30, gt=0, le=3650)
    conversation_max: int = Field(2000, gt=0, le=1_000_000)
    cors_origins: str = "*"
    api_key: SecretStr

    @property
    def allowed_cors_origins(self) -> tuple[str, ...]:
        origins = tuple(item.strip() for item in self.cors_origins.split(",") if item.strip())
        return origins or ("*",)

    @property
    def timezone(self) -> str:
        return {"KR": "Asia/Seoul", "JP": "Asia/Tokyo"}[self.country]

    @property
    def default_locale(self) -> Literal["ko", "ja"]:
        return {"KR": "ko", "JP": "ja"}[self.country]

    def queryforge_url(self) -> str:
        return str(self.queryforge_endpoint)

    def queryforge_data_url(self) -> str:
        return str(self.queryforge_data_base_url).rstrip("/")

    def ollama_url(self) -> str:
        return str(self.ollama_base_url).rstrip("/")

    def embedding_url(self) -> str:
        return str(self.embedding_base_url).rstrip("/") if self.embedding_base_url else self.ollama_url()


@lru_cache
def get_settings() -> Settings:
    return Settings()
