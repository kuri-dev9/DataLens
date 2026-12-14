# DataLens HTTP API

모든 엔드포인트는 `/v1/health`를 제외하고 `x-api-key` 헤더가 필요하다. Dataset 및
세션 종속 리소스는 모두 `/v1/sessions/{session_id}/` 아래에 있다. 세션 ID를 쿼리
파라미터로 받지 않는다. Dataset과 카탈로그 경로는 Ollama나 다른 LLM을 호출하지 않는다.

## CORS

허용 Origin은 `DATALENS_CORS_ORIGINS`의 쉼표 구분 목록으로 설정하며 기본값은 PoC용
`*`이다. 브라우저 프리플라이트 `OPTIONS`는 API Key 없이 처리된다. 허용 메서드는
`GET`, `POST`, `DELETE`, `OPTIONS`이고 허용 요청 헤더는 `x-api-key`, `content-type`,
`accept`다. 일반 JSON 및 SSE 응답 모두 `Access-Control-Allow-Origin`을 포함한다.

## 세션과 대화 (ADR-038)

세션은 두 층이다. **대화**(질문·답 기록)는 SQLite 에 보존 기간(기본 30일, 최대 2,000개) 동안 남고,
**실행 상태**(QueryForge Application Session·데이터셋 계보)는 메모리에 있다가 유휴 TTL(기본 30분)이나
재시작에 거둬진다. 거둬진 뒤 같은 `session_id`로 `POST …/messages`가 오면 404가 아니라 대화 기록으로
이력을 다시 채워 답하고 응답 `metadata.resumed=true`를 싣는다(SSE는 `done` 이벤트의 `metadata`). 되살린
세션은 데이터셋 계보가 비어 있어 앞 턴의 `dataset_id`는 쓸 수 없다. `DL_SESSION_NOT_FOUND`는 한 번도
없었거나, DELETE 했거나, 보존 기간이 지난 세션에만 온다. `DATALENS_CONVERSATION_STORE=memory`면 예전
동작(만료·재시작에 대화까지 소멸)이고 아래 조회 경로는 503 `DL_CONVERSATION_DISABLED`다.

| 메서드·경로 | 내용 |
|---|---|
| `POST /v1/sessions` | 본문 선택 `locale`, `client_ref`(1~128자 — 예: graphio 사건 ID). `client_ref`를 주면 응답에 그대로 실린다 |
| `GET /v1/sessions?client_ref=…&limit=…` | 대화 목록(최근 순). `client_ref`는 정확히 일치. `limit` 기본 20, 1~100 |
| `GET /v1/sessions/{session_id}` | 대화 메타 |
| `GET /v1/sessions/{session_id}/turns?after=…&limit=…` | 턴 목록(seq 오름차순). `after` 기본 0, `limit` 기본 50, 1~200 |
| `DELETE /v1/sessions/{session_id}` | 실행 상태 정리 + 대화 행 삭제. 204 |

```http
POST /v1/sessions
{"locale": "ko", "client_ref": "EVT-0a1b2c3d"}
```

```json
{
  "session_id": "dls_VSd3ZJGpdrbga3RZ1UZFRa2O",
  "created_at": "2026-12-14T01:02:03.000000Z",
  "expires_at": "2026-12-14T01:32:03.000000Z",
  "locale": "ko",
  "client_ref": "EVT-0a1b2c3d"
}
```

`client_ref` 없이 만들면 응답에 `client_ref` 키가 없다(예전 모양).

```http
GET /v1/sessions?client_ref=EVT-0a1b2c3d
```

```json
{
  "sessions": [
    {
      "session_id": "dls_VSd3ZJGpdrbga3RZ1UZFRa2O",
      "client_ref": "EVT-0a1b2c3d",
      "locale": "ko",
      "created_at": "2026-12-14T01:02:03.000000Z",
      "last_turn_at": "2026-12-14T01:05:41.120000Z",
      "turn_count": 3,
      "first_question": "어제 서울 접속 성공률이 왜 떨어졌나요?",
      "status": "idle"
    }
  ]
}
```

`GET /v1/sessions/{session_id}`는 위 항목 하나를 그대로 돌려준다. `status`는 `active`(실행 상태가
메모리에 있음) | `idle`(만료·재시작 — 다음 질문에서 되살아남). `first_question`은 첫 표시용 질문 앞 120자.

```http
GET /v1/sessions/dls_VSd3ZJGpdrbga3RZ1UZFRa2O/turns?after=0&limit=50
```

```json
{
  "session_id": "dls_VSd3ZJGpdrbga3RZ1UZFRa2O",
  "turns": [
    {
      "seq": 1,
      "at": "2026-12-14T01:02:30.481000Z",
      "request_id": "dlr_...",
      "mode": "agent",
      "locale": "ko",
      "question": "어제 서울 접속 성공률이 왜 떨어졌나요?",
      "answer": "어제 서울 접속 성공률은 …",
      "warnings": ["QF_EMPTY_RANGE"],
      "datasets": [{"dataset_id": "ds_000000001", "row_count": 24}],
      "verdict_at": null
    }
  ],
  "next_after": null
}
```

- `question`은 표시용 질문이다 — graphio 포장 메시지(지시·증거팩)에서 `[질문]`/`운영자 질문:` 부분만 뽑는다.
  모델에 보낸 원문은 이 API로 내보내지 않는다(이력 재구성용으로만 저장).
- `answer`는 사용자에게 간 최종 답. evidence 모드는 `POST /v1/sessions/{id}/verdict`의 `final`이 오면 그것으로
  바뀌고 `verdict_at`이 채워진다(verdict 응답에 갱신한 턴 `conversation_turn`이 실린다).
- `datasets`는 표시용 참조(id·row_count)다. 재사용용이 아니다.
- `next_after`가 `null`이 아니면 그 값을 `after`로 다시 불러 다음 쪽을 받는다.
- `question`은 `POST …/messages` 본문의 `display_question`(선택, 1~2,000자)을 주면 그 값이다. 생략하면
  `[質問]`·`[질문]`·`운영자 질문:` 표지 뒤 글을 찾는다 — 규칙 문장 속 표지에 속을 수 있으므로 graphio 처럼
  질문을 포장해 보내는 호출자는 `display_question`을 함께 보내는 편이 안전하다.

### 대화 이력 (ADR-041)

agent 모드의 시스템 지시문은 DataLens 고유 규칙 + QueryForge 도구 안내(이름·한 줄 용도) + 업무 용어 사전이다(ADR-042).
도구 사용 규칙은 모델이 `get_tool_spec` 으로 받는다. 매 요청 싣는 단계는 설정 화면 `guide_always`(index | brief)로 바꾼다.
용어 사전은 QueryForge 설명 오버레이(`QUERYFORGE_DESCRIPTIONS_FILE`)의 `glossary` 에서 온다.

agent 모드는 세션의 지난 대화를 이렇게 싣는다(설정 화면 `history_chars`, 기본 8,000자 · 0 이면 예전처럼 항목 수만).

- 지난 user 항목은 **질문만**(`display_question` → 표지로 찾은 질문 → 원문 순). 지금 메시지는 원문 그대로다.
- 최신부터 거꾸로 글자 예산 안에서 싣는다. 넘친 앞부분은 대화 기록에서 「번호. Q(80자) / A(120자)」 줄
  요약 한 덩어리(최대 20줄)로 싣는다 — LLM 호출은 없다.
- evidence 모드는 바꾸지 않았다(최근 6항목 원문 — 첫 턴 증거팩이 이력에 있어야 한다).

## Dataset 행 조회

```http
GET /v1/sessions/dls_example_session_12345/datasets/ds_000000001/rows?offset=0&limit=1000
x-api-key: <DataLens API key>
```

`offset` 기본값은 0, `limit` 기본값은 100이며 최대값은 1000이다. 1000을 초과한
`limit`은 1000으로 제한한 뒤 QueryForge에 전달한다. 성공 응답은 QueryForge payload를
가공하거나 요약하지 않고 그대로 반환한다.

```json
{
  "dataset_id": "ds_000000001",
  "offset": 0,
  "limit": 1000,
  "rows": [{"event_time": "2026-09-14T00:00:00", "value": 7}],
  "warnings": []
}
```

## Dataset 메타데이터

```http
GET /v1/sessions/dls_example_session_12345/datasets/ds_000000001/meta
x-api-key: <DataLens API key>
```

```json
{
  "dataset_id": "ds_000000001",
  "row_count": 323,
  "columns": [{"name": "value", "type": "int64"}],
  "parent_dataset_id": null
}
```

유효하지 않은 세션, 타 세션 소유 Dataset, 존재하지 않는 Dataset은 모두 동일한 404
`DL_DATASET_NOT_FOUND`로 반환하여 Dataset 존재 여부를 노출하지 않는다.

## 카탈로그 테이블 조회

```http
GET /v1/sessions/dls_example_session_12345/catalog/tables?offset=0&limit=1000&pattern=report
x-api-key: <DataLens API key>
```

`pattern`은 대소문자를 구분하지 않는 부분 일치 필터다. DataLens는 QueryForge의 `schema`
Tool을 MCP로 직접 호출하며 QueryForge가 적용한 allowlist 결과를 추가로 변경하지 않는다.
아직 QueryForge 컨텍스트가 없는 새 DataLens 세션이면 이 호출에서 컨텍스트를 만들고 이후
Dataset 소유권 검사에 사용할 수 있도록 세션에 연결한다.

```json
{
  "offset": 0,
  "limit": 1000,
  "total_count": 2,
  "returned_count": 2,
  "tables": [{"name": "daily_report"}, {"name": "monthly_report"}],
  "truncated": false,
  "warnings": []
}
```

## 카탈로그 컬럼 조회

```http
GET /v1/sessions/dls_example_session_12345/catalog/tables/orders/columns
x-api-key: <DataLens API key>
```

```json
{
  "table": "orders",
  "total_count": 2,
  "returned_count": 2,
  "columns": [{"name": "id", "type": "int64"}, {"name": "amount", "type": "decimal"}],
  "truncated": false,
  "warnings": []
}
```

## 오류 매핑

| HTTP | DataLens 코드 | 의미 |
|---|---|---|
| 400 | `DL_INVALID_PAGINATION` | offset 또는 limit이 유효하지 않음 |
| 400 | `DL_INVALID_REQUEST` | 요청 형식 오류(대화 목록·턴의 `limit`/`after` 범위 밖, `client_ref` 길이 등) |
| 401 | `DL_UNAUTHORIZED` | DataLens API Key 누락 또는 불일치 |
| 404 | `DL_SESSION_NOT_FOUND` | 세션이 없음 — 한 번도 없었거나, 삭제됐거나, 보존 기간이 지남 |
| 503 | `DL_CONVERSATION_DISABLED` | 대화 저장이 꺼져 있음(`DATALENS_CONVERSATION_STORE=memory`) |
| 404 | `DL_DATASET_NOT_FOUND` | 세션/Dataset이 없거나 소유권이 다름 |
| 404 | `DL_CATALOG_NOT_FOUND` | 테이블이 없거나 접근이 허용되지 않음 |
| 504 | `DL_UPSTREAM_TIMEOUT` | QueryForge 요청 시간 초과 |
| 503 | `DL_UPSTREAM_UNAVAILABLE` | QueryForge 연결 불가 |
| 502 | `DL_CATALOG_UNAVAILABLE` | QueryForge 카탈로그 오류 |

## SSE 스트리밍

메시지, Dataset rows, 카탈로그 tables 경로는 같은 URL에서 `Accept` 헤더로 응답 방식을
협상한다. `Accept: text/event-stream`이면 SSE, `application/json` 또는 헤더 미지정이면
기존 JSON 응답이다. SSE 응답은 `Cache-Control: no-cache`와
`X-Accel-Buffering: no`를 포함하고, 장시간 이벤트가 없으면 15초마다 `: ping` 주석을 보낸다.

메시지 스트림 이벤트는 `start`, `tool_call`, `progress`, `token`, `dataset`, `done` 순서로
발생할 수 있다. 오류는 기존 `DL_*` 본문을 담은 `error` 이벤트 후 종료된다. thinking 블록은
제거되어 `token` 이벤트에 포함되지 않는다. `done` 이벤트의 data에는 `metadata`와 함께
턴 중 수집된 상류 경고 `warnings` 배열이 포함된다(JSON 응답의 `warnings`와 동일 구조).
만료·재시작된 대화를 이 턴에서 되살렸으면 `metadata.resumed`가 `true`다(JSON 응답도 같다. 그 외 턴에는 키가 없다).

LLM 생성이 오래 걸리면(기본 15초 간격) `progress` 이벤트로 작업이 살아 있음을 알린다.
`: ping` 주석은 연결 생존 표시일 뿐이므로, 작업 진행 여부는 `progress`로 판단해야 한다.
`thinking`이 true면 모델이 화면에 보이지 않는 추론을 진행 중이라는 뜻이다.

```text
event: start
data: {"request_id":"dlr_...","session_id":"dls_..."}

event: progress
data: {"stage":"llm","elapsed_ms":15200,"chunks":34,"thinking":true}

event: token
data: {"text":"안녕하세요"}

event: done
data: {"status":"completed","warnings":[],"metadata":{"duration_ms":1200,"tool_calls":0}}
```

rows 스트림은 `meta` → 100행 단위 `rows` → `done`, 카탈로그 스트림은 `meta` →
100개 단위 `tables` → `done` 이벤트를 사용한다. `limit`이 있으면 그 범위까지만 보낸다.

브라우저 `EventSource`는 `x-api-key` 같은 커스텀 헤더를 지정할 수 없으므로 사용할 수 없다.

## 임시 디버그 — 서버 로그 조회 (운영 전 제거 대상)

`DATALENS_DEBUG_LOG_BUFFER=true`로 기동하면 최근 구조화 로그(기본 2,000건)를 메모리에
보관하고 `GET /v1/debug/logs?request_id=<dlr_...>&limit=300`으로 노출한다. 다른 경로와
동일하게 `x-api-key`가 필요하다. 데모 디버그 콘솔은 각 턴 종료 시 이 경로를 호출해
"서버 로그" 섹션으로 덧붙이며, 플래그가 꺼져 있으면(404) 조용히 건너뛴다.
구현은 `datalens/api/debug_log_buffer.py` 한 모듈에 격리되어 있다.
UI에서는 `fetch`와 `ReadableStream`을 사용해야 한다.

```js
const response = await fetch(`/v1/sessions/${sessionId}/messages`, {
  method: "POST",
  headers: {
    "content-type": "application/json",
    "accept": "text/event-stream",
    "x-api-key": apiKey,
  },
  body: JSON.stringify({message: "테이블을 보여줘"}),
});

const reader = response.body.getReader();
const decoder = new TextDecoder();
while (true) {
  const {value, done} = await reader.read();
  if (done) break;
  consumeSseText(decoder.decode(value, {stream: true}));
}
```
