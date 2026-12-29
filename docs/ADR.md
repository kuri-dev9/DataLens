# QueryForge — Architecture Decision Records

| 항목 | 내용 |
|---|---|
| 문서 ID | ADR-INDEX |
| 버전 | 0.8 |
| 최종 수정 | 2026-09-08 |
| 적용 범위 | QueryForge (일부 초기 DataLens 연계 결정은 역사적 배경으로 유지) |

## 이 문서의 목적

본 프로젝트는 착수 시점에 미확정 사항이 다수 존재한다. 미확정 항목을 문서 본문에 "TBD"로만
남기면 결정이 누락되거나 구현 단계에서 임의로 확정된다. 이를 방지하기 위해 모든 주요 기술 결정을
ADR로 분리하여 **결정 상태 / 대안 / 판단 기준 / 재검토 시점**을 명시적으로 관리한다.

### 상태 정의

| 상태 | 의미 |
|---|---|
| `ACCEPTED` | 확정. 변경 시 ADR 개정 필요 |
| `PROVISIONAL` | 잠정 결정. 지정된 시점에 실측 결과로 재검토 |
| `OPEN` | 미결정. 결정 기한과 필요 정보 명시 |
| `DEFERRED` | PoC 범위 외. 인터페이스만 확보 |
| `SUPERSEDED` | 다른 ADR로 대체됨 |

## ADR-001 — LLM 모델 및 서빙 스택

**상태**: `SUPERSEDED` — QueryForge 제품 범위 밖

### 맥락

초기 통합 구상에는 LLM 모델과 서빙 스택 선택이 포함되어 있었다. QueryForge가 독립 MCP Server로
분리되면서 모델 실행은 MCP Client 또는 상위 Agent의 책임이 되었다.

### 결정

- QueryForge는 특정 모델, GPU 또는 LLM 서빙 런타임에 의존하지 않는다.
- Client는 `tools/list`로 공개되는 JSON Schema를 사용해 tool call을 생성한다.
- 모델 선정과 컨텍스트 예산은 QueryForge 외부 배포 구성에서 결정한다.

---

## ADR-002 — Query 생성 경로

**상태**: `ACCEPTED` (재검토 S2)

### 결정

**Structured Query Specification을 유일한 1차 경로로 한다.**

- Spec의 중첩 깊이는 **최대 2단계**로 제한한다. 필터 기본형은 flat 리스트(암묵적 AND)이며,
  OR가 필요한 경우 명시적 그룹 1단계까지만 허용한다.
- operator는 자유 문자열이 아닌 **enum**으로 고정하고, 값은 타입을 명시한다.
- JOIN은 모델이 테이블/컬럼을 직접 기술하지 않는다. `relationship` tool이 반환한
  **relationship id를 참조**하는 방식만 허용한다.
- Spec 생성 시 **constrained decoding으로 JSON Schema를 강제**한다. 프롬프트로 포맷을 요청하지 않는다.

### 근거

소형 로컬 모델의 실패는 대부분 깊은 중첩 JSON에서 발생한다. 스키마를 얕게 유지하고 디코더 레벨에서
형식을 강제하면 이 실패 모드가 구조적으로 제거된다. JOIN을 relationship id로 간접화하면 모델이
스키마를 암기할 필요가 없어져 오류율이 크게 감소하고, FK가 없는 DB에서 Semantic Layer로 관계를
보강하는 경로와도 자연스럽게 연결된다.

### 안전 경계

생성 주체와 무관하게 **최종 실행되는 SQL은 예외 없이 AST Validator를 통과**한다.
문자열 정규식 기반 검사는 사용하지 않는다.

### Raw SQL 비도입

`query_sql` 및 raw WHERE 입력은 도입하지 않는다. v1 외부 계약은 기존 5 Tool이며 QuerySpec → Planner →
SQL Generator → AST Validator 경로를 유일한 조회 경로로 유지한다.

### 재검토

S2 종료 시 golden set으로 QuerySpec 경로의 정답률·스텝 수를 재검토한다.

---

## ADR-003 — MCP Transport

**상태**: `ACCEPTED`

### 결정

**Streamable HTTP**를 채택한다. stdio는 사용하지 않는다.

### 근거

QueryForge는 DataLens 전용 부속이 아니라 Claude, GPT 등 표준 MCP Client가 독립 설치해 사용하는
**제품성 범용 MySQL Data MCP Server**다. stdio는 클라이언트
프로세스가 서버를 자식으로 기동하는 모델이라 수명이 종속되고, Dataset을 서버에 상주시키는 구조와
맞지 않는다. HTTP는 별도 컨테이너 배포, 독립 재기동, 다중 클라이언트, 헬스체크가 모두 자연스럽다.
docker-compose 기반 폐쇄망 배포와도 정합한다.

### 결과

- QueryForge는 독립 컨테이너로 기동한다.
- 인증은 ADR-011을 따른다.
- 네트워크 경계가 생기므로 MCP Response 크기 제한(ADR-017)이 더 중요해진다.
- 공식 MCP SDK의 Streamable HTTP session과 protocol header를 사용한다. transport session은
  protocol 협상에 필요하지만 Dataset 소유권이나 승인 상태의 기준으로 사용하지 않는다.
- Dataset 접근 namespace와 future MutationPlan 격리는 명시적 `session_id`로 식별한다. Dataset retention은 별도 Store 정책이다.

---

## ADR-004 — QueryForge 프로세스 모델 및 Dataset 공유

**상태**: `ACCEPTED`

### 맥락

Dataset을 프로세스 메모리에 보관하는 구조에서 멀티 워커로 기동하면, 후속 요청이 다른 워커로 라우팅될 때
`ds_001`을 찾지 못한다. 이는 발견 시점이 늦을수록 되돌리기 비싼 종류의 결함이다.

### 결정

PoC는 **단일 워커 프로세스 + Persistent Local DatasetStore**로 고정한다.
`--workers 1`을 기동 스크립트에 명시하고, 다중 워커 기동 시 **기동 자체를 실패**시킨다
(설정 검증 단계에서 명시적 에러).

QueryForge Application Session은 MCP Transport Session 및 DataLens Application Session과 구분한다. 동일 Client가 재연결하거나
다른 표준 MCP Client가 호출해도 `session_id` 기반 접근 격리는 동일하며 TTL/retention은 Store가 관리한다.

### 확장 경로

향후 동시성이 필요하면 다음 중 하나를 택한다. 인터페이스는 `DatasetStore` 추상화로 미리 분리해 둔다.

1. 단일-writer coordination을 둔 로컬 store 공유
2. 공유/object Dataset 저장소

### 근거

1인 개발·단일 고객사 PoC 규모에서 동시 세션 수가 적고, 조기 분산화는 검증 부담만 키운다.
다만 "왜 단일 워커인가"가 명시되지 않으면 배포 단계에서 무심코 워커를 늘려 장애가 발생하므로,
기동 시 강제 검증을 함께 둔다.

---

## ADR-005 — 대상 DBMS

**상태**: `ACCEPTED` (2026-08-10 MySQL 8 확정). 부속 확인 항목 일부 `OPEN`

### 결정

**MySQL 8.x를 1차 대상으로 확정**한다. Adapter 구현체는 MySQL 하나만 작성하며,
`DatabaseAdapter` 인터페이스는 다중 DBMS를 전제로 설계한다.

### 버전 확정에 따른 결과

MySQL 8.0 이상이 확정되었으므로 다음이 성립한다. SQL Generator의 5.7 분기는 작성하지 않는다.

| 기능 | 가용 | 활용 |
|---|---|---|
| 윈도우 함수 (`RANK`, `ROW_NUMBER`, `LAG`/`LEAD`) | 가능 | 대용량 rank/전기 대비 연산을 DB에서 처리 가능 |
| CTE (`WITH`) | 가능 | 다단계 집계 SQL의 가독성·검증 용이성 향상 |
| `MAX_EXECUTION_TIME` 힌트 | 가능 | 쿼리 타임아웃 구현 (ADR-012) |
| `information_schema.PARTITIONS` | 가능 | 파티션 메타데이터 수집 (ADR-016) |
| 파티션 프루닝 검증 (`EXPLAIN`) | 가능 | 프루닝 적용 여부 자동 테스트 |
| utf8mb4 기본 | 대체로 가능 | 일본어·한국어 처리 (콜레이션은 확인 필요) |

**단, PoC 1차 구현에서는 윈도우 함수 사용을 보류한다.** rank·delta·pct_change 계열은
Polars에서 처리한다(Dataset이 이미 축소된 상태이므로 비용이 낮고 검증이 쉽다).
DB 측 윈도우 함수는 대용량 rank 요구가 실제로 발생할 때 Query Planner의 비용 판단으로 도입한다.
가용성이 확보되었다는 사실만 기록해 둔다.

### 잔여 확인 사항 (액션 아이템)

1. FK 제약 존재 여부 (통계성 스키마는 미설정인 경우가 많음 → ADR-009와 연결)
2. 문자셋/콜레이션 (utf8mb4 여부, 정렬 규칙 — 일본어 정렬에 영향)
3. 읽기 전용 계정 발급 가능 여부

### 구현 메모

- 쿼리 타임아웃은 MySQL의 `MAX_EXECUTION_TIME` 힌트로 구현한다 (표준 타임아웃과 상이).
- 파티션 메타데이터는 `information_schema.PARTITIONS`에서 수집한다.

---

## ADR-006 — Persistent Local Dataset Storage

**상태**: `ACCEPTED`

### 결정

**로컬 영속 DatasetStore**를 기본 구현한다. Dataset data는 Parquet, metadata·lineage·수명 상태·ID 발급 상태는 SQLite에 저장한다. 메모리는 hot cache이고 디스크는 cold storage이자 재기동 복원의 기준이다. Dataset lifecycle은 conversation lifecycle과 분리한다.

| 파라미터 | 초기값 | 비고 |
|---|---|---|
| Dataset TTL | 30분 | 설정 가능 |
| 세션당 최대 Dataset | 20개 | 초과 시 LRU 축출 |
| 단일 Dataset 최대 행 수 | 1,000,000 | 초과 시 `RESULT_TOO_LARGE` |
| 전체 Dataset 메모리 상한 | 8GB | hot cache 상한, 설정 가능 |
| 전체 Dataset 디스크 상한 | 배포 설정 | cleanup/eviction policy 수행 |
| Retention | 배포 설정 | TTL, last-access, lineage 보존 정책 |

### 근거

`DatasetStore`는 `put/get/evict/stats/recover`를 제공한다. 임시 Parquet 작성·fsync·검증 후 rename하고 SQLite transaction에서 published 상태를 커밋하여 atomic publish한다. 중단 시 미완성 파일과 preparing record를 복구 절차에서 정리한다.

### ID와 소유권

`dataset_id`는 SQLite-backed sequence 또는 충돌 저항적 ULID/UUID 기반으로 발급하며 재기동·cleanup 뒤에도 재사용하지 않는다. `session_id`는 접근 격리를 위한 namespace이지 보존 기한이 아니다. 대화 종료 통지는 cleanup hint다.

---

## ADR-007 — SQL AST Parser

**상태**: `PROVISIONAL` — S1에서 확정

### 결정

**sqlglot**(MySQL dialect)을 1순위 후보로 평가한다.

### 판단 기준

1. MySQL 8 문법(윈도우 함수, CTE, 파티션 힌트) 파싱 정확도
2. AST 순회로 금지 구문(DML/DDL/multi-statement) 탐지 가능 여부
3. 폐쇄망 설치 가능 여부 (순수 Python, 외부 바이너리 의존 없음)
4. 라이선스 (MIT 확인)

### 대비책

특정 구문 파싱에 실패할 경우, 파서를 교체하는 것이 아니라 **파싱 실패 자체를 거부 사유로 처리**한다
(fail-closed). 파싱할 수 없는 SQL은 실행하지 않는다.

---

## ADR-008 — Session Store

**상태**: `ACCEPTED` (PoC), 확장 `DEFERRED`

### 결정

PoC는 **in-memory 세션 저장 + SQLite 영속화 옵션**으로 한다.
`SessionStore` 인터페이스를 분리하고 기본 구현은 in-memory, 재기동 시 대화 이력 보존이 필요하면
SQLite 구현체를 활성화한다.

### 근거

외부 저장소(Redis 등)는 폐쇄망 배포 구성요소를 늘린다. 단일 워커(ADR-004) 전제에서 in-memory로 충분하고,
SQLite는 추가 컨테이너 없이 영속화를 얻을 수 있는 유일한 선택지다.

---

## ADR-009 — Semantic Store 형식 및 Domain Pack

**상태**: `ACCEPTED`

> **개정 있음 (2026-08-10)** — 「개정된 결정」절의 *ADR-009 개정 — Semantic Source of Truth 재확인* 참조.
> Domain Pack의 Source of Truth 지위를 재확인했고, `semantic.yaml`의 alias 관리 방식과
> `relationships.yaml` 스키마 요구(ADR-027)가 갱신되었다.

### 맥락

Core를 domain-agnostic으로 유지한다는 원칙과, 실제로 정확히 동작해야 한다는 요구는 그대로 두면 충돌한다.
해법은 도메인 지식을 **코드가 아닌 배포 아티팩트**로 분리하는 것이다.

### 결정

**Domain Pack**을 1급 개념으로 정의한다. DataLens 리포에 위치하며 버전 관리된다.

```
packs/<pack_name>/
├── pack.yaml            # 이름, 버전, 대상 스키마 fingerprint, 호환 범위
├── semantic.yaml        # alias, entity mapping, metric/KPI 정의
├── relationships.yaml   # FK 부재 시 관계 보강 선언
├── partitions.yaml      # 테이블별 파티션 키, 기본 조회 기간, 최대 조회 범위
├── locale/
│   ├── ko.yaml          # 로케일별 alias (한국어 표기)
│   └── ja.yaml          # 로케일별 alias (일본어 표기)
└── examples.jsonl       # few-shot 예시
```

- QueryForge Core에는 도메인 개념이 존재하지 않는다. `SemanticProvider` 인터페이스로만 소비한다.
- 배포별 업무 지식은 **오직 Domain Pack 안에만** 존재한다.
- **CI 검사**: 설정된 금지 도메인 용어가 QueryForge Core에서 검출되면 빌드 실패한다.

### 근거

물리적 경계와 자동 검사가 없으면, 마감 압박 상황에서 도메인 조건이 Core로 유입되는 것을 막을 수 없다.
1인 개발 체제에서는 리뷰어가 없으므로 CI 검사가 유일한 방어선이다.

### FK 부재 대응

MySQL 통계 스키마는 FK를 설정하지 않는 경우가 흔하다. 이 경우 `relationship` tool이 아무것도 반환하지
못하므로, `relationships.yaml`은 **선택 사항이 아니라 PoC 필수 산출물**로 취급한다.
관계 정보는 `FK 자동 수집 ∪ 선언 보강`으로 병합하며, 출처(`source: fk | declared`)를 함께 반환한다.

---

## ADR-010 — Vector DB / RAG

**상태**: `DEFERRED`

> **개정 있음 (2026-08-10)** — 「개정된 결정」절의 *ADR-010 개정 — Vector / RAG 결정의 분할* 참조.
> 본 결정은 ADR-010a(Schema Retrieval) / 010b(Query Memory Retrieval) / 010c(문서 RAG)로 분할되었고,
> 각각의 재평가 게이트가 명시되었다. `SemanticProvider` 시그니처는 동결이며 확장은 반환 타입으로 한다.

### 결정

PoC 범위에서 제외한다. `SemanticProvider` 인터페이스와
`resolve_term / find_entity / find_metric / find_relationship` 시그니처만 확정하고,
구현체는 `DictionarySemanticProvider`(Domain Pack YAML 기반) 하나만 작성한다.

향후 `RAGSemanticProvider`, `LearnedSemanticProvider`를 추가 삽입할 수 있도록 인터페이스를 고정한다.

### 재검토

PoC 종료 후. 임베딩 모델 구동은 서버 #2의 잔여 GPU를 사용한다(ADR-001).

---

## ADR-011 — 인증 / 인가

**상태**: `ACCEPTED` (PoC), 확장 `OPEN`

### 결정

- **DataLens API**: 정적 API Key 헤더 인증. 세션은 발급된 `session_id`로 격리하며,
  타 세션의 `dataset_id` 접근은 거부한다.
- **QueryForge MCP**: 내부 네트워크 전용. 공유 시크릿 헤더 인증. 외부 노출 금지. DataLens 외 Client에도
  동일한 인증·Application Session·Policy Enforcement를 적용한다.
- **DB 계정**: v1은 읽기 전용 계정 1개를 서비스 계정으로 사용한다. Future controlled Mutation은
  별도 최소권한 credential을 사용하며 read credential과 공유하지 않는다.

### 미결 사항 (OPEN)

최종 시스템에서 사용자별 데이터 접근 제어가 요구되는지 여부는 고객사 요구사항 확인 필요.
요구될 경우 `사용자 → 허용 스키마/테이블 목록` 매핑을 Domain Pack이 아닌 별도 정책 계층으로 도입한다.

---

## ADR-012 — 장시간 쿼리 응답 방식

**상태**: `ACCEPTED` (PoC)

### 결정

PoC는 **동기 응답 + 타임아웃**으로 한다.

| 구간 | 상한 |
|---|---|
| DB 쿼리 | 30초 (`MAX_EXECUTION_TIME`) |
| Transform | 10초 |
| Agent 턴 전체 | 120초 |

Agent 턴 전체 120초 deadline은 **DataLens API/Application 계층이 소유**하며, API 진입 시 생성한 하나의
wall-clock deadline을 LLM Provider와 QueryForgeClient에 남은 시간으로 전달한다. DB 쿼리 30초와
Transform 10초는 QueryForge 내부 실행 제한이며 외부 120초 deadline을 대체하지 않는다.

응답 스트리밍(SSE)과 job + polling 방식은 API 계약에만 예약 필드를 두고 구현하지 않는다.

### 근거

A2 환경에서 LLM 추론 지연이 전체 응답 시간을 지배할 가능성이 높다(ADR-001).
스트리밍은 체감 개선 효과가 크지만, 실측 지연을 확인하기 전에 구현하면 최적화 대상을 잘못 잡게 된다.
S0 실측 후 재검토한다.

---

## ADR-013 — DB Credential 관리

**상태**: `ACCEPTED`

### 결정

- 소스 코드 및 일반 설정 파일에 평문 저장 **금지**.
- docker-compose의 `secrets` 또는 컨테이너 주입 환경변수를 사용한다.
- 설정 파일에는 참조 키만 기록한다 (`password_ref: DB_PASSWORD`).
- 로그·에러 메시지·MCP 응답에 접속 문자열이 노출되지 않도록 마스킹 필터를 적용한다.
- Read와 Future Mutation credential은 별도 참조·회전·권한 정책으로 구성할 수 있어야 한다.

### 근거

폐쇄망에서는 외부 Secret Manager 사용이 불가능하다. 컨테이너 주입 방식이 추가 인프라 없이
평문 저장을 회피할 수 있는 현실적 최선이다.

---

## ADR-014 — 배포 패키징

**상태**: `ACCEPTED`

### 결정

- **docker-compose** 기반 독립 배포를 사용한다. production compose는 `build:` 없이 versioned
  `queryforge:<version>` image만 실행한다.
- 폐쇄망 반입은 `scripts/package.sh`가 생성하는 **오프라인 image tar + compose + 환경 template + 설정 + checksum** bundle을 사용한다.
- QueryForge는 독립 설치 가능한 wheel과 컨테이너 이미지를 자체 산출물로 만들 수 있으나, DataLens
  runtime은 QueryForge Python package를 import하거나 wheel에 직접 의존하지 않는다. 두 제품의 runtime
  경계는 versioned Streamable HTTP MCP contract다.
- 인터넷 접근을 전제로 하는 설치 절차(pip install from PyPI 등)를 런타임에 포함하지 않는다.

### 반입 산출물 목록

1. `queryforge-<version>.tar` (Docker image)
2. `docker-compose.yml` + `.env.example` + `queryforge.yaml`
3. `README.md` + `THIRD_PARTY_LICENSES.md` + `SHA256SUMS`

---

## ADR-015 — 로케일 및 타임존

**상태**: `ACCEPTED`

### 결정

**단일 국가 코드 환경변수**에서 언어·타임존·표기 형식을 모두 파생시킨다.

```yaml
environment:
  DATALENS_COUNTRY: JP     # KR | JP
```

`locales/JP.yaml`이 language(`ja`), timezone(`Asia/Tokyo`), 날짜 표기, 주 시작 요일, 숫자 표기를 정의한다.
API Server와 QueryForge가 동일한 환경변수를 공유한다.

### 책임 분리

| 컴포넌트 | 로케일 사용 |
|---|---|
| QueryForge | **타임존만** 사용(날짜 경계 계산). 언어를 모른다. 오류는 **코드**로만 반환 |
| DataLens | 오류 코드와 결과를 로케일에 맞춰 문장으로 렌더링 |

### 구현 규칙

1. 프롬프트 템플릿과 사용자 대면 문자열은 코드에서 분리한다 (`prompts/ko/`, `prompts/ja/`).
2. 응답 언어는 추론하지 않는다. 세션 속성으로 결정된다.
3. Alias 해석 시 **NFKC 정규화 + 대소문자 통일**을 적용한다.
   일본어의 전각/반각·카타카나 표기 흔들림 대응이며, 한국어에도 무해하다.
4. Golden set 항목에 `locale` 필드를 처음부터 포함한다.

### 근거

PoC 최종 타깃은 일본어이나 개발 기준은 한국어다. 로케일 분리는 초기에 넣으면 비용이 거의 없고,
나중에 넣으면 프롬프트·에러 메시지·alias 사전 전반을 소급 수정해야 한다.

### 미결 사항

일자 경계(day boundary) 기준 — 데이터 적재가 UTC 기준인지 현지시 기준인지, 일배치 경계가 몇 시인지
확인 필요. **"어제"의 해석이 하루 틀어질 수 있는 항목이므로 S1 착수 전 확인.**
`partitions.yaml`에 `timezone`과 `day_boundary`를 명시 필드로 둔다.

---

## ADR-016 — 파티션 프루닝 강제 정책

**상태**: `ACCEPTED`

### 맥락

대상 DB는 일단위 대용량 데이터가 파티션으로 분할되어 있으며, **본 시스템이 관리하는 자산이 아니다.**
시간 범위 필터가 누락된 쿼리 하나가 운영 DB에 심각한 부하를 유발할 수 있다.

### 결정

**Query Planner는 파티션 키에 대한 범위 조건이 없는 쿼리를 실행 전에 거부한다.**

1. Domain Pack의 `partitions.yaml`에 테이블별 파티션 키(시간 컬럼)와 최대 조회 범위를 선언한다.
2. 조건 누락 시 `MISSING_TIME_RANGE` 에러와 함께 해당 테이블의 파티션 키·기본 기간을 힌트로 반환한다.
3. Agent 세션은 `active_period`를 유지하며, 기본 기간(예: 어제)을 항상 주입한다.
4. 선언된 최대 조회 범위를 초과하면 `TIME_RANGE_TOO_WIDE`로 거부한다.
5. 개발 단계에서 `EXPLAIN`으로 파티션 프루닝 적용 여부를 검증하는 테스트를 유지한다.

### v1 DB 취급 원칙 (금지사항)

QueryForge는 대상 DB에 대해 다음을 **수행하지 않는다**.

- DDL (CREATE / ALTER / DROP)
- 인덱스 생성·변경·힌트 강제
- 파티션 조작
- 통계 갱신 (ANALYZE TABLE 등)
- 임시 테이블 생성
- v1 Read Capability에서 쓰기 권한 계정 사용

v1/PoC에서 허용되는 것은 `SELECT`, `EXPLAIN`(읽기 전용), `information_schema` 조회뿐이다.
이는 현재 활성 Capability의 제한이며 QueryForge의 영구 Read-only 제품 정의가 아니다. Future controlled
Mutation은 ADR-028의 별도 경계를 따라 INSERT/UPDATE/DELETE만 확장할 수 있고, TRUNCATE와 DDL은 계속 금지한다.

### 메타데이터 수집 (Catalog Snapshot)

매 호출마다 DB를 조회하지 않는다. `information_schema`의
`TABLES` / `COLUMNS` / `STATISTICS` / `KEY_COLUMN_USAGE` / `PARTITIONS`를 사전 수집하여
로컬 카탈로그로 보관하고, fingerprint(해시)로 변경을 감지한다.
갱신은 명시적 CLI 명령(`queryforge catalog refresh`)으로만 수행한다.

---

## ADR-017 — 컨텍스트 토큰 예산

**상태**: `PROVISIONAL` — ADR-001 확정 후 수치 조정

### 맥락

A2 15.3GB 환경에서 실사용 컨텍스트 상한은 8K~16K다(ADR-001). 이는 "권장 사항"이 아니라
**하드 제약**이며, MCP Response 설계와 Agent Loop 설계를 직접 구속한다.

### 결정 (16K 기준 배분)

| 항목 | 상한 | 비고 |
|---|---|---|
| 시스템 프롬프트 + Tool 정의 | 2,000 | Phase 0는 v1 Read Tool 5개만 노출 |
| 스키마 컨텍스트 | 2,500 | 선택된 테이블만 |
| 대화 이력 (압축본) | 2,000 | 원문 누적 금지 |
| Dataset 메타 + preview | 1,500 | DataLens가 `preview_rows`로 요청 예산 관리 |
| Semantic 컨텍스트 | 1,000 | alias, metric 정의 |
| 작업 여유 + 생성 | 나머지 | |

### 구조적 제약 (설계에 반영)

1. `schema` tool은 **전체 스키마 반환을 구조적으로 금지**한다.
   `list_tables` → `describe_table` 2단계 탐색만 허용한다.
2. MCP Response의 `preview`는 요청 단위 `preview_rows`로 조절한다(생략 시 기본 5행). 실제 반환량은
   serialization 및 `mcp.max_response_bytes` 서킷브레이커에 의해 더 작아질 수 있다. DataLens는 자신의
   컨텍스트 예산에 맞춰 요청값을 정하며 전체 데이터는 `dataset_id`로만 참조한다.
3. 대화 이력은 원문 누적이 아니라 **구조화 요약**(의도, 사용된 dataset_id, 결과 요약)으로 압축한다.
4. **DataLens Phase 0 Agent의 Tool 호출 상한 기본값은 3회**다. 이는
   `DATALENS_AGENT_MAX_TOOL_CALLS`로 관리하는 Phase 0 정책이며 QueryForge의 영구 제약이 아니다.
   초과 시 사용자에게 명확화 질문을 반환한다.
5. DataLens Phase 0는 QueryForge v1 Read contract의 5개 Tool(`schema`, `relationship`, `query`,
   `transform`, `describe`)만 allowlist로 노출한다. 이는 현재 v1 동결 계약이며 영구 불변조건은 아니다.
   Tool 추가·변경에는 별도 호환성·보안 검토가 필요하다.

### 근거

에이전트 루프의 성공률은 스텝당 신뢰도의 곱으로 감쇠한다. 스텝당 95%라도 8스텝이면 약 66%다.
따라서 스텝 수를 줄이는 설계가 곧 정확도 설계다. transform이 여러 operation을 하나의 pipeline으로
받는 구조는 이 목적에 직접 기여한다.

---

### 메시지 문자 상한과 검증 사유 노출 (2026-10-15)

**사용자 메시지 1건의 상한은 16,384자다**(`app.py`의 `MESSAGE_MAX_CHARS`, 기존 8,192자).
위 토큰 배분표의 "작업 여유 + 생성" 칸을 문자 수로 환산한 값이다. 근거는 실측이다 —
gemma4:12b에 한국어·식별자 혼합 텍스트를 넣고 `prompt_eval_count`를 읽으면
**2.15자/토큰**으로 길이에 무관하게 일정하다(8,192자 → 3,826토큰, 18,000자 → 8,375토큰,
32,768자 → 15,227토큰). `ollama_num_ctx`가 16,384(ADR-036)이므로 16,384자는 약 7.6K
토큰을 쓰고, 시스템 프롬프트(ko 3,320자 ≈ 1.5K)·도구 정의·스키마·preview 20행·대화
이력·생성 예약(`num_predict` 2048)이 나머지를 나눈다.

**요청받은 32,768자는 채택하지 않았다.** 그 값은 혼자서 15.2K 토큰을 먹어 num_ctx의 93%를
차지한다. 검증은 통과하지만 ollama가 프롬프트를 **조용히 잘라** 모델에 넣는다 — 클라이언트가
증거를 잘라 보내던 문제가 400 없이 보이지 않는 곳으로 옮겨갈 뿐이고, 그쪽이 더 나쁘다.
상한을 더 올리려면 `DATALENS_OLLAMA_NUM_CTX`를 먼저 올려야 하며, 두 값은 같이 움직인다.

**검증 실패는 사유를 `details.fields`에 담는다.** `loc`·`msg`·`type`만 추리고 입력값은
담지 않는다(`errors(include_input=False)`) — 질문 본문이 에러 응답과 로그에 실리면 운영
데이터가 샌다. 그리고 `ValueError`(JSON 파싱 실패)와 `ValidationError`(필드 규격 위반)를
가른다. 전자는 `"Malformed JSON"` + `details: null`로, 파싱 위치도 노출하지 않는다.
한 덩이로 잡으면 고치는 방법이 전혀 다른 두 실패가 같은 문구로 나온다.

**왜 지금인가.** 상류(graphio-probe-rca)가 이 400의 원인을 찾느라 메시지 길이를 바꿔 가며
이분 탐색을 돌렸고, 매 시도마다 Ollama 추론이 실제로 돌아 수십 초씩 걸렸다. `details` 한 줄이면
끝날 일이었다. 검증 단계 거부는 추론 전에 일어나므로 이 응답을 채워도 비용은 0이다.

```
CTX-AC-1  상한 초과 요청은 400 DL_INVALID_REQUEST이고,
          details.fields[0]이 {field: "message", type: "string_too_long"}이며
          본문 내용은 응답 어디에도 없다
CTX-AC-2  깨진 JSON은 "Malformed JSON" + details: null로 필드 위반과 구분된다
CTX-AC-3  MESSAGE_MAX_CHARS와 ollama_num_ctx가 함께 움직이지 않으면 실패한다
          (CTX-AC-1~3: tests/i2/test_session_api.py)
```

**한계.** 상한은 사용자 메시지 1건만 센다. 대화 이력·스키마·preview가 함께 커지면 16,384자
이내여도 num_ctx를 넘길 수 있다. 막을 수는 없으므로 보이게 한다 — 아래 절.

### 조용한 프롬프트 절단을 사후 추적 가능하게 한다 (2026-10-15)

**절단은 막는 대상이 아니라 보이게 할 대상이다.** 상한을 아무리 잘 잡아도 대화 이력·스키마·
preview가 함께 커지면 num_ctx를 넘는 턴은 생긴다. 그때 ollama는 앞부분을 말없이 자르고
200으로 정상 응답한다 — 에러도, 경고도, 응답 필드도 없다. 드러나는 건 "확인할 수 없습니다"
라는 답뿐이라, **증거가 잘린 것과 데이터가 실제로 없는 것이 구분되지 않는다.** 상한 초과를
400으로 거부하는 것(위 절)은 검증 관문만 지킬 뿐, 관문을 통과한 뒤의 이 침묵은 못 막는다.

**이미 손에 있는 숫자만으로 역산한다. 추가 호출은 없다.** 세 값을 맞대면 충분하다 —
`prompt_eval_count`(ollama가 평소 응답에 실어 보내는 값, 지금까지 로그에만 찍고 버렸다),
`num_ctx`(우리 설정), 보낸 프롬프트 글자 수(우리가 만든 것). 상류에 토큰 수를 묻는 별도
엔드포인트는 쓰지 않는다 — ollama 0.40에 `/api/tokenize`가 없고, 있더라도 턴마다 왕복을
하나 더 다는 비용은 이 목적에 과하다.

| status | 판정 | 근거 |
|---|---|---|
| `truncated` | 프롬프트가 잘려 들어갔다 | `prompt_tokens >= num_ctx` — 창보다 큰 프롬프트는 평가될 수 없으므로 천장에 닿았다는 건 앞이 잘렸다는 뜻이다 |
| `tight` | 생성 도중 앞이 밀려난다 | `prompt_tokens + num_predict > num_ctx` |
| `ok` | 여유 있음 | 그 외 |
| `unknown` | 판정 불가 | 상류가 `prompt_eval_count`를 주지 않았다. **추측하지 않는다** |

**두 곳으로 동시에 내보낸다.** 서버 로그에는 `llm_context_pressure`를 WARNING으로 남긴다
(`ok`일 때는 남기지 않는다 — INFO 더미에 섞이면 사후에 못 찾는다). 클라이언트에는 턴
`metadata.context`로 싣는다. 로그만으로는 상류(graphio)가 자기 쪽에서 즉시 알 수 없고,
응답만으로는 운영자가 사후에 분포를 볼 수 없다. 두 경로가 같은 `request_id`로 엮인다.

**한 턴의 가장 압박이 심했던 호출을 들고 간다.** 한 턴은 도구 호출 수만큼 모델을 여러 번
부르고, 도구 결과가 쌓일수록 프롬프트가 커진다. 마지막 호출은 도리어 작을 수 있어, 마지막만
기록하면 중간에서 일어난 절단이 묻힌다. 평균도 같은 이유로 쓰지 않는다.

**본문은 싣지 않는다.** 로그·응답 모두 글자 수(`prompt_chars`)만 남긴다. 질문 본문이 로그에
들어가면 운영 데이터가 샌다 — 위 `details` 절과 같은 규칙이다.

```
CTX-AC-4  prompt_tokens가 num_ctx에 닿은 턴은 status="truncated"로 기록되고,
          llm_context_pressure가 WARNING으로 남으며, 본문은 어디에도 없다
CTX-AC-5  status가 ok면 WARNING을 남기지 않는다 (경고 피로 방지)
CTX-AC-6  한 턴의 여러 LLM 호출 중 prompt_tokens가 가장 큰 호출이 보고된다
CTX-AC-7  prompt_eval_count가 없으면 "unknown"이고, 숫자를 지어내지 않는다
CTX-AC-8  JSON·SSE 양쪽 전송에서 metadata.context가 동일하게 도달한다
          (CTX-AC-4~7: tests/i4/test_ollama_provider.py, tests/i5/test_bounded_agent.py
           CTX-AC-8: tests/i6/test_http_vertical_slice.py)
```

**사전 차단은 하지 않는다 (결정).** 이 판정은 사후 보고일 뿐 절단을 막지 않는다. 막으려면 보내기
전에 프롬프트를 토큰으로 재야 하고, 그러려면 모델별 토크나이저를 DataLens가 들고 있어야 한다 —
모델은 설정값(`DATALENS_OLLAMA_MODEL`)이고 배포마다 다르다. 상류에 물어볼 엔드포인트도 없다
(ollama 0.40에 `/api/tokenize` 없음). 그 값을 선험적으로 아는 길이 없으므로 **차단 대신 튜닝으로
간다**: 계측값이 쌓이면 그게 예산 조정의 근거다.

**그래서 `prompt_chars`를 `prompt_tokens`와 같은 줄에 남긴다.** 둘의 비가 곧 "이 배포에 걸린
모델의 문자/토큰 비"다. 2026-10-15 수동 실측 2.15자/토큰(gemma4:12b·한국어)이 이제 턴마다
자동으로 쌓이고, 모델을 바꾸면 며칠 운영으로 새 비율이 나온다. `MESSAGE_MAX_CHARS`와
`agent_preview_rows`를 조정할 때 이 분포를 본다.

**한계 (정직하게).** `prompt_eval_count`는 ollama가 **새로 평가한** 토큰만 센다. KV 캐시가
적중한 턴에서는 실제 프롬프트보다 작게 나올 수 있고, 그 경우 절단을 놓친다(거짓 음성). 반대 방향
— 멀쩡한 턴을 절단으로 오인하는 거짓 양성 — 은 구조상 나오지 않는다. 캐시는 수치를 줄이기만
하기 때문이다. **그러므로 `truncated`가 떴으면 실제로 잘린 것이고, 안 떴다고 안전하다고는
말할 수 없다.** 이 비대칭을 전제로 읽어야 한다.

---

## ADR-018 — 개발 수행 모델 및 검증 전략

**상태**: `ACCEPTED`

### 맥락

구현은 전량 코딩 에이전트(Claude / Codex)가 수행하고, 사람은 설계·감독·방향성 평가만 담당한다.
이 체제에서 병목은 코드 작성이 아니라 **검증**이다.

### 결정

**모든 기능은 "인수 기준(Acceptance Criteria) + 검증 테스트"와 한 쌍으로만 정의한다.**

```
TOOL-003 query / OP-012 group_by
  입력 스키마: schemas/query_spec.schema.json#/definitions/groupBy
  동작: ...
  인수 기준:
    AC-1  group_by 컬럼이 select에 없으면 INVALID_QUERY_SPEC 반환
    AC-2  파티션 키 필터 부재 시 MISSING_TIME_RANGE 반환
    AC-3  생성 SQL이 EXPLAIN에서 partition pruning 적용됨
  테스트: tests/query/test_group_by.py::{ac1,ac2,ac3}
```

- 감독자는 코드를 읽지 않고 **인수 기준과 테스트 통과 여부만으로** 진척을 판정한다.
- 코딩 에이전트에 대한 지시는 "AC-2 실패 중, 수정하라" 형태가 된다.
- 설계 문서는 읽기용 문서가 아니라 **실행 명세**로 작성한다.

### 기능 범위 원칙

기능 목록은 합의된 범위 안에서 포함하고 **구현 깊이를 단계화**한다. Raw SQL/Text-to-SQL은 이 원칙의
대상이 아니며 도입하지 않는다. 확장점은 안전 경계와 실제 채택 결정이 있는 기능에만 둔다.

### 근거

PoC 종료 후에도 사용할 제품이 목표이므로 인터페이스 축소는 부채가 된다.
반면 검증되지 않은 구현은 감독자 1인 체제에서 위험 부담이 크다. 인터페이스는 완비하고
구현은 순차 확장하는 방식이 두 요구를 동시에 만족한다.

---

## ADR-019 — 리포지토리 분리

**상태**: `ACCEPTED`

### 결정

QueryForge와 DataLens를 **물리적으로 분리된 리포지토리**로 관리한다.

```
workspace/QueryForge/     # 독립 semver, 독립 CI
workspace/DataLens/       # QueryForge MCP contract의 Consumer
```

- QueryForge와 DataLens는 별도 프로세스·별도 deployable이다. DataLens는 QueryForge의 versioned
  Streamable HTTP MCP contract에 의존하며 QueryForge Python package를 import하지 않는다.
- QueryForge의 공개 tool schema와 contract fixture는 DataLens의 mock/contract test 입력으로 재사용할 수
  있으나 runtime source dependency로 만들지 않는다.
- CI 검사: QueryForge 리포에서 도메인 용어 검출 시 빌드 실패 (ADR-009).

### 근거

단일 리포에서는 마감 압박 시 도메인 로직이 Core로 유입되는 것을 막을 방법이 없다.
1인 개발 체제에는 리뷰어가 없으므로 물리적 경계와 자동 검사가 유일한 방어선이다.
또한 독립 versioned image와 명시적 MCP contract는 폐쇄망에서도 두 제품을 독립 검증·교체할 수 있게 한다
(ADR-014).

---

## ADR-020 — Semantic Truth 경계 및 학습 정책

**상태**: `ACCEPTED` (재검토 PoC 종료 시)

### 맥락

`SEMANTIC_ARCHITECTURE.md`와 `WRENAI_DATALENS_ARCHITECTURE_REVIEW.md`는 Semantic Layer를
런타임에 자동 학습·자동 승격되는 시스템으로 확장할 것을 제안했다. 제안의 문제 인식 — alias를 사람이
계속 등록하는 구조는 확장되지 않는다 — 은 타당하다. 그러나 자동 학습에는 이 시스템 고유의 위험이 있다.

**의미 오류는 fail-closed로 잡히지 않는다.** 존재하지 않는 컬럼, 시간 범위 누락, 잘못된 JOIN은
Validator와 Planner가 거부한다(ADR-002, ADR-016). 그러나 `소통률 → attach_success_rate`라는
잘못된 지표 매핑은 **유효한 SQL과 유효한 Dataset과 그럴듯한 문장을 만든다.** 어떤 계층도 거부할 근거가
없으며, 사용자는 숫자만 보고 판별할 수 없다. 판별할 수 있었다면 이 시스템이 필요 없다.

제안된 confidence 메커니즘은 이 위험을 막지 못한다. "반복 사용에서 성공"을 증거로 삼는데, 의미 오류는
**항상** 에러 없이 실행되므로 이 신호는 정확성과 무상관이다. 결과적으로 **침묵이 긍정 증거로 계수되어**
틀린 매핑의 confidence가 상승한다. 또한 12B급 로컬 모델의 self-reported confidence는 캘리브레이션이
나빠 0.72와 0.82 사이에 임계값을 걸 근거가 없다.

### 결정

**Semantic의 Source of Truth는 Domain Pack이다. 런타임 학습물은 Truth가 될 수 없다.**

1. **상태는 두 가지뿐이다.**

   | 상태 | 출처 | 사용 |
   |---|---|---|
   | `declared` | Domain Pack (사람이 작성·리뷰·커밋) | Query 생성에 직접 사용 |
   | `candidate` | 추론·대화·프로파일링 | **공개 없이 사용 금지.** 승격은 사람 승인으로만 |

   `DISCOVERED / VERIFIED / TRUSTED` 같은 다단계 lifecycle과 confidence decay는 도입하지 않는다.

2. **해석 공개 의무.** Pack에 선언되지 않은 용어를 해석했다면 최종 응답에 반드시 명시한다.
   예: "'소통률'을 성공률(SUCCESS_CNT / ATTEMPT_CNT)로 해석했습니다."
   이것 없이는 사용자가 부정 신호를 낼 경로 자체가 없으므로, 어떤 학습 메커니즘도 원리적으로 작동하지 않는다.

3. **침묵은 증거가 아니다.** `usage_count`, 무이의, 실행 성공은 confidence에 기여하지 않는다.
   **명시적 사용자 확인·교정만** 증거로 인정한다.

4. **자동 승격 금지.** `candidate` → `declared` 승격은 Domain Pack diff에 대한 사람 승인으로만 이루어진다.

5. **기본 격리 범위는 세션이다.** 확인된 매핑도 우선 `session_aliases`(FR-005)에 들어가며,
   다른 세션·사용자에게 자동 전파되지 않는다. Scope는 `pack` / `session` 2단계만 둔다.

6. **미해소 용어는 추측하지 않고 되묻는다.** Semantic Provider가 용어를 해소하지 못하면
   후보를 제시하고 명확화를 요청한다(UC-010, FR-016). 확인된 답은 `session_aliases`에 즉시 반영하고
   Candidate Store에 기록한다.

이 6개가 결합된 흐름을 **Clarify-Confirm-Log 루프**라 부른다.

```
미해소 용어 → 후보 제시(did_you_mean) → 사용자 확인
                                          ├→ session_aliases (즉시 반영)
                                          └→ Candidate Store (Pack diff 후보)
```

### 근거

이 루프는 추론된 매핑이 아니라 **사용자가 확정한 매핑**을 얻는다. 신규 컴포넌트가 0개이고
(`did_you_mean`·`session_aliases`·Candidate Store는 이미 설계에 존재한다), 추가 LLM 호출이 없으며,
컨텍스트 증가가 후보 목록 수준이다. P-4(결정적으로 확정 가능한 것을 LLM에 맡기지 않는다)와
P-6(fail-closed)에 정합한다.

비용도 결정 근거다. 제안된 자동 학습 구조는 confidence 정책·승격 기준·충돌 해소·scope 정책 등
**착수 전 결정해야 할 항목을 10건 이상 만든다.** 본 결정은 그중 대부분을 소멸시킨다.

또한 ADR-018의 검증 체제와 관련이 있다. `confidence 0.95 초과 시 승격`은 테스트할 수 있지만
**승격된 의미가 옳은지는 검증할 오라클이 없다.** 감독자 1인 체제에서 "테스트는 통과하는데 조용히 틀려가는"
기능은 가장 위험한 종류다.

### 대가

첫 만남에서 명확화 1턴을 소비한다. 이는 UC-010에 이미 정의된 정상 동작이며, 두 번째부터는
`session_aliases`로 0턴이다.

### 재검토

PoC 종료 시. Interaction Log(ADR-024)로 수집된 실제 표현 분포를 근거로,
자동 해소 비율을 높일 필요가 있는지 판단한다.

---

## ADR-021 — 표기 정규화 (Surface Form Normalization)

**상태**: `ACCEPTED`

### 맥락

제안 문서는 범용 유의어 사전(General Lexicon)을 도입해 표현 다양성을 흡수하자고 제안했다.
조달처로 "공개 사전, 동의어 데이터, WordNet 계열의 ETL"이 명시되었다.

이는 세 가지 문제가 있다. 첫째, 한국어 WordNet 계열은 연구 목적 조건이 붙는 경우가 있어
**상용 납품 전 법무 검토가 필요**하다. ADR-001이 Gemma 4를 택한 이유가 정확히 그 리스크의 회피였다.
둘째, 실제 문제 표현(`소통률`, `개통률`, `호성공률`)은 업계 은어이며 **어떤 범용 사전에도 없다.**
셋째, 사전이 실제로 효과를 내는 구간은 사전이 필요 없다.

제안 문서가 든 예시를 분류해 보면 드러난다.

```
성공 / 성공하다 / 성공한 / 성공됨   → 활용형. 형태 정규화로 처리
비율 / 율 / 백분율 / 퍼센트          → 표기·접미사 변형. 정규화로 처리
원인 / 이유 / 사유 / 요인            → 진짜 유의어. 그러나 지표명에 거의 쓰이지 않음
```

### 결정

**범용 유의어 사전을 도입하지 않는다. 결정적 표기 정규화기를 도입한다.**

ADR-015의 NFKC 정규화 요구를 확장하여 다음 규칙 집합을 로케일별로 정의한다.

| 단계 | 규칙 | 예 |
|---|---|---|
| 1 | NFKC 정규화, 대소문자 통일 (ADR-015 기존) | 전각/반각 통일 |
| 2 | 공백·구두점 제거 | `성공 률` → `성공률` |
| 3 | 비율 접미사 정규화 | `률\|율\|비율\|백분율\|퍼센트\|%` → `:RATE` |
| 4 | 개수 접미사 정규화 | `수\|건수\|개수\|카운트` → `:COUNT` |
| 5 | 조사·한정 접미사 제거 | `별\|의\|를\|은\|는\|당` |

결과적으로 `성공률 / 성공율 / 성공 비율 / 성공퍼센트`가 전부 `성공:RATE`로 수렴한다.
**Domain Pack에는 정식 명칭 하나만 등록한다.**

- 규칙은 코드가 아니라 `locales/<CC>.yaml`에 선언한다(ADR-015의 로케일 분리 원칙).
- 정규화는 Semantic 조회 이전에 적용하며, 원문은 보존한다(Interaction Log 기록용).
- 정규화로 해소되지 않으면 ADR-020의 Clarify-Confirm-Log 루프로 넘어간다.

### 근거

Alias 폭발 문제의 상당 부분이 유의어가 아니라 **표기 변형**이다. 결정적 규칙은 사전보다 정확하고,
디버깅 가능하고, 폐쇄망 반입물이 늘지 않고, 라이선스 문제가 없고, AC 작성이 자명하다
(입력 → 기대 정규형 테이블 테스트). 구현 규모는 규칙 테이블 + 함수 수십 줄이다.

### 재검토

PoC 종료 시. Interaction Log에서 정규화 후에도 미해소된 표현의 비율을 측정한다.

---

## ADR-022 — 식별자 컬럼 집계 안전 규칙

**상태**: `ACCEPTED`

### 맥락

`NODE_ID`, `EQUIP_ID`, `MTSO_ID` 등은 숫자형이거나 숫자 문자열이지만 합산 대상이 아니다.
`SUM(NODE_ID)`는 구문상 유효하고 실행되며 **의미 없는 숫자를 반환한다.** ADR-020에서 지적한
"조용한 오류"의 전형이다.

### 결정

**QueryForge Validation에 결정적 규칙으로 둔다.** LLM에 대한 힌트로 처리하지 않는다.

1. 식별자 성격 컬럼에 `SUM` / `AVG` / `STDDEV` / `VARIANCE` / `MEDIAN` / `QUANTILE`을 적용하면
   `INVALID_AGGREGATION`으로 거부한다.
2. 허용 집계는 `COUNT`, `COUNT DISTINCT`, `MIN`, `MAX`이다.
3. 오류 응답에 허용 집계 목록을 힌트로 동봉하여 Agent 자가 교정 경로(SAD 17.2)를 탄다.
4. 식별자 판정 근거:

   ```
   PK ∪ FK ∪ relationship key ∪ 명명 패턴(*_ID, *_KEY, *_CODE, *_NO)
   ```

5. Domain Pack에서 컬럼 단위 예외를 선언할 수 있다(오탐 대비).

### 근거

이 규칙은 **도메인 지식이 아니라 구조 지식**이므로 N-1 및 ADR-009의 도메인 용어 금지에 저촉되지 않는다.
QueryForge의 domain-neutral 원칙과 양립한다. PK/FK는 Catalog Snapshot에서 이미 수집하므로
추가 데이터 수집이 없다(ADR-016). 파티션 프루닝 강제와 동일한 성격의 안전 규칙이며 같은 위치에 놓는 것이 일관적이다.

무엇보다 **결정적**이므로 P-4에, **fail-closed**이므로 P-6에 정합하고, AC 작성이 자명하다.

---

## ADR-023 — Schema Profiling 수집 정책

**상태**: `ACCEPTED`

### 맥락

Catalog Snapshot에 distinct count, sample values, cardinality 등 프로파일 정보를 추가하면
컬럼의 역할(categorical dimension / metric / identifier) 추론에 도움이 된다. 제안 문서가 이를 요청했다.

그러나 제안 문서는 **수집 방법을 언급하지 않았다.** 대상 테이블은 일단위 대용량 파티션 테이블이며
외부 자산이다. `SELECT COUNT(DISTINCT category_code) FROM partitioned_fact`를 무심코 실행하면
운영 DB 풀스캔이며 N-8 위반이자 NFR-010(프루닝 미적용 쿼리 0건) 즉시 실패다.

### 결정

프로파일 정보를 Catalog Snapshot에 추가하되 **수집 경로를 다음으로 제한한다.**

1. **`information_schema` 우선.** `STATISTICS.CARDINALITY`로 충족되는 항목은 추가 쿼리를 발생시키지
   않는다. 근사값이지만 "categorical 후보인가" 판단에는 충분하다.
2. **실데이터 접근이 필요한 항목은 단일 파티션 한정 + `LIMIT` 강제.** 전체 스캔을 금지한다.
3. **런타임 수집 금지.** `queryforge catalog refresh --profile` CLI에서만 수행한다
   (ADR-016의 명시적 갱신 원칙, N-14와 정합).
4. `MAX_EXECUTION_TIME`을 동일하게 적용한다.
5. 수집 결과는 `declared`가 아니라 **`candidate` 근거 자료**다(ADR-020). 프로파일링 결과가
   곧바로 Semantic Truth가 되지 않는다.

### 근거

프로파일 정보의 가치는 인정하되, 그것을 얻는 과정이 PoC 성공 판정 기준(프루닝 미적용 쿼리 0건)을
위반해서는 안 된다. 대상 DB는 본 시스템이 관리하지 않는 외부 자산이라는 원칙(P-8)이 프로파일링에도 적용된다.

---

## ADR-024 — Interaction Log 및 Query 기록 정책

**상태**: `ACCEPTED`

### 맥락

제안 문서는 NL ↔ QuerySpec 쌍을 Vector Memory에 저장하고 유사 질의를 검색하자고 했다.
검색 부분은 PoC에서 가치가 없다 — 저장된 이력이 0건이기 때문이다.

그러나 **저장 부분은 PoC에서 가장 가치가 높은 항목 중 하나다.** ADR-018은 이 프로젝트의 병목이
검증이라고 선언하고, NFR-007/008은 golden set 정답률로 판정된다. 그런데 golden set은 1인이 손으로 만든다.

또한 제안 문서의 핵심 통찰 — **SQL이 아니라 QuerySpec을 기록해야 한다** — 은 타당하다.
QuerySpec은 DBMS·dialect·물리 스키마에 종속되지 않으므로 장기 재사용성이 SQL보다 높다.

### 결정

성공·실패한 상호작용을 **JSONL 구조화 로그로 기록한다. 인덱싱·검색은 구현하지 않는다.**

```jsonl
{"ts":"...","session_id":"...","locale":"ko",
 "utterance":"서비스별 성공률 보여줘",
 "utterance_normalized":"SERVICE:RATE...",
 "resolution":[{"term":"성공률","concept":"success_rate","source":"pack","status":"declared"}],
 "intent":"new_query","spec":{...QuerySpec...},"tool":"query",
 "outcome":"ok","rows":42,"steps":2,"latency_ms":8300,"error_code":null}
```

**기록 정책:**

- 발화 원문, 정규화형, 해소 결과, QuerySpec, 실행 결과 메타를 기록한다.
- **행 데이터 값은 기록하지 않는다**(NFR-011). 필터 리터럴은 마스킹 정책을 적용한다.
- 보존 기간은 설정값으로 두고 기본 90일. 세션 종료와 무관하게 유지된다(Session Store와 별개).
- 폐쇄망 내 로컬 파일에만 기록한다.

**활용:**

| 용도 | 설명 |
|---|---|
| Golden set 확장 | 실사용 발화를 GQ- 항목으로 승격. 손으로 지어내지 않는다 |
| 표현 분포 관측 | alias 폭발 문제의 실재성을 데이터로 판정 (ADR-020 재검토 근거) |
| 회귀 탐지 | 동일 발화의 QuerySpec 변화 감지 |
| NFR 실측 | steps, latency가 그대로 지표 |
| 미래 검색 학습 데이터 | 나중에 벡터화할 때 이미 데이터가 존재 |

### 근거

비용이 사실상 0이다. SAD 20(감사)과 21.3(관측)이 이미 Tool Call 로그와 실행 SQL 기록을 요구하므로,
`resolution`과 `spec` 필드를 추가하는 정도다.

순서에도 근거가 있다. **데이터는 소급 생성이 불가능하지만 인덱스는 언제든 소급 생성이 가능하다.**
따라서 저장을 먼저 하고 검색을 나중에 붙이는 것이 옳다.

### 재검토

PoC 종료 시. 축적된 이력의 양과 패러프레이즈 빈도를 근거로 검색 계층 도입 여부를 ADR-010 개정에서 판단한다.

---

## ADR-025 — 외부 오픈소스 참조 및 라이선스 경계

**상태**: `ACCEPTED`

### 맥락

`SEMANTIC_ARCHITECTURE.md` §17·§26은 WrenAI(Canner)의 구체적 파일 목록을 구현 참고 대상으로 제시한다
(`store.py`, `schema_indexer.py`, `embeddings.py`, `seed_queries.py` 등). 아이디어 참조로는 타당하다.

그러나 WrenAI는 **혼합 라이선스** 구조다. 저장소는 역사적으로 AGPL-3.0이었고 이후 core/SDK/skills가
Apache-2.0으로 정리되었으나 일부 모듈에 AGPL-3.0이 유보되어 있다는 설명이 있다.
DataLens는 고객사 납품 상용 제품이 목표이므로(SAD 1.3), AGPL-3.0 코드가 유입되면
네트워크 서비스 제공 시 소스 공개 의무가 발생할 수 있다. **ADR-001이 회피한 것과 같은 종류의 리스크다.**

### 결정

1. **설계 참고는 허용, 코드 파생은 라이선스 확인 전 금지.**
   동작 원리·자료구조·처리 순서를 이해하고 자체 구현하는 것은 허용한다.
   소스를 복사·이식·번역하거나 구조를 그대로 옮기는 것은 금지한다.
2. **파일 단위 확인 의무.** 저장소 루트 `LICENSE`만 보고 판단하지 않는다.
   참조 대상 파일 각각의 라이선스 헤더를 개별 확인하고 결과를 기록한다.
3. **코딩 에이전트 지시문에 명시한다.** 에이전트는 참고 코드를 그대로 옮겨 쓰는 경향이 있다.
   ADR-009·ADR-019가 전제하듯 1인 체제에는 리뷰어가 없으므로, 지시문에 명시하는 것이 방어선이다.
4. 이 정책은 WrenAI에 한정되지 않고 **모든 외부 오픈소스 참조에 적용**한다.
   특히 언어 자원(WordNet 계열 등)에도 동일하게 적용한다(ADR-021).

### 근거

납품 단계에서 발견되는 라이선스 문제는 되돌리는 비용이 가장 비싸다. ADR-001이 모델 선정에서
같은 판단을 이미 내렸으므로, 코드와 데이터에 대해서도 동일한 기준을 적용하는 것이 일관적이다.

---

## ADR-026 — 평가 재현성 (Semantic Pinning)

**상태**: `ACCEPTED`

### 맥락

ADR-018은 감독자가 **인수 기준과 테스트 통과 여부만으로** 진척을 판정한다고 규정한다.
그런데 Semantic이 런타임에 변화하면 동일한 golden question이 시점에 따라 다른 QuerySpec을 만든다.
어제 통과한 GQ-041이 오늘 실패하는데 코드는 그대로인 상황이 발생하면 이 체제는 성립하지 않는다.

### 결정

1. **평가 실행은 Semantic 버전을 핀으로 고정한다.** golden set 실행 시 사용한 Domain Pack 버전과
   Pack fingerprint를 결과에 함께 기록한다.
2. **`session_aliases`와 Candidate Store는 평가 경로에서 비활성화한다.** 평가는 `declared` Semantic만 사용한다.
3. 평가 결과 리포트에 `pack_version`, `pack_fingerprint`, `catalog_fingerprint`를 포함한다.

### 근거

ADR-020이 자동 승격을 금지하므로 드리프트 위험은 이미 낮다. 그러나 세션 학습(FR-005)과
향후 Candidate 승격은 여전히 Semantic을 변화시키므로, 평가 경로의 격리를 명시적으로 못박아 둔다.
비용이 거의 없고, 나중에 넣으면 이미 축적된 평가 이력의 신뢰성을 소급 판단할 수 없다.

---

## ADR-027 — Relationship 선언 스키마

**상태**: `ACCEPTED` — 세부 필드는 S1에서 확정

### 맥락

ADR-002는 JOIN을 relationship id 참조로만 허용하고, ADR-009는 FK 부재 시 `relationships.yaml`을
"선택 사항이 아니라 PoC 필수 산출물"로 규정한다. 그러나 **그 파일의 스키마가 어느 문서에도 정의되어
있지 않았다.**

복합 키 fixture 분석 결과, 관계가 단일 컬럼 조인으로 표현되지 않을 수 있음이 확인되었다.

```text
partitioned_fact.source_kind + source_id  ↔  dimension_entity.target_kind + target_id
```

단일 컬럼 조인만 지원하도록 구현되면 UC-003(관계 확장 조회)이 복합 키 관계에서 동작하지 않으며,
이는 PoC 성공 판정 기준 1번의 실패를 의미한다.

### 결정

`relationships.yaml` 스키마는 최소한 다음을 표현할 수 있어야 한다.

| # | 요구 | 근거 |
|---|---|---|
| R-1 | **복합 키** — 2개 이상 컬럼 쌍을 하나의 relationship id로 선언 | 복합 관계 fixture |
| R-2 | **관계 상태** — `confirmed / structural / partial / unresolved / deferred` | 동 §2. 사람이 선언·검증한 값이며 자동 산출값이 아니다 |
| R-3 | **비활성 관계** — 선언은 하되 Query Plan에 자동 삽입되지 않는 상태 | 동 §14.1 규칙 5 (CEI) |
| R-4 | **대칭 endpoint 탐색** — 동일 논리 관계가 `NODE1` 또는 `NODE2` 어느 쪽에도 성립 | 동 §9.3 |
| R-5 | **조건부 Join** — endpoint type이 특정 값 집합일 때만 Join 허용 | 동 §9.4 (VLAN endpoint를 Master에 Join 금지) |
| R-6 | **문맥 전파 관계** — JOIN이 아니라 필터 문맥을 후속 Query에 전달하는 관계 유형 | 동 §7.1, §14.3 (중복 집계 방지) |
| R-7 | **출처** — `fk` / `declared` (ADR-009 기존 요구) | ADR-009 |

**R-6은 특히 중요하다.** KPI Fact와 Cause/Link Detail은 1:1 FK 관계가 아니며, 무조건 JOIN하면
1:N 확장으로 Metric이 중복된다. 따라서 `relationship` tool(TOOL-002)은 **"JOIN 가능한 관계"와
"문맥을 전달할 관계"를 구분해서 반환**해야 하며, Agent는 후자에 대해 JOIN이 아니라 후속 Query를 생성한다.

`status`가 `confirmed`가 아닌 관계를 사용할 때는 그 사실을 응답에 표시한다(ADR-020의 해석 공개 원칙과 동일 취지).

### 근거

R-2는 ADR-020이 기각한 "자동 confidence"와 성격이 다르다. **사람이 실데이터로 검증하고 근거와 함께
선언한 상태**이며, 관계 fixture와 계약 테스트로 검증된다. 검증 가능하고 감사 가능하다.

R-6이 없으면 대표 시나리오의 Cause drill-down에서 Metric 중복이 발생하는데, 이는 조용한 오류이므로
사후 발견이 어렵다. 구조로 막는 것이 옳다.

### 재검토

S1에서 실제 YAML 스키마와 TOOL-002 응답 스키마를 확정한다. Tool Schema 동결(S0) 이후이므로
**TOOL-002의 응답 필드 추가가 필요한지 S0 내에 판단해야 한다.**

---

## 개정된 결정 (2026-08-10)

기존 ADR의 본문은 보존하고, 재검토 결과를 아래에 개정 절로 덧붙인다.
**충돌 시 개정 절이 우선한다.**

---

### ADR-009 개정 — Semantic Source of Truth 재확인

**대상**: ADR-009 (Semantic Store 형식 및 Domain Pack) · **상태**: `ACCEPTED` 유지

#### 재검토 배경

`SEMANTIC_ARCHITECTURE.md` §15가 다음을 제안했다.

> Semantic Source of Truth는 Catalog가 담당한다. `semantic.yaml`은 교환/배포/백업 포맷으로 사용한다.

#### 판정: **기각. ADR-009의 결정을 유지한다.**

Domain Pack의 가치는 내용이 아니라 **형식**에 있다. 런타임 가변 저장소로 옮기면 다음이 소실된다.

| Domain Pack 속성 | Catalog(런타임 상태)로 이전 시 |
|---|---|
| Git 버전 관리 · diff 리뷰 | 소실 |
| **CI 도메인 용어 검사** | **소실 — ADR-009/019가 명시한 유일한 방어선** |
| 폐쇄망 반입 산출물 (ADR-014 #3) | 백업·마이그레이션 대상으로 전환 |
| "다음 고객사엔 팩만 새로 작성" (FR-043) | 붕괴 |
| 롤백 | 소실 |

추가로, 제안은 Catalog를 Source of Truth로 삼으면서 **충돌 해소 규칙은 후순위로 연기**한다.
진실의 원천을 지정하면서 충돌 semantics를 나중에 정하겠다는 것은 순서가 뒤집힌 것이다.

실무적 이유도 있다. 제안된 Semantic Catalog는 테이블 7종을 두며 그중 `semantic_feedback` 등은
런타임 쓰기가 발생한다. 즉 **배포 구성요소가 하나 늘어난다.** ADR-008이 "외부 저장소는 폐쇄망 배포
구성요소를 늘린다"는 이유로 회피한 것과 같은 문제이며, 운영 인력이 없는 고객사 환경에서 백업·복구·
마이그레이션 대상이 늘어나는 것은 실질적 리스크다.

#### 유지되는 구조

```
Domain Pack (Git, Source of Truth)
      │ 로드
      ▼
Semantic Index (파생, 재생성 가능, 인메모리 — 신규 저장소 아님)
      ▲
      │ 승인된 diff
Candidate Store (학습 후보, Query 생성에 사용하지 않음)
      ▲
      │ 확인된 매핑만
Clarify-Confirm-Log 루프 (ADR-020)
```

Semantic Catalog라는 명칭을 사용할 경우 **Domain Pack에서 파생되는 인메모리 인덱스**를 의미하며,
독립된 영속 저장소를 의미하지 않는다.

#### 함께 갱신되는 사항

- `semantic.yaml`의 대규모 alias 나열은 ADR-021(표기 정규화)로 상당 부분 불필요해진다.
  Pack에는 **정식 명칭과 필요한 최소 alias만** 등록한다.
- `semantic.yaml`에 `enrich-context` 계열 필드를 추가 검토한다:
  enum 의미, 단위, NULL 의미, magic value, soft delete 규칙, timezone, cross-system identifier.
  이는 **스키마만으로 알 수 없고 사람이 아는 정보**이므로 Pack에 두는 것이 옳다.
- `relationships.yaml` 스키마는 ADR-027을 따른다.

---

### ADR-010 개정 — Vector / RAG 결정의 분할

**대상**: ADR-010 (Vector DB / RAG) · **상태**: `DEFERRED` 유지, 결정을 3개로 분할

#### 재검토 배경

제안 문서는 Schema Memory / Query Memory / Vector Retrieval을 PoC에 도입할 것을 제안했다
(`SEMANTIC_ARCHITECTURE.md` §32는 "PoC에서 최소한 Phase 1~3"을 명시).

또한 ADR-010이 "Vector DB / RAG"를 **하나의 결정으로 묶어 둔 것**은 부분 도입 논의를 불가능하게
만든다는 지적이 있었다. 이 지적은 타당하다.

#### 판정: **`DEFERRED` 유지. 단, 결정을 3개로 분할한다.**

| 분할 결정 | 상태 | 재평가 게이트 |
|---|---|---|
| **ADR-010a — Schema Retrieval (벡터 스키마 검색)** | `DEFERRED` (PoC 도입 검토 대상 아님) | 대상 테이블 수가 수백 규모로 증가할 때 |
| **ADR-010b — Query Memory Retrieval (유사 질의 검색)** | `DEFERRED` | Interaction Log(ADR-024) 3~6개월 축적 후, 패러프레이즈 빈도 실측 |
| **ADR-010c — 문서 RAG (운영 매뉴얼·KPI 설명)** | `DEFERRED` | 기존 계획대로 PoC 이후 (SAD 24 우선순위 3) |

#### ADR-010a를 PoC에서 제외하는 근거 (신규)

초기 검증 범위의 소규모 schema profile 메타데이터는 ADR-017의 스키마 컨텍스트 예산
2,500 토큰 안에 충분히 들어간다.
**벡터 검색으로 후보를 좁힐 대상 자체가 없다.** 액션 아이템 #4(테이블 수)는 이로써 해소된다.

부수적 근거로, 컬럼명은 `SUCCESS_CNT` 같은 **식별자이지 산문이 아니므로** 임베딩이 잘 다루는 입력이
아니다. 명칭 매칭에는 정규화(ADR-021) + 역색인이 더 정확하고 디버깅이 쉽다.

#### ADR-010b를 PoC에서 제외하는 근거

PoC 종료 시점에 축적된 질의 이력이 사실상 0건이므로 검색 대상이 없다. 구현 비용만 발생하고 효용이 없다.
**대신 기록은 ADR-024로 PoC에서 수행한다.**

#### 공통 근거 — 컨텍스트 및 지연 예산

제안된 Semantic Retrieval Pipeline을 ADR-017 예산에 대입하면 Semantic 컨텍스트 배분(1,000 토큰)을
초과한다. Query Memory 상위 3건만으로 항목당 150~300 토큰씩 450~900 토큰을 소비하며,
General Lexicon 후보와 Catalog 정의를 더하면 850~1,650 토큰이 된다.

ADR-001의 대안(B)인 26B/8K가 확정되면 예산이 약 절반이 되므로 **구조적으로 실행 불가능**하다.

지연도 문제다. 제안 파이프라인은 Spec 생성 이전에 독립적인 LLM Resolution 호출을 추가하여
턴당 LLM 호출이 3회에서 4회로 늘어난다. A2 환경에서 약 33% 지연 증가이며 NFR-001(P50 30초)을 위협한다.

#### 유지되는 사항

- `SemanticProvider` 인터페이스와 4개 시그니처(`resolve_term` / `find_entity` / `find_metric` /
  `find_relationship`)를 **동결 유지**한다. S0 exit criterion인 Tool Schema 동결과 일관된다.
- 확장은 인터페이스 추가가 아니라 **반환 타입에 `source`와 `status` 필드를 추가**하는 방식으로 한다
  (ADR-020의 `declared` / `candidate` 구분). `get_relationship_candidate()` 같은 신규 시그니처는
  미검증 관계를 fail-closed 경로에 노출하므로 두지 않는다.
- 임베딩 도입 시 반입 산출물(ADR-014)에 모델 가중치가 추가되고 NFR-012(설치 2시간)에 영향이 있다는 점을
  재평가 시 비용에 포함한다.

#### 원칙 추가 — Vector Retrieval은 Truth가 아니다

향후 어떤 형태로든 벡터 검색을 도입할 경우 다음을 지킨다. P-6의 확장이다.

```
Vector Similarity → Candidate → 구조화 검증 → QuerySpec → QueryForge Validation
```

벡터 검색 결과는 "어디를 찾아볼 것인가"를 정하는 보조 수단이며,
"실제 스키마·관계가 무엇인가"는 TOOL-001 / TOOL-002로 확인한다.

---

## ADR-028 — 제품 경계, Capability 분리 및 실행 품질 기준

**상태**: `ACCEPTED` (v1 Read), Future Mutation 상세 계약은 `DEFERRED`

### 맥락

QueryForge는 DataLens PoC의 내부 부속이 아니라 독립 설치해 Claude, GPT 등 표준 MCP Client에서도
실사용하는 제품성 범용 MySQL Data MCP Server다. 따라서 transport 연결 상태나 특정 Client의 Agent
구현을 신뢰 경계로 삼을 수 없으며, pool·lifecycle·type mapping·serialization·concurrency·security는
PoC 부가 기능이 아니라 Core 품질이다.

기존 `QuerySpec → Planner → SQL Generator → sqlglot AST Validator → Adapter → Dataset → Polars`,
Catalog Snapshot, Dataset model은 유지한다.

### 결정

1. **Capability 분리**: v1/PoC의 활성 Capability는 Read뿐이다. 영구 Read-only 전제는 제거한다.
   Future controlled Mutation은 INSERT/UPDATE/DELETE만 허용 가능하며 TRUNCATE와 DDL은 제외한다.
2. **Mutation 계약 유보**: Future 흐름은 `Preview → Approval → Revalidation → Execute`를 QueryForge가
   보장한다. 그러나 MutationSpec JSON Schema, MutationPlan 상세 필드, `mutate` 등 Tool 이름은 확정하지 않는다.
3. **실행 경계**: Read와 Future Mutation은 Executor/Adapter, DB credential, Policy, transaction,
   retry classification을 별도로 구성할 수 있어야 한다. Read allowlist를 완화해 Mutation을 수용하지 않는다.
4. **Session 분리**: MCP transport session은 protocol 계층에 한정한다. Dataset과 future MutationPlan은 MCP 연결이 아니라
   명시적 QueryForge Application Session이 소유한다.
5. **Policy Enforcement**: 인증과 별개로 Capability, schema/table/column, partition, row/value/response size,
   approval을 검증하며 Planning 전과 실행 직전에 fail-closed로 적용한다.
6. **데이터 경계**: MySQL driver value → QueryForge logical type → Polars dtype → MCP JSON 변환 책임을
   명시한다. text/binary/JSON 개별 값과 전체 response에 byte/depth 상한을 둔다.
7. **DB lifecycle**: Read는 명시적 read-only transaction에서 실행한다. pool 반환 전 rollback/cursor/session
   reset을 수행하고 실패 연결은 폐기한다. retry는 실행 전 일시 오류와 실행 후 불명확 오류를 분류하며,
   timeout/cancel 및 결과 불명확 실행은 자동 재시도하지 않는다. 종료 시 stop-accept → drain → cancel → close.
8. **결과·관계 정합성**: 외부 limit N은 내부 `limit+1`로 초과를 탐지한다. 복합 FK는 한 관계로 보존하고
   incoming/outgoing 방향과 cardinality를 Catalog/Relationship 계약에 포함한다.
9. **Tool 정책**: 현재 5 Tool은 v1에서 유지하되 영구 불변조건으로 두지 않는다. 신규 Tool은 ADR 변경과
   semver/Client/security 영향 검토를 요한다.
10. **검증**: concurrent MCP, security, property, 실제 MySQL lifecycle/graceful-shutdown 시험을 CI 필수축으로 둔다.

### 영향

- DataLens 전용 가정이 제거되어 Client별 특수 처리 없이 동일 Application/Policy 경계를 사용한다.
- v1 외부 Tool 계약과 Read 실행 흐름은 유지된다.
- Future Mutation은 확장 가능하지만 상세 ADR 전에는 config나 숨은 endpoint로 활성화할 수 없다.
- Adapter, 설정, 오류 모델, 테스트 fixture에 type mapping·reset·retry·size-limit 계약이 추가된다.

---

## ADR-029~032 — 2026-08-21 통합 결정

**상태**: `ACCEPTED`

### ADR-029 — Dataset 수명과 Application Session

QueryForge Application Session은 내부 `session_id` 기반 접근 namespace다. MCP Transport Session 및
DataLens Application Session과 독립되고 타 session 접근은 존재 여부를 감춰 거부한다. Phase 0에서는
두 Application Session을 DataLens 내부에서 1:1 mapping하되 외부에는 DataLens Session ID만 노출한다.
Dataset retention은 TTL·last-access·lineage·disk-pressure 정책으로 결정하며 release는 cleanup hint다.
즉 **session-scoped access + store-managed lifecycle**이다.

### ADR-030 — MySQL Type Mapping과 Preview Serialization

`MySQLTypeMapper`(driver value → internal logical type)와 `MCPSerializer`(internal value → MCP JSON)를 분리한다. signedness, DECIMAL precision/scale, BIT/BOOLEAN, text/binary, date/time/timestamp, YEAR, ENUM/SET, JSON, NULL, zero-date를 명시적으로 매핑한다. Preview는 text/binary/JSON/value/row/column/response 한도를 적용하며 절단·생략은 machine-readable `warnings[]`로 공개한다. 원본 Dataset은 변경하지 않는다.

### ADR-031 — DB Capability Detection과 Graceful Shutdown

설치/startup에서 MySQL version, read-only transaction, EXPLAIN, partition metadata, MAX_EXECUTION_TIME, charset/collation, information_schema access, server-side cursor/cancel을 탐지한다. 필수 capability 부재는 기동 실패, 선택 capability 부재는 degraded 상태다. lazy DB startup은 도입하지 않는다. 종료는 stop-accept → drain(deadline) → cancel → cursor/transaction 정리 → Dataset publish 완료/abort → SQLite checkpoint/close → pool close 순서다.

### ADR-032 — Retry와 Query Cost Guard

자동 retry는 SELECT 계열의 분류 가능한 transient error에만 제한적으로 적용한다. timeout/cancel, 결과 수신 시작 후 오류, 결과 불명확 실행은 재시도하지 않으며 mutation 자동 retry는 금지한다.

Cost Guard는 hard safety와 advisory cost를 분리한다. 파티션 키 누락·허용 범위/명시적 hard limit 위반은 `BLOCKED`다. full scan, filesort, 큰 estimated rows 자체는 자동 차단하지 않는다. EXPLAIN/catalog statistics는 partition safety와 diagnostics에 사용한다. 설정 가능한 n rows 또는 n partitions threshold를 넘으면 `CONFIRMATION_REQUIRED`, 아니면 `NORMAL`이다. 확인은 query digest와 policy snapshot에 바인딩된 short-lived single-use token 방향으로 확장하며 상세 수치는 config에 둔다.

---

## ADR-017 개정 — MCP 응답 바이트 상한의 재정의

**대상**: ADR-017 (컨텍스트 토큰 예산) · **상태**: `PROVISIONAL` 유지, `mcp.max_response_bytes`/Preview 관련 결정만 정정

### 재검토 배경

Preview 상한을 요청 단위 파라미터(`preview_rows`)로 열고 HTTP bulk 경로(`/data/datasets/{id}/rows`)의
페이지 크기 상한을 완화하는 작업을 진행하면서, `mcp.max_response_bytes`(32,768)는 그대로 두었다.
이후 재검토에서, 이 값이 애초부터 **특정 소비자(DataLens가 구동하는 A2 15.3GB 로컬 모델, 8K~16K 컨텍스트)의
컨텍스트 예산을 보호하기 위해 QueryForge 서버 자체에 심어진 상한**이라는 점이 문제로 지적되었다.
QueryForge는 ADR-003·ADR-028이 이미 "Claude, GPT 등 표준 MCP Client에서도 동일한 안전 경계로 사용하는
범용 제품"으로 규정한 서버인데, 그 경계를 특정 Client의 모델 용량 기준으로 잡아둔 것은 ADR-003·028의
원칙과 어긋난다.

### 판정

`mcp.max_response_bytes`의 목적을 **"응답을 소비하는 Agent의 컨텍스트 보호"에서 "서버 자신의 자원 보호
(서킷브레이커)"로 재정의한다.** 값 자체도 이에 맞춰 상향한다.

- ADR-017의 원래 배분표("Dataset 메타 + preview: 1,500 토큰")는 **DataLens 자신이 QueryForge를 호출할 때
스스로 지켜야 하는 예산**으로 재해석한다. DataLens는 이미 `preview_rows` 요청 파라미터(001~005)로 이
예산을 스스로 관리할 수 있다(예: 주로 `preview_rows=5` 근처로 요청). **QueryForge 서버가 이 예산을
대신 강제하지 않는다.**
- `mcp.max_response_bytes` 기본값을 32,768 → **10,485,760(10MB)**로 상향한다. 이 값은 Agent 컨텍스트
크기와 무관하며, 순수하게 "단일 MCP 응답 하나가 서버 프로세스 메모리·네트워크를 위협하지 않는
상한"이다. 정확한 값은 실측이 아니라 잠정치이며, 운영 중 조정 가능한 config 값이다.
- HTTP bulk 경로(`/data/datasets/{id}/rows`)는 애초부터 이런 상한이 없었다(005). 이번 정정으로 MCP 경로도
같은 철학(서버는 관대하게 서빙하고, 소비자가 자기 능력에 맞게 요청 크기를 조절한다)으로 통일된다.
- Agent Loop 스텝 상한(3회)과 다른 ADR-017 항목(스키마 컨텍스트 2,500, 대화 이력 압축 등)은 이
개정의 대상이 아니다 — 이들은 DataLens 자신의 Agent Loop 설계이지 QueryForge 서버 계약이 아니라는 점이
이미 확인되었다.

### 근거

Preview 생성 비용은 서버 자원(Polars slicing, JSON 직렬화) 관점에서 저렴하다 — 늘어나는 자원 비용이
거의 없는데 상한만 낮게 잡아 둘 이유가 없다. 진짜 비용은 그 응답을 "읽는" 쪽에서 발생하며, 그건
QueryForge가 통제할 수도 없고 통제해서도 안 되는 영역이다(Claude/GPT 같은 대형 컨텍스트 Client에게는
32KB가 오히려 불필요하게 인색한 제약이었다).

### 함께 갱신되는 사항

`preview.max_cell_bytes`(1,024) < `mcp.max_response_bytes` 교차 검증(코드)은 여전히 성립한다.
`tests/contract/test_s1_contract.py`의 고정값 assert도 새 값으로 갱신한다.

---

## ADR-033 — 무응답 워치독: 활동 기반 생존 판정 (PRESTUDY C)

**상태**: `ACCEPTED` (2026-09-29 감독자 승인 — 선택지 확정 내역은 아래 표)

### 맥락

실측 트레이스(2026-09-29, DATALENS-GRAPHIO-PRESTUDY §8): query 2회 rejected 후 **625초+ 동안
SSE ping만 36회**. 설정상 전역 deadline 240초·LLM 타임아웃 120초가 모두 발동하지 않았다.

코드 조사로 판정한 원인 (실서버 확증은 OBS 계측으로 진행):

1. **httpx float timeout의 read 항목은 스트리밍 응답에서 "청크 읽기 1회마다" 적용된다.**
   `ollama.py complete_stream`은 이 값 하나로 타임아웃을 걸므로, 청크가 흐르는 한 120초는
   총 시간을 전혀 제한하지 않는다.
2. 역으로, Ollama가 120초 이상 완전히 침묵했다면 `LLMTimeout`이 발동해 error 이벤트가
   났을 것이다. 미발동 = 청크가 계속 도착 중 = **Ollama는 죽은 것이 아니라 생성 중이었다.**
3. 그 생성물이 사용자에게 비가시였다: `complete_stream`은 `message.content`만 읽어
   **`message.thinking` 필드를 무시**하고, content로 온 사고 블록은 `ThoughtStreamSanitizer`가
   삼킨다 → token 이벤트 0건 → 화면에는 ping만.
4. **생성 길이 상한이 없다.** `OutputPolicy.max_output_tokens` 기본값이 None이고 Agent가 항상
   `OutputPolicy()`를 넘기므로 `num_predict`가 설정되지 않는다. 모델이 반복 루프에 빠지면
   생성이 끝나지 않는다.
5. 전역 deadline은 `agent.py _remaining()`이 LLM 호출 "사이"에서만 검사한다. 호출 도중은
   무방비다.

결함의 본질은 "타임아웃이 발동하지 않은 것"이 아니라 **①생성 상한 부재 ②진행 가시성 부재
③'살아있음(유휴 아님)'과 '끝나야 함(총량 상한)'의 의미론 미정의**다.

### 결정 — PRESTUDY C 원문(벽시계 하드킬)을 완화한다

PRESTUDY C의 "어떤 하위 호출도 deadline을 넘겨 살아남을 수 없다"를 문자 그대로(벽시계 강제
종료) 채택하지 않는다. **실제 데이터가 흐르고 있는 작업은 시간이 지났다는 이유만으로 죽이지
않는다.** 대신 유한성은 다음 조합으로 보장한다 — 총 시간 상한 ≤ deadline + 마지막 생성의
유계(토큰 상한 × 토큰당 시간, 유휴 시 idle_timeout):

1. **유휴 워치독 — 죽음만 판정.** 스트림에서 `idle_timeout` 동안 청크가 0개일 때만
   `LLMTimeout`으로 끊는다(진짜 행: 프로세스 사망·네트워크 단절 — graphio G-4/E-1). 끊을 때
   error 이벤트 + `failed_step` 동봉, 부분 결과(datasets·warnings) 보존. thinking 청크
   수신도 활동으로 계수한다.
2. **진행 표식.** 생성이 진행 중인 동안 주기적으로 진행 이벤트를 SSE로 발행한다(경과 시간·
   수신 청크 수·thinking 여부). `: ping`은 연결 생존 표시일 뿐 작업 생존 표시가 아니다.
3. **생성 상한 — 시간이 아니라 토큰 기준.** `num_predict`를 설정한다. "살아있지만 영원히
   안 끝남(반복 루프)"은 유휴 워치독이 못 잡는 유일한 케이스이며 토큰 상한만이 결정적으로
   끊는다. 상한 도달(`done_reason=length`)은 오류가 아니라 정상 종료로 처리한다.
4. **deadline 의미 재정의 — 킬 스위치가 아니라 신규 작업 마감.** deadline 초과 후 새 도구
   호출·새 LLM 턴을 시작하지 않는다. 진행 중인 생성은 1·3이 유한성을 보장하므로 기다린다.
5. (부수 결함) non-stream 경로(`complete`)는 응답이 끝날 때까지 바이트가 오지 않아 정당한
   121초짜리 생성도 read 타임아웃에 죽는다 — 정반대 문제. 내부 호출의 스트리밍 통일을 함께
   검토한다.

### 확정된 선택 (2026-09-29 승인)

| 항목 | 결정 |
|---|---|
| 진행 표식 채널 | 새 SSE 이벤트 `progress` 추가. data: `{stage:"llm", elapsed_ms, chunks, thinking}`. 기존 이벤트는 변경 없음(추가만). B 트랙의 "새 이벤트 금지"와 별개 결정 |
| deadline 초과 시 동작 | (A) 채택 — deadline(`request_deadline_seconds`, 턴 전체 벽시계)은 호출 사이에서만 검사해 `AgentTimeoutError`(부분 결과 보존). **진행 중인 호출을 끊는 주체는 유휴 타임아웃뿐이다** — "hang에 의한 종료만 존재한다"는 감독자 지시. (B) 마무리 턴은 후속 개선 |
| 기본값 | `ollama_idle_timeout_seconds` 120 · `ollama_num_predict` 2048 · `llm_progress_interval_seconds` 15 (전부 env로 조정 가능) |
| 비스트리밍 경로 | 검토 결과 채택 — `complete()`도 내부 전송을 스트리밍으로 통일. 비스트리밍 HTTP는 read 타임아웃이 유휴 판정이 아니라 총 시간 상한으로 오작동하기 때문 |

### 인수 기준

```
WDG (tests/i4/test_ollama_provider.py::test_wdg_ac2·ac3·ac5,
     tests/i5/test_bounded_agent.py::test_wdg_ac1·ac5,
     WDG-AC-4는 기존 test_expired_before_llm_and_state_preserved_on_failure가 검증):
  WDG-AC-1  스트림에서 idle_timeout 동안 청크가 없으면 LLMTimeout으로 종료되고,
            error 이벤트에 failed_step과 부분 결과(datasets·warnings)가 동봉된다
  WDG-AC-2  청크가 idle_timeout 미만 간격으로 계속 도착하는 한, 전역 deadline이
            지나도 진행 중인 생성은 중단되지 않는다
  WDG-AC-3  num_predict 상한으로 생성이 끝나면(done_reason=length) 턴은 오류가
            아니라 정상 마무리 경로를 탄다
  WDG-AC-4  deadline 초과 후 Agent는 새 도구 호출·새 LLM 턴을 시작하지 않는다
  WDG-AC-5  생성 진행 중 진행 이벤트가 주기적으로 발행된다(경과·청크 수·thinking 여부)
OBS (구현·테스트 완료 — tests/i4/test_ollama_provider.py::test_obs_ac1~3):
  OBS-AC-1  모든 LLM 완료 응답에서 prompt_eval_count·eval_count·done_reason·
            elapsed_ms가 로깅된다 (PRESTUDY §3.E num_ctx 실측의 전제)
  OBS-AC-2  스트림 소비 통계(청크 수·thinking 청크 수·가시 문자 수)가 로깅되어,
            비가시 생성과 죽은 행을 사후에 구분할 수 있다
  OBS-AC-3  스트림이 예외로 끝나도 그 시점까지의 통계가 outcome과 함께 로깅된다
```

### 근거

죽은 행의 판별 기준은 시간 경과가 아니라 **활동 부재**다. 벽시계 하드킬은 정당한 장시간
작업(느린 GPU, 큰 프롬프트 평가, 긴 정상 생성)을 원인 불문 죽이면서, 정작 이번 사건(활동은
있는데 안 보이고 안 끝남)은 원인을 건드리지 못한다. 유휴 판정 + 토큰 상한 + 진행 가시화는
세 결함 각각에 일대일로 대응하며, 어느 것도 살아있는 작업을 죽이지 않는다.

### 함께 갱신되는 사항

진행 이벤트 채택 시 docs/API.md · DATALENS-API-FOR-AI.md · scripts/mock_server.py ·
demo/datalens-demo.html · tests/i12 계약 테스트 · UI-HANDOFF 실측표.

---

## ADR-034 — 답변 근거 검증기: 1단계 계측 (PRESTUDY A)

**상태**: `PROPOSED` (2026-09-29 초안 — 1단계 계측만. 폐기는 2단계로 분리)

### 맥락

실측 트레이스(2026-09-29)에서 **실패하지 않은 턴이 틀린 답을 냈다**. "PGW별 사용량 측정해줘"는
5스텝 전부 `completed`, `recovery_count: 0`으로 끝났으나, 결과는 `DATA_CEI_VALUE`(체감품질 지수)를
`sum()`으로 묶어 "총 데이터 사용량"으로 제시한 것이었다. 사용자 14명인 PGW와 99만 명인 PGW의
"총 사용량"이 419 대 453으로 거의 같았다.

PoC에서 더 위험한 것은 실패가 아니라 **성공한 얼굴을 한 오답**이다. 실패는 `failed_step`과
`recovery`로 이미 보이지만, 오답은 아무 신호도 남기지 않는다.

이 ADR이 다루는 범위는 그중 **수치 충실성** 하나다. 위 PGW 사례의 근본 원인인 의미 오해
(CEI를 사용량으로 읽는 것)는 용어 사전·데이터북의 몫이며 별도 결정 사항이다.

### 결정 — 1단계는 재지 않고는 자르지 않는다

PRESTUDY A 원문은 미검증 문장의 **폐기**를 규정한다. 이를 두 단계로 나눈다.

**1단계(이 ADR) — 계측만 한다.** 답변 수치를 근거 집합과 대조해 **불일치 정도를 %로
기록**한다. 폐기하지 않고, 답변도 바꾸지 않는다. 사용자에게 보이는 결과는 이전과 동일하다.

**2단계(별도 ADR) — 폐기.** 1단계 데이터가 쌓인 뒤, 실제 분포를 보고 임계값과 폐기 단위를
정한다. 허용 오차 ±0.06이 적절한지, 오탐이 얼마나 나는지는 지금 알 수 없다.

순서를 뒤집지 않는 이유는 단순하다. 폐기는 되돌릴 수 없는 동작이고, 오탐률을 모르는 상태에서
켜면 정상 답변이 사라진다. 재고 나서 자른다.

```
턴 진행 중 (기존 흐름 변경 없음):
  _bounded_tool_result()가 만든 dict에서 수치를 집합에 복사
턴 종료 시 (추가되는 유일한 단계):
  answer에서 수치 추출 → 집합 대조 → 지표 산출 → metadata.grounding에 기록
```

추가 쿼리 0회, LLM 재호출 0회. 비용은 정규식 + set 조회다.

**책임 분리**: 수치의 *정확성*은 QueryForge가 실 DB 실행으로 이미 보장한다. 검증기는
*충실성(grounding)* — "모델이 그 수치를 본 적 있는가"만 판정한다.

### 기록하는 지표

두 층위를 모두 남긴다. 임계값 결정에 둘 다 필요하기 때문이다.

| 필드 | 뜻 |
|---|---|
| `total` | answer에서 추출한 수치 개수 |
| `grounded` | 근거 집합에 존재한 개수 |
| `grounded_ratio` | `grounded / total` (0~1, 소수 3자리) |
| `ungrounded_ratio_pct` | 미검증 비율 % — **"다름의 정도"의 1차 지표** |
| `ungrounded` | 미검증 수치 목록. 각 항목은 `{value, nearest, deviation_pct}` |
| `deviation_pct` | 최근접 근거값 대비 편차 % — 오탐 판별용. 근접값이 없으면 `null` |
| `max_deviation_pct` | 미검증 수치 중 최대 편차 % |

`deviation_pct`가 핵심이다. 편차가 0.01%면 반올림 표기 차이(오탐)고, 40%면 모델이 지어낸
값이다. 이 분포를 봐야 2단계 임계값을 정할 수 있다.

#### 계측 보정 — 주장(claim) 단위 계수 (2026-10-01)

실측 트레이스(2026-10-01, "enb별 사용량 통계" 턴)에서 ungrounded 9건 중 6건이 **단일
날짜 주장("2024년 5월 30일")의 반복·성분 분해**였다. 수치 토큰 단위 계수는 반복 인용
한 번에 비율을 왜곡하므로, 계수 단위를 주장으로 바꾼다.

- **중복 제거**: 같은 값의 반복 인용은 주장 1건. 횟수는 `ungrounded[].occurrences`로 남긴다
- **날짜 묶음**: `2024-05-30`·`2024년 5월 30일`류는 성분(연·월·일)을 묶어 주장 1건.
  표기가 달라도 성분이 같으면 같은 주장이다. 미검증 날짜 주장은 `date: true`와
  근거에 없던 성분 목록 `missing`을 남기고, `deviation_pct`는 산출하지 않는다
- `total`·`grounded`·비율의 의미는 "수치 개수"에서 "주장 개수"로 바뀐다. 이 시점
  전후의 분포는 직접 비교할 수 없다 — 2단계 임계값은 보정 이후 표본으로 정한다

### 확정이 필요한 선택

| 항목 | 결정 |
|---|---|
| 수치 소스 | `_bounded_tool_result()`의 반환 dict. `DatasetReference`(UI용)가 아니다 — bounded가 모델 입력과 정확히 일치하는 유일한 지점이며, preview 절단·`tables/columns` 200/120건 절단이 이미 적용돼 있다 |
| 수치 포맷 다중 등록 | 사실 수치 하나당 `{f:g}`, `round(f):g`, `{f:.1f}`, `{f:.2f}`, 절대값 변형을 모두 집합에 넣는다. 문자열 값 안의 숫자도 추출한다 |
| 근거 집합에 추가로 포함 | ① `_context()` state의 `now`/`today` (날짜 숫자 오탐 방지) ② `turn_state[-6:]`의 assistant 내용 (이전 턴 답변 재인용) ③ `dataset_id` 문자열 |
| 작은 정수 | 1단계에서는 **제외하지 않고 계측**하되 `small_int: true`로 표시한다. 스텝 번호·목록 번호가 얼마나 섞이는지 자체가 데이터다 |
| 노출 채널 | `metadata.grounding`. `warnings`를 쓰지 않는다 — 1단계는 경고가 아니라 관찰이다. 신규 SSE 이벤트도 만들지 않는다 |
| 답변 변경 | **없다.** 1단계에서 answer는 어떤 경우에도 수정·폐기되지 않는다 |
| 실패 시 동작 | 검증기 내부 예외는 턴을 깨뜨리지 않는다. `metadata.grounding`을 `null`로 두고 WARNING 로그만 남긴다 |
| 단정형 표현 차단 | **채택하지 않는다.** graphio의 `_ASSERTIVE`는 RCA 인과 추론용 어휘라 DataLens 조회 답변에 그대로 쓰면 오탐이 난다 |

### 한계 (정직하게)

**해석 오류는 못 잡는다.** 수치는 맞는데 증가/감소를 반대로 쓰거나, CEI를 사용량이라 부르는
것은 통과한다. graphio 실측 결론 그대로다 — "수치는 가드레일이 지키지만 해석은 지키지 못한다."

맥락의 PGW 사례도 이 검증기로는 **걸리지 않는다**. 419.56은 실제로 도구 결과에 있던 값이기
때문이다. 이 ADR은 그 사례를 고치지 못하며, 고치는 척해서도 안 된다. 그쪽은 데이터북 트랙이다.

### 인수 기준

```
GRD-AC-1  도구 결과에 없던 수치는 ungrounded에 기록되고 ungrounded_ratio_pct에 반영된다
GRD-AC-2  preview에 실린 수치, row_count, describe statistics를 인용하면 grounded로 계수된다
GRD-AC-3  반올림 표기 차이(455.10999999999996 → 455.11)는 grounded로 계수된다
GRD-AC-4  이전 턴 답변의 수치를 재인용하면 grounded로 계수된다
GRD-AC-5  answer가 어떤 경우에도 수정되지 않는다 (입력 answer == 출력 answer)
GRD-AC-6  검증기 내부 예외가 나도 턴은 200으로 완료되고 metadata.grounding만 null이 된다
GRD-AC-7  검증기는 추가 QueryForge 호출과 LLM 호출을 발생시키지 않는다
GRD-AC-8  미검증 수치마다 최근접 근거값과 deviation_pct가 산출된다
```

### 2단계 진입 조건

`metadata.grounding` 표본이 충분히 쌓이고, `deviation_pct` 분포에서 오탐(반올림·포맷)과
진짜 환각이 분리되는 임계값이 보일 때 별도 ADR로 폐기를 설계한다. 그때 결정할 것은
폐기 단위(표 행 / 목록 항목 / 문장), 임계값, 전량 폐기 시 대체 문구다.

### 근거

- PRESTUDY §2.A (확정), 참조 구현 `graphio-probe-rca/src/graphio/rca/llm.py`
  (`validate` · `_pack_numbers` · `_number_ok` · `dropped_claims`)
- preview 5행 제약과 정합한다: 모델이 전체 데이터 수치를 말하려면 describe/transform으로
  사실을 먼저 확보해야 하고, 확보한 순간 집합에 들어와 통과된다

---

## ADR-035 — 세션 데이터셋 계보 노출과 상류 경고 전달

**상태**: `ACCEPTED` (2026-10-01 — 구현·테스트 완료)

### 맥락

실측 트레이스(2026-10-01)에서 두 가지가 보였다. ① 0행 query 뒤 모델이 측정하지 않은
데이터 범위를 "확인되었습니다"로 단정했다 — 상류가 사실(가용 범위)을 돌려줘도 그것이
사용자에게 닿는 통로가 스트림에는 없었다. ② 세션에 이미 만들어진 데이터셋을 모델이
다음 턴에서 참조할 방법이 없어, 같은 조회를 반복하거나 dataset_id를 지어낼 여지가 있었다.

### 결정

**경고 전달.** JSON 응답에만 있던 `warnings`를 SSE `done` 이벤트 data에도 담는다
(`QF_EMPTY_RANGE` 등 상류 경고의 유일한 스트림 통로). `tool_call completed`의
result 요약에는 `warning_codes`만 노출한다 — 행 데이터는 여전히 담지 않는다.
경고 속 수치는 bounded 결과를 거치므로 자동으로 근거 집합에 들어간다(ADR-034 정합).

**데이터셋 계보.** Session에 `dataset_lineage`(최대 8개, 오래된 것부터)를 두고,
도구 결과·인자에서 나온 사실만 담는다: `dataset_id`·`action`·`table`·
`parent_dataset_id`·`row_count`. 매 턴 `DataLens session context`의 `datasets`로
모델에 노출하고, 시스템 프롬프트가 "목록에 있는 dataset_id만 재사용, 없는 id 날조 금지"를
지시한다. 같은 데이터셋이 재사용되면 최신 자리로 옮긴다 — 상한 절단이 방금 쓴 항목을
떨어뜨리지 않기 위해서다. 컨텍스트 메시지는 `DataLens ` 접두로 시작하므로 계보의
수치도 근거 집합에 포함된다(이전 턴 row_count 재인용이 오탐이 되지 않는다).

### 인수 기준

```
WRN-AC-1  done 이벤트 data에 warnings 배열이 포함된다 (JSON 응답과 동일 구조)
WRN-AC-2  QF_EMPTY_RANGE의 수치를 인용한 답변은 grounded로 계수된다
          (tests/i14::test_qf_empty_range_warning_reaches_warnings_and_fact_set)
LIN-AC-1  query가 만든 dataset이 세션 계보에 사실 필드만으로 기록된다
LIN-AC-2  다음 턴 세션 컨텍스트에 계보가 노출된다
LIN-AC-3  계보의 수치는 다음 턴 근거 집합에 들어간다
LIN-AC-4  계보는 상한(8)을 넘지 않고, 재사용 항목은 최신 자리로 이동한다
LIN-AC-5  transform의 parent_dataset_id가 계보에 보존된다
          (LIN-AC-1~5: tests/i15/test_dataset_lineage.py)
```

### 함께 갱신된 사항

docs/API.md · DATALENS-API-FOR-AI.md(done.warnings), demo/datalens-demo.html(경고 표시),
scripts/mock_server.py("빈 기간" 시나리오), prompts ko·ja([데이터셋 재사용]).

---

## ADR-036 — QueryForge 재배포 계약 추종: 응답 안내 통과와 실측 상한 정합

**상태**: `ACCEPTED` (2026-10-06 — 구현·테스트 완료)

### 맥락

QueryForge가 2026-10-01~10-03에 재배포되었다(작은 모델 사용성, 시간 버킷 집계,
조건부 집계, Dataset 조인, 컬럼 검색, 0행 사실 묶음, 스냅샷 우선 카탈로그 갱신,
transform 워커 풀). DataLens는 10-01 기준이어서 그 이후 변경이 하나도 반영되지
않았고, 대조 결과 성질이 다른 세 가지 괴리가 나왔다.

**① 프롬프트가 신기능을 금지하고 있었다.** 시스템 프롬프트는 "group_by는 컬럼명
문자열 배열이고 객체를 넣지 말라"고 명시했지만, QueryForge는 시간 버킷 집계를
`{"column":"event_time","bucket":"day","alias":"day"}` 객체로 받고 도구 설명
예시에도 그렇게 싣는다. 도구 설명과 시스템 프롬프트가 충돌하면 작은 모델은
후자를 따른다 — 일별 추이를 DB 집계로 못 구하고 원시 행을 끌어와 우회하게 된다.

**② 도구 설명의 지시와 실물 응답이 어긋났다.** QueryForge는 모든 Dataset 응답
맨 앞에 `notice` 한 줄("showing 20 of 1000 rows")을, 일부만 보여줄 때는
`next_page`에 나머지를 받는 호출 인자를 싣고, 도구 설명으로 "preview는 notice가
전부라고 말하지 않는 한 표본이다", "나머지는 next_page를 복사해 호출하라"고
지시한다. DataLens의 bounded 화이트리스트는 두 필드를 모두 버렸다. 모델은 지시를
읽지만 근거는 받지 못하는 상태였다.

**③ DataLens 상한이 상류 실측 최소값보다 낮았다.** `config/queryforge.yaml`의
값들은 실측으로 뽑은 하한이다(그 이하에서 오작동이 잦아 올린 값). `preview.max_rows`
20은 "작은 모델이 5행을 전체 결과로 오인하는 일이 잦아" 5에서 올린 값인데 DataLens가
`agent_preview_rows: 5`로 되돌리고 있었고(②와 합쳐 같은 오인을 두 겹으로 재생산),
`queryforge_timeout_seconds: 5`는 query·transform 상한 60초와 카탈로그 갱신 시
`column_range` 프로브 30초를 덮지 못했다.

### 결정

**프롬프트를 상류 계약에 맞춘다** (ko·ja 동시). `group_by`의 객체 금지를 없애고
시간 버킷을 별도 규칙으로 명시한다. 집계별 `where`(조건부 집계), `stddev`/`variance`,
`search_columns`(컬럼명으로 테이블 찾기 — 테이블을 하나씩 describe_table로 뒤지지
않는다), `transform join`(같은 데이터를 다시 query하지 않는다)을 추가한다.
0행 처리는 `EMPTY_TIME_RANGE`의 `available`·`nearest_nonempty`로 즉시 재조회하고,
둘 다 없을 때만 사용자에게 되묻는다 — 이전 규칙은 0행이면 무조건 되물었다.
`RESOURCE_LIMIT_EXCEEDED`(transform 큐 포화)는 "같은 인자로 반복 호출 금지"의
유일한 예외로 명시한다 — 인자를 고칠 대상이 아니라 서버가 바쁜 것이다.

**notice·next_page를 모델에 통과시키되 근거 집합에서는 뺀다.** 두 필드를 bounded
화이트리스트에 넣고, `collect_facts`에는 `_NON_FACT_KEYS`로 제외한다. notice의
응답 크기 추정치("~120 KB")나 next_page의 페이징 인자(count·offset)는 데이터가
아니다 — 근거로 인정하면 모델이 그 값을 답변에 써도 grounded로 통과해 ADR-034
계측이 느슨해진다. 전체 행 수는 이미 `row_count`로 근거에 들어간다.

**상한을 상류 실측값에 맞춰 올리고, 타임아웃은 용도별로 분리한다.**
`agent_preview_rows` 5 → 20(`preview.max_rows`와 동일), `ollama_num_ctx`
8192 → 16384(20행과 늘어난 프롬프트를 담기 위해), `request_deadline_seconds`
240 → 300(query 60 + transform 큐 5 + transform 60 = 125초에 LLM 생성 여러 회).
타임아웃은 한 값으로 올리지 않는다 — `queryforge_timeout_seconds`(5초)는 MCP
초기화·도구 목록·`/v1/ready` 전용으로 남겨 장애 감지 속도를 지키고, 실제 호출과
Data API 상한으로 `queryforge_call_timeout_seconds`(70초)를 신설한다. Agent 루프의
도구 호출은 이미 턴 deadline을 쓰므로 영향이 없고, 5초가 실제로 걸려 있던 두 경로
—`app.py`의 catalog·dataset 직접 호출과 `McpQueryForgeClient`의 Data API 상한—만
새 값을 쓴다. 세션 release는 5초를 유지한다: 종료 grace 40초 안에 끝나야 하는데
70초를 주면 세션 하나가 종료 전체를 잡는다.

### 인수 기준

```
QFC-AC-1  notice와 next_page가 bounded 결과로 모델에 도달한다
QFC-AC-2  notice에만 있는 수치(응답 크기 추정치)는 ungrounded로 남고,
          row_count로 전해진 전체 행 수는 grounded로 계수된다
          (QFC-AC-1~2: tests/i5::test_notice_reaches_the_model_but_not_the_grounding_facts)
QFC-AC-3  agent_preview_rows·queryforge_timeout_seconds·
          queryforge_call_timeout_seconds·request_deadline_seconds·ollama_num_ctx의
          기본값이 상류 실측값과 어긋나면 실패한다
          (tests/i1::test_config_defaults_and_explicit_secrets)
QFC-AC-4  ready()와 세션 release는 짧은 상한(5초)을 계속 쓴다 — 헬스체크 응답성과
          종료 grace를 지킨다 (코드 검토 항목, 자동 테스트 없음)
```

### 한계 (정직하게)

**프롬프트 변경에는 자동 테스트가 없다.** 지시가 실제로 왕복을 줄이는지는 실측
트레이스로만 확인된다. ko 3.6KB → 5.7KB, ja 4.1KB → 6.4KB로 늘었으므로,
컨텍스트 압박이 보이면 [기억 활용]·[스키마 탐색]을 줄이는 쪽으로 조정한다.

**next_page 페이징은 모델 재량이다.** 인자를 전달할 뿐이고, 모델이 끝까지 읽을
의무는 없다. 전수 집계가 필요한 질문은 여전히 `aggregations`로 유도한다.

**num_ctx 상향은 GPU 사용을 늘린다.** 임베딩 서버를 분리하지 않은 환경에서는
모델 재적재 빈도에 영향을 줄 수 있다(ADR 범위 밖, DEPLOYMENT.md의 CPU 전용
임베딩 절을 참고).

### 미결 (이 ADR 범위 밖, 결정 대기)

- **세션 TTL과 Dataset TTL이 같다.** `session_ttl_seconds: 1800` ==
  QueryForge `dataset.ttl_seconds: 1800`. 세션이 살아있는 동안 Dataset을 20분간
  건드리지 않으면 Dataset이 먼저 사라지는데, 계보(ADR-035)는 그 dataset_id를 계속
  노출한다 — 모델이 재사용하면 `DATASET_EXPIRED`로 왕복을 버린다.
- **`DATA_PAGE_MAX`(1000)가 QueryForge `http.default_rows`(5000)보다 작다.**
  안전 방향이지만 UI 왕복이 5배다. Data API 상한을 70초로 올렸으니 키울 여지가 있다.
- **배포 설정** (2026-10-15 해소 — 아래 "QueryForge 설정 소유권" 참조). 설정 디렉터리를
  통째로 마운트하도록 바꾸어 `deploy/queryforge.yaml`(로컬 파일, `.gitignore`)을 더 이상 쓰지
  않는다. `.env.example`에 QueryForge가 요구하는 변수가 없는 것과, `DEPLOYMENT.md`가 QueryForge를 독립 배포로 서술하는데 compose가
  라이프사이클을 소유하는 것은 여전히 열려 있다.

### QueryForge 설정 소유권 (2026-10-15)

QueryForge 설정은 QueryForge 리포가 소유한다. compose는 **어느 디렉터리를 들여다볼지만** 가리키고
내용은 들고 있지 않다.

```yaml
- ${QUERYFORGE_CONFIG_DIR:-../QueryForge/config}:/etc/queryforge:ro
```

디렉터리째 마운트해야 하는 이유가 둘이다. 접속 선언(`databases.yaml`)과 설명 오버레이가 보여야 하고,
**파일 하나만 바인드하면 편집기가 저장하며 inode를 갈아끼울 때 컨테이너가 옛 파일을 계속 본다** —
QueryForge의 무중단 반영(설명 오버레이, 접속 선언)이 조용히 동작하지 않는다. 운영에서는
`QUERYFORGE_CONFIG_DIR`로 리포 밖 경로를 가리킨다.

QueryForge가 DB 여러 개를 등록할 수 있게 되었으므로(상류 ADR-033) `.env`에 다음이 필요하다.
`.env`는 `.gitignore` 대상이라 리포에서 검증할 수 없으니 배포 절차로 관리한다.

| 변수 | 용도 |
|---|---|
| `QUERYFORGE_DATABASES_FILE` | 접속 선언 파일의 컨테이너 내 경로. 설정하면 그 파일이 접속 목록의 전부이고 `.env`의 `DB_*`는 무시된다 |
| 선언의 `password_ref`가 가리키는 변수 | 예: `DEFAULT_DB_PW`. 기동 시점 환경에서 읽으므로 **새 변수를 추가하면 컨테이너 재생성**이 필요하다 |

DB가 둘 이상 등록되면 Agent는 `schema`·`relationship`·`query` 호출에 `database`를 보내야 한다.
도구 정의는 `discover_tools`가 동적으로 받아오므로 코드 변경은 필요 없지만, **정의는 프로세스 메모리에
캐시**되고 `refresh=True`는 `/ready`에서만 돈다 — 상류 도구 계약이 바뀌면 DataLens를 재기동하거나
`/ready`를 한 번 쳐야 한다.

상류 재기동은 Application Session을 무효화한다(메모리 보관). 배포 직후 첫 호출이 `INVALID_SESSION`을
받으며, 상류 힌트는 `session_id` 없이 다시 부르라고 알려준다. **지금 DataLens는 그 힌트에 따라
자동 재발급하지 않아** 사람이 세션을 새로 만들어야 한다 — 미결 항목이다.

- **상류 타임아웃 정합.** `query.timeout_ms` 60000 · `database.read_timeout_ms` 65000 ·
  `transform.timeout_ms` 60000. read가 query보다 작으면 드라이버가 먼저 끊어 QUERY_TIMEOUT이 아닌
  연결 오류로 떨어진다. 이제 이 값은 `../QueryForge/config/queryforge.yaml`에서 오므로 상류 리포에서
  검증된다(선언 항목이 `read_timeout_ms`를 덮어쓰면 상류가 기동 시 거부한다).

### 함께 갱신된 사항

`.env.example`(새 변수와 상향된 값), prompts ko·ja, tests i1·i5.
QueryForge 설명 오버레이 도입 여부는 ADR-037(SKILL BOOK)과 작동 지점이 겹쳐
함께 판단한다 — 오버레이는 `schema` 응답으로 탐색 단계에, 책장은 턴 시작 주입으로
해석 단계에 작동한다.

---

## ADR-037 — SKILL BOOK: 저술 시점에 청킹된 지식을 색인해 주입한다

**상태**: `PROPOSED` (2026-10-01 초안 · 2026-10-06 재작성 — 1호 스킬북 실측 검증)

### 맥락

ADR-034는 수치 충실성만 지키고 의미 오해는 못 잡는다고 명시했다 — "CEI를 사용량으로
읽는 것은 용어 사전·데이터북의 몫". 이 ADR이 그 트랙이다. PGW 사례에서 모델은
`DATA_CEI_VALUE`(체감품질 지수)를 사용량으로 확신한 채 5스텝을 전부 성공으로 끝냈다.
모델에게 없는 것은 수치가 아니라 **지표의 의미 지식**이었다.

원칙: DataLens 코드에 도메인 지식을 한 줄도 하드코딩하지 않는다. 지식은 사용자가
저술한 **책(SKILL BOOK)** 으로 꽂는다. DataLens는 책 내용을 모르는 책장이다 —
보관·색인·검색·주입만 하고, 내용의 옳고 그름은 판단하지 않는다.

**왜 일반 RAG가 아닌가.** 통상의 RAG는 산문을 기계적으로 잘라(고정 크기) 전부
임베딩하고 벡터 유사도로 찾는다. 1호 스킬북(13장 약 2,500행)으로 두 방식을 같은
데이터에 적용해 비교했다.

| | 청크 수 | 평균 크기 | 경계 파괴 | 지식 1건당 주입량 |
|---|---|---|---|---|
| 고정 500자 청킹 | 263 | 488자 | 헤더 잃은 표 조각 **27개** | 500자 |
| 저술 시점 청킹 | 1,425 | 75자 | **0** | 28~158자 |

고정 청킹의 500자에는 무관한 필드가 5~6개 섞여 "어느 설명이 질문 대상인지"가
흐려지고, 표 중간이 끊겨 컬럼 의미를 잃은 조각이 생긴다. 주입 예산 2,000자에
들어가는 지식 건수는 4건 대 16건이었다(`call_type` 질의).

**결론: 청킹 품질이 이 설계의 전부다.** 그래서 청킹을 런타임에 추측하지 않고
저술 시점에 확정한다. 그것이 SKILL BOOK이라는 형태의 존재 이유다.

### 결정 — 두 축

#### 축 1. 청킹은 저술 시점에 끝나 있다

책은 **이미 쪼개진 지식**이다. 표의 행 하나가 지식 하나이고, 서술 장의 절 하나가
지식 하나다. 파일이 장 단위인 것은 사람이 읽기 위한 포장일 뿐이며, 논리적 경계는
저술 시점에 이미 그어져 있다.

따라서 장마다 **경계를 선언**한다. 이것은 "쪼개라"는 지시가 아니라 "이미 그어진
경계가 어디인지"를 알리는 것이다 — 책장이 의미를 판단해 쪼개는 일은 없다.

```yaml
---
card_unit: row       # 표 1행 = 지식 1개
card_key: 필드        #   제목으로 쓸 컬럼. 이 컬럼이 없는 표는 카드로 만들지 않는다
---
```
```yaml
---
card_unit: section   # ## 절 1개 = 지식 1개
---
```

**선언이 필요한 이유 (자동 판정이 불가능하다).** 1호 스킬북 07-해석규칙은 `##` 절
15개인데 표 행도 33개다(절 안에 표가 들어 있어 **절 단위**가 맞다). 02-필드사전은
`##` 절이 1개이고 **표 자체가 지식**이다. "표가 있으면 행 단위"로는 07장을 쓸모없는
33장으로 쪼갠다. 장이 *레코드 목록*인지 *해석 서술*인지는 의미 판단이다.

**`card_key`는 선택자 겸 필터다.** 06-코드북에는 표가 4종류 있고 그중 `| 상태 | 뜻 |
건수 |`는 DIFF 통계로 지식이 아니다. `card_key` 컬럼이 헤더에 없는 표는 카드가 되지
않으므로 메타 표가 자동으로 빠진다.

**표 행 카드에는 절 제목을 맥락으로 붙인다.** 코드 테이블 행에는 테이블 이름이 없고
절 제목(`## s1ap_cause`)에 있다. 맥락 없이는 "코드 400"이 무엇의 400인지 알 수 없다.

| 1호 스킬북 | 장 | 카드 |
|---|---|---|
| `card_unit: row` | 02~06 · 08 · 10 · 11 (8장) | 약 1,376 |
| `card_unit: section` | 01 · 07 · 09 · 12 · 13 (5장) | 49 |

**선언이 없는 장도 받는다.** 절 단위로 색인하되, 큰 청크는 BM25 길이 정규화에서
불리하고 주입 예산을 많이 먹어 **자동으로 밀린다** — 별도의 강등 장치가 필요 없다.
대신 등록이 "이 장에 `card_unit: row`를 선언하면 카드 N장으로 쪼개진다"를 보고한다.
조용히 넘기면 책장이 반쪽으로 도는 것을 알 수 없다.

#### 축 2. 그 청킹을 색인해 들고 있는다

**SQLite FTS5(BM25)가 1차이고, 임베딩은 서술 카드에만 둔다.**

```sql
CREATE VIRTUAL TABLE cards_fts USING fts5(
    context, body, content='cards',
    tokenize = "unicode61 tokenchars '_-'");   -- PGW_ID가 한 토큰으로 남는다
```

| | 카드 | 비율 | 검색 수단 |
|---|---|---|---|
| 표 행 (평균 58자) | 1,376 | 96.6% | **BM25만.** 58자의 의미 벡터는 식별자 검색에 기여하지 않는다 |
| 절 (평균 354자) | 49 | 3.4% | BM25 + 임베딩 리랭킹 |

통상의 RAG는 dense(임베딩)가 주력이고 sparse(BM25)가 보조다. 이 데이터는 **비율이
역전**되어 sparse가 주력이다. 그것이 "임베딩은 서술 카드에만"이라는 결론의 근거이고,
동시에 비용을 지배한다 — 임베딩 호출이 카드 수가 아니라 **서술 카드 수**에 비례한다.

실측 (1호 스킬북 1,425장):

| 항목 | 값 |
|---|---|
| FTS5 색인 구축 | **5 ms** · 인덱스 368 KB · 임베딩 0회 |
| 등록 시 임베딩 | **49회** (서술 카드만) · 벡터 0.19 MB |
| 검색 | **0.0~0.1 ms** |
| `OngoingFlag` | 5장 매칭, 1위가 02장 해당 행 |
| `PGW 통계 보여줘` | 25장 매칭, 상위 3장이 `PGW_ID` 카드 |
| `소통률` | 5장 매칭, 2위가 `C-02 소통률` KPI 카드 |

BM25의 IDF가 문서빈도 가중을 내장하므로 흔한 토큰(`rca_only` — 코드북의 40%)은
별도 배제 규칙 없이 낮은 점수를 받는다. 랭킹이 "OR로 모으면 폭발하고 AND로 좁히면
0건"인 딜레마의 중간을 메운다 — 별칭 사전·가중치·후보 상한을 직접 구현하지 않는다.

**규모.** FTS5는 수십만 행을 ms 단위로 다룬다. 1호 스킬북 100권 규모(카드 142,500장)
에서 인덱스는 약 36 MB이고, 임베딩 대상은 서술 카드 4,900장(벡터 19 MB)에 머문다.
전역 벡터 비교조차 84 ms다. 계층 색인(별칭의 별칭)은 이 규모에서 필요하지 않다.

#### 경로 분리

**등록**(사전 단계): 스킬북 디렉터리 → `card_unit` 경계로 카드 추출 → FTS5 색인 +
서술 카드 임베딩. 파일이 원본이고 SQLite는 언제든 재생성 가능한 파생 캐시다.
**디스크가 진실** — 디스크에 없는 책은 색인에서 지운다. 교체는 book 단위 단일 트랜잭션.

**턴**(SQLite만, 파일시스템 접근 없음): 질문에서 토큰 추출(영숫자·언더스코어 덩어리와
한글 덩어리를 경계에서 분리) → FTS5 BM25 상위 N → 서술 카드는 임베딩으로 리랭킹 →
예산만큼 주입. 턴에서 결정되는 것은 "등록된 책 중 **이 질문에** 어느 카드를 쓸지"이고,
사람이 책을 켜고 끄지 않는다.

**생성 공정은 계약이 아니다.** DataLens는 책이 어떻게 만들어졌는지 모른다. 1호
스킬북은 생성기 산출물이었지만 그 생성기는 DataLens의 의존이 아니며, 사라져도
책장은 영향받지 않는다. 계약은 **완성된 책의 모양**뿐이다.

#### 주입

**push 주력.** 턴 시작 시 검색 결과를 `"DataLens skillbook:\n[book_id/card_id] …"`
시스템 메시지로 주입한다. `DataLens ` 접두 규약(ADR-035)에 따라 주입 수치는 근거
집합에 자동 포함된다. 내용이 충돌하는 카드는 **둘 다** 출처 태그를 달아 전달한다 —
어느 쪽이 맞는지는 책장이 알 수 없다.

**pull은 후순위.** `skillbook_search`를 **별도 step**으로 처리한다(QueryForge 도구
루프에 끼우지 않는다 — 기존 경로에 영향이 없고, bounded 화이트리스트와 도구 요약이
QueryForge 응답 형태를 전제하는 문제도 피한다). push가 질문에 드러난 무지를, pull이
턴 중에 드러난 무지를 잡는다. push 단계가 선 뒤에 착수한다.

### 확정 사항

| 항목 | 결정 |
|---|---|
| 저장소 | SQLite 별도 파일. `books` · `cards` · `cards_fts`(FTS5, `content=cards`로 본문 중복 저장 회피). MemoryStore와 섞지 않는다 — 메모리는 턴에서 자라나고 책은 통째로 교체되는, 수명주기가 다른 것이다 |
| 벡터 유틸 | `pack`/`unpack`/`similarity`를 `sqlite_memory`에서 공용 모듈로 먼저 분리한다. 두 벌로 복사하지 않는다 |
| 임베더 | 기존 HttpEmbedder(bge-m3) 재사용. **서술 카드에만** 호출한다 |
| 질문 임베딩 공유 | 보류. BM25가 1차이므로 턴당 임베딩은 리랭킹용 1회이고, 부담이 되면 그때 skillbook 조회를 별도 step으로 분리한다 — `MemoryService.recall` 시그니처를 지금 건드리지 않는다 |
| 기억과의 분리 | 책 주입·pull 결과는 메모리 레시피에 섞지 않는다(`plan_from_events` 제외). 과거 풀이와 책 지식은 수명주기와 신뢰 근거가 다르다 |
| 민감 표기 | 🔒 등 민감 표기가 붙은 행은 카드·색인 양쪽에서 제외한다. 원 스펙이 "LLM 경로 차단"을 명시한 지식이 책장을 우회로로 삼으면 안 된다 (1호 스킬북 실측 15행) |
| 색인 메타 | `embedder_model`·`dimension`·`format_version` 기록, 기동 시 불일치면 전체 재색인. 카드 `content_hash` 동일하면 재임베딩을 건너뛴다 |
| 재색인 | 기동 시 1회 + 수동 트리거 |
| 주입 예산 | **총 문자 수가 하드 상한**(2,000자)이고 카드 수는 그 안에서 채운다. 초안의 "카드 3장 + 2,000자"는 자기모순이었다 — 서술 카드 상위 3장 합계가 3,061자다. 카드를 절단하지 않는다(규칙 카드의 "위반 시 증상"이 잘리면 설득력이 사라진다). 예산 때문에 빠진 장수를 계측에 남긴다 |
| 중복 접기 | 선정 카드 쌍 내적 ≥ 0.95 → 상위 점수만 (MemoryService merge_threshold와 같은 수법) |
| locale | manifest에 locale이 있으면 세션 locale 일치만 검색, 없으면 전 locale 대상 |
| 한국어 토큰화 | 질문에서 영숫자·언더스코어 덩어리와 한글 덩어리를 경계 분리해 FTS5 질의를 조립한다. 형태소 분석기를 두지 않는다. 조사가 붙은 한국어 질의는 prefix 질의로 완화하고, 효과는 실측으로 정한다 |
| 실패 시 동작 | 책장이 죽어도 턴은 산다 — 임베딩·저장소 오류는 삼키고 WARNING, 빈 결과로 진행 (MemoryService 동일 원칙). 임베더가 죽어도 **BM25 경로는 구조상 그대로 동작한다** |
| 계측 | memory 이벤트와 같은 방식으로 recall 결과(book/card id, BM25 점수, 리랭킹 여부)를 SSE·metadata에 기록. **검색 0건도 기록한다** — 비어 있는 책이 다음 저술 대상이라는 신호다. grounding metadata에 책 주입 여부를 남긴다 |

### 한계 (정직하게)

**책 품질은 책임지지 않는다.** 틀린 책이면 틀린 지식이 주입된다. 저술은 사용자 몫이다.

**청킹 품질도 저술에 달렸다.** 경계 선언이 없거나 잘못되면 검색 정확도와 주입 효율이
같이 떨어진다. 그래서 등록 보고가 설계의 일부다.

**확신에 찬 오해는 여전히 뚫린다.** push는 질문에 드러난 무지만, pull은 모델이
인지한 무지만 잡는다. 모델이 모르는 걸 모르는 채 질문 토큰에도 안 걸리면 못 잡는다.

**근거 집합 희석.** 책 수치가 많아질수록, 모델이 지어낸 값이 우연히 책의 수치와
일치해 grounded로 통과할 확률이 오른다. ADR-034 2단계 임계값 분석 시 책 주입
턴과 미주입 턴의 분포를 구분해 봐야 한다(계측 항목의 주입 여부 플래그가 그 근거다).

### 인수 기준

```
SKB-AC-1   책 디렉터리를 드롭하고 등록하면 카드가 검색된다
SKB-AC-2   디렉터리를 지우고 등록하면 그 책의 카드가 색인에서 통째로 사라진다
SKB-AC-3   content_hash가 같은 카드는 재등록 시 임베딩 호출이 발생하지 않는다
SKB-AC-4   card_unit: row 장은 표 1행이 카드 1장이 되고, card_key 컬럼이 없는 표는 카드가 되지 않는다
SKB-AC-5   card_unit: section 장은 ## 절 1개가 카드 1장이 된다
SKB-AC-6   표 행 카드 본문에 절 제목이 맥락으로 붙는다
SKB-AC-7   선언이 없는 장은 절 단위로 색인되고, 등록 보고에 "선언하면 N장"이 남는다
SKB-AC-8   임베딩 호출은 서술 카드 수만큼만 발생한다 (표 행 카드에는 발생하지 않는다)
SKB-AC-9   식별자 질의(OngoingFlag·s6a_auth_timeout)는 BM25 상위에 해당 카드를 올린다
SKB-AC-10  민감 표기 행은 카드와 색인 양쪽에서 제외된다
SKB-AC-11  주입은 총 문자 수 상한을 넘지 않고, 예산으로 빠진 장수가 계측에 남는다
SKB-AC-12  내적 ≥0.95인 쌍둥이 카드는 한 장만 주입되고 다음 순위가 올라온다
SKB-AC-13  push 주입 카드의 수치를 답변이 인용하면 grounded로 계수된다 (채널 접두 회귀)
SKB-AC-14  임베더가 죽어도 턴은 200으로 완료되고 BM25 주입은 계속 동작한다
SKB-AC-15  검색 0건도 계측에 기록된다
— 이하 pull 단계 (push 이후 착수)
SKB-AC-16  skillbook_search는 별도 step에서 처리되고 QueryForge로 전달되지 않는다
SKB-AC-17  pull 결과 카드의 수치를 인용하면 grounded로 계수된다
```

### 함께 갱신할 사항

prompts ko·ja(skillbook 확인 지시), docs/API.md(skillbook 이벤트·metadata),
demo(주입 카드 표시 여부는 UI 선택).

**형식 계약의 주인은 책장이다.** 모든 책이 지켜야 하는 계약은 이 ADR과 단일 출처로
묶는다. 1호 스킬북에 딸린 `FORMAT.md`는 그 책의 저술 노트이며, 1호 스킬북에는
`card_unit` 선언 21줄을 더하면 되고 본문은 바뀌지 않는다.

**견본과 저술 가이드는 책장 리포에 둔다** (`docs/skillbook/`). 형식이 바뀌면 파서도
바뀌므로 같은 커밋으로 움직여야 하고, 견본이 그대로 인수 기준의 회귀 픽스처가 된다
(`example-book/` — 카드 13장: 서술 3장, 표 행 10장, 🔒 1행과 `card_key` 없는 메타 표가
제외되는 경로까지 포함). 소비자가 둘 이상이 되면 그때 분리한다 — 지금 분리하면
버전 짝을 맞추는 동기화 비용만 생긴다. **실제 책은 리포에 두지 않는다**: 운영
데이터이므로 책 디렉터리를 마운트해 등록한다.
---

## ADR-038 — 대화 영속화: 세션 TTL은 실행 자원만 거둔다

**상태**: `ACCEPTED` (2026-12-14 — 구현·테스트 완료)

### 맥락

graphio 화면에서 질문한 뒤 다른 화면에 갔다 돌아오면 대화가 이어지지 않는다(2026-12-14 사용자 보고).
DataLens 쪽 원인은 셋이다.

1. **세션이 프로세스 메모리에만 있다.** `InMemorySessionStore` 는 dict 하나다. 컨테이너 재시작·재배포에서
   모든 대화가 사라진다. ADR-008 은 "재기동 시 이력 보존이 필요하면 SQLite 구현체를 활성화한다"고 했지만
   구현체가 없다.
2. **TTL(30분)이 대화 자체를 지운다.** 30분 쉬면 `turn_state`(대화 이력)·`dataset_lineage` 까지 함께
   사라지고, 그 session_id 로 오는 다음 질문은 `DL_SESSION_NOT_FOUND` 다. 클라이언트가 새 세션을 만들어
   이어 붙이면 모델은 앞 대화를 모른다.
3. **대화를 다시 받아 갈 API가 없다.** 클라이언트가 session_id 를 지니고 있어도 지난 문답을 다시 그릴
   수단이 없다. 세션 목록·사건별 조회도 없다.

TTL이 지키려던 것은 대화가 아니라 **QueryForge Application Session 과 그 데이터셋**(상류 자원)이다.
두 수명이 한 객체에 묶여 있어 자원을 거두려면 대화까지 버려야 했다.

### 결정

**수명을 둘로 나눈다.**

| 층 | 내용 | 저장 | 수명 |
|---|---|---|---|
| 대화(conversation) | session_id·locale·client_ref·만든 시각·턴 목록(질문·답·모드·시각·request_id) | SQLite (`memory.sqlite3` 의 새 테이블) | 보존 기간(기본 30일) 또는 명시적 DELETE 까지 |
| 실행 상태(runtime) | queryforge_session_id·active_dataset_id·active_table·active_period·dataset_lineage·expanded_tools·진행 중 턴 표시 | 프로세스 메모리 (지금 그대로) | 유휴 TTL(기본 30분) — 만료 시 QueryForge 세션을 반납 |

- **유휴 만료는 실행 상태만 거둔다.** QueryForge 세션 반납(`release_application_session`)과 메모리 정리는
  지금과 같고, 대화 행은 남는다.
- **만료된 대화로 질문이 오면 되살린다.** 404 대신 대화 행에서 `turn_state` 를 다시 채운 새 실행 상태를
  만들고, QueryForge 세션은 다음 도구 호출 때 새로 묶인다(지금의 지연 바인딩 그대로). 데이터셋 계보는
  **되살리지 않는다** — 반납된 QueryForge 세션의 dataset_id 를 모델이 재사용하면 `DATASET_NOT_FOUND` 로
  헛돈다. 대신 응답 `metadata.resumed=true` 와 세션 컨텍스트에 "이전 조회 결과는 다시 조회해야 한다"를 싣는다.
- **재시작 뒤에도 같다.** 메모리에 없고 SQLite 에 있으면 되살린다.
- `DL_SESSION_NOT_FOUND` 는 **한 번도 없었거나, DELETE 됐거나, 보존 기간이 지난** 세션에만 낸다.

**대화에 저장하는 것.**

- 사용자 턴: 모델에게 실제로 보낸 원문(이력 재구성용 — 기존 `HISTORY_USER_MAX_CHARS` 절단 규칙 그대로)과
  **화면 표시용 질문**(`lab.question_of` 와 같은 규칙으로 graphio 포장에서 `[질문]`/`운영자 질문:` 을 뽑은 것).
  graphio 메시지는 10~14K자 포장이라 화면 복원에 원문을 쓰면 안 된다.
- 어시스턴트 턴: 사용자에게 간 최종 답(evidence 모드는 graphio 판정이 오면 그 `final`), 모드, warnings 코드,
  dataset 참조(id·row_count — 표시용, 재사용용 아님).
- 저장 상한: 대화당 턴 수는 `HISTORY_STORE_LIMIT`(24)를 넘는 것도 남긴다(화면 복원용). 모델에 싣는 양은
  지금처럼 `history_items` 가 정한다.

**API (추가·변경).**

| 메서드·경로 | 내용 |
|---|---|
| `POST /v1/sessions` | 본문에 선택 `client_ref`(최대 128자, 예: graphio 사건 ID `IX…`·`EVT-…`)를 받는다. 응답에 그대로 돌려준다 |
| `GET /v1/sessions?client_ref=…&limit=…` | 대화 목록(최근 순): session_id·client_ref·locale·턴 수·마지막 질문 시각·첫 질문 앞부분·상태(`active`/`idle`) |
| `GET /v1/sessions/{id}` | 대화 메타(위 항목) |
| `GET /v1/sessions/{id}/turns?after=…&limit=…` | 턴 목록 — 화면 표시용 질문·최종 답·시각·모드·warnings·dataset 참조 |
| `POST /v1/sessions/{id}/messages` | 만료된 대화도 받는다(위 "되살린다"). 응답 `metadata.resumed` |
| `DELETE /v1/sessions/{id}` | 실행 상태 정리 + **대화 행 삭제**(지금과 같은 의미 — 지운다) |

`client_ref` 는 클라이언트가 session_id 를 잃어도 "이 사건의 대화"를 찾게 하는 열쇠다. DataLens 는 그 값을
해석하지 않는다(문자열 일치만).

**보존.** `DATALENS_CONVERSATION_RETENTION_DAYS`(기본 30)·`DATALENS_CONVERSATION_MAX`(기본 2000) 중 먼저
닿는 쪽으로 오래된 대화부터 지운다. 정리는 지금의 `reap_expired` 주기에 얹는다. 메모리 기능(`DATALENS_MEMORY_ENABLED`)이
꺼져 있어도 대화 저장은 동작한다 — 같은 SQLite 파일·볼륨을 쓰되 기능 스위치는 따로 둔다
(`DATALENS_CONVERSATION_STORE=sqlite|memory`, 기본 sqlite).

### 대안

| 대안 | 기각 이유 |
|---|---|
| TTL만 늘린다(예: 24시간) | 재시작에 여전히 사라지고, QueryForge 세션·데이터셋을 하루 동안 붙잡는다 |
| 세션 전체(실행 상태 포함)를 SQLite 에 | 반납된 QueryForge 세션 id·dataset_id 가 되살아나 모델이 없는 데이터셋을 가리킨다 |
| 클라이언트(graphio)만 이력을 보관 | 화면은 복원돼도 DataLens 모델은 앞 대화를 모른다 — "이어지지 않는다"가 그대로 |
| Redis 등 외부 저장소 | ADR-008 과 같은 이유(폐쇄망 구성요소 증가) |

### 결과

- 단일 워커 전제(ADR-004)는 그대로다. SQLite 는 WAL 로 열고 쓰기는 턴 끝 1회 + 생성·삭제다.
- 대화 원문이 디스크에 남는다. 이미 `agent_traces`·`evidence_turns` 가 같은 파일에 원문을 두고 있으므로
  새 위험 범주는 아니지만, 보존 기간 설정을 문서(DEPLOYMENT.md)에 적는다.
- graphio 는 `client_ref` 와 목록·턴 API로 화면 복원을 구현해야 한다 — `docs/GRAPHIO-SESSION-HANDOFF.md`.

### 인수 기준

```
CONV-AC-1  턴이 끝나면 대화 행과 턴 행이 SQLite 에 남는다 (질문 표시문·최종 답 포함)
CONV-AC-2  유휴 TTL 이 지나면 QueryForge 세션은 반납되고 대화 행은 남는다
CONV-AC-3  만료된 session_id 로 온 질문은 200 으로 답하고 metadata.resumed=true, 이전 턴이 모델 이력에 실린다
CONV-AC-4  되살린 세션의 dataset_lineage 는 비어 있다
CONV-AC-5  프로세스를 다시 만든 뒤(새 앱 인스턴스, 같은 DB 파일)에도 3·4가 성립한다
CONV-AC-6  DELETE 뒤에는 목록·턴 조회·질문 모두 DL_SESSION_NOT_FOUND
CONV-AC-7  GET /v1/sessions?client_ref=X 는 그 값으로 만든 대화만 최근 순으로 준다
CONV-AC-8  graphio 포장 메시지의 턴 조회 결과에 원문이 아니라 표시용 질문이 나온다
CONV-AC-9  보존 기간·개수 상한을 넘은 대화는 정리 주기에 지워진다
CONV-AC-10 DATALENS_CONVERSATION_STORE=memory 이면 지금 동작과 같다(회귀 방지)
```

---

## ADR-039 — 답변 형식 기본값: 질문 맞춤 길이·첫 문장 직답·언어별 문체 지침

**상태**: `ACCEPTED` (2026-12-14 — 사용자 지시로 구현·테스트 완료, 운영 컨테이너 반영은 재빌드 후)

### 맥락

graphio 화면의 AI 답이 "정형적이고 딱딱하다"(2026-12-14 사용자). 최종 대상은 일본(비즈니스 일본어)이다.
lab(프롬프트 실험)으로 실제 graphio 질문을 다시 보내 포장을 한 조각씩 바꿔 실측했다
(gemma4:12b, 증거팩 질문 ko 3종·ja 4종 × 변형 5종, 일반 질의 ko 2·ja 4종).

| 변형 | 내용 | 평균 답 길이 ko / ja |
|---|---|---|
| V0 | 지금 그대로 (DataLens `[답변 형식]` = 6~15문장, 결론→근거→영향→조치) | 644자 / 630자 |
| V1 | `[답변 형식]` 만 질문 맞춤 길이 + 첫 문장 직답 어순 | 491자 / 386자 |
| V2 | V1 + 말투 지침(ko 합쇼체 / ja ビジネス日本語) | 512자 / 434자 |
| V3 | V2 + graphio 규칙 다이어트(아래 graphio 요청) | 376자 / 402자 |
| V4 | V3 + ja 지시문 전체를 일본어로 (ja 만) | — / 410자 |

- "왜 끊겨?"(구어 한 마디)에 V0 은 14문장 보고서(결론·과거 비교·시각·영향·조치)를 냈다. 원인은 DataLens 가
  끼우는 `[답변 형식]` 의 **고정 순서·최소 6문장**과 graphio 의 "함께 말한다" 지시였다.
- 오타·한영 전환 오타("rkdlqwk"=가입자)는 V0 에서도 정확히 알아들었다 — 별도 보정 불필요(1차 실측).
- DataLens 추가 지시(prompt_extra)로 말투만 넣는 방법은 증거팩·일반 질의 모두 효과가 거의 없었다
  (약 2만 자 프롬프트 앞부분에 묻힌다). 지시는 **graphio 메시지 안, 답 형식 자리**에 있어야 먹힌다.
- ja 답에 한국어 지시가 새어 나왔다: 「影響加입者」(V0 원 기록·V2 1건), 「〜ことが有力です」「算出不可能です」
  같은 직역투, 「今日/本日」 혼용. 구역을 일본어로 쓰고 바꿔 쓰기 예시를 주자 「〜しております」
  「〜と考えられます」「ご確認ください」로 옮겨 갔다.
- graphio 검증기(재현)가 버린 줄은 늘지 않았다(V1·V2 ja 의 1건은 `R-48` 규칙 번호를 수치로 본 재현기의
  `suspect` — graphio 는 식별자로 가려 통과시킨다).

**최종 확인(실제 반영 문구 F · graphio 요청까지 FG, 같은 질문 7종)**: F 평균 ko 491자 / ja 402자(V0 644 / 630),
버림 0. ja 답 첫 문장이 「〜が原因である可能性が高いと考えられます」로 바뀌었다(바꿔 쓰기 예시가 그대로 먹혔다).
FG 는 ko 366자 / ja 391자 — 단 ko 1건에서 규칙 3 완화 뒤 「…때문입니다」 줄이 검증기에 버려졌다(graphio 요청서 G2 단서).

### 결정

`answer_style` 기본값과 구역 문구를 바꾼다(DataLens 가 바꿀 수 있는 유일한 포장 조각).

- 길이: `min_sentences` 6→**2**, `max_sentences` 15→**10**. 문구는 "범위 안에서 질문에 맞는 길이로 —
  짧은 구어 질문은 짧은 쪽, 설명 요청은 필요한 만큼".
- 어순: ① 첫 문장에서 질문에 직답(결론 + 가장 결정적인 근거 하나) ② 판단 근거 ③ 묻지 않은 영향·조치·과거
  비교는 꼭 필요한 것만 한 문장.
- 말투(`guide`, 기본 켬 · 설정 화면 스위치): ko 합쇼체 통일·번역투 금지 / ja ビジネス日本語 です・ます 통일,
  직역투 바꿔 쓰기 예시(「〜ことが有力です」→「〜が原因である可能性が高いと考えられます」 등), 한글 혼입 금지.
- **ja 요청이면 구역 전체를 일본어로 쓴다**(표지 `[답변 형식]` 만 한국어 — graphio 계약).
- 목록·굵게는 항목 셋 이상일 때만, 제목 금지.
- runtime.json 에 옛 기본값(6·15·제한 없음·마크다운·추가 지시 없음)이 **그대로** 저장돼 있으면 새 기본값으로
  올린다(`upgrade_stored`). 사용자가 바꾼 값은 그대로 둔다.

graphio 쪽 포장(규칙·요약 줄·ja 지시문)은 DataLens 가 고치지 않는다 — 검증기와 짝이다.
측정 근거와 함께 `docs/GRAPHIO-SESSION-HANDOFF.md` §7 로 요청한다.

### 인수 기준

```
STY-AC-1  기본 구역: 2~10문장 · 첫 문장 직답 어순 · 합쇼체 · 제목 금지 (tests/i16/test_answer_style.py)
STY-AC-2  ja 요청이면 구역 문구가 일본어이고 ビジネス日本語·ご確認ください·ハングル禁止 를 담으며 한국어 지시가 없다
STY-AC-3  guide=false 면 어순·말투 줄만 빠진다
STY-AC-4  저장된 옛 기본값 스냅샷은 새 기본값으로, 사용자 값은 그대로 불러온다
STY-AC-5  구역 밖 글자는 한 바이트도 바뀌지 않는다(기존 시험 유지)
```

### 최종안 확인 (2026-12-14, 같은 질문 7종 — 반영 코드의 `block()` 출력을 그대로 끼워 lab 실행)

| 변형 | 평균 답 길이 ko / ja | 검증기 버림 | 한글 혼입(ja) |
|---|---|---|---|
| V0 지금 그대로 | 644 / 630자 | 0 | 원 기록 1건 |
| **F 이 ADR 반영안(DataLens 만)** | **491 / 402자 (−24% / −36%)** | **0** | **0** |
| FG F + graphio 요청안(§7 G1·G2, ja 는 G3) | 366 / 390자 | ko 1 (「…때문입니다」 — 재현기 기준) | 0 |

- ja F 4건 모두 첫 문장이 「〜が原因である可能性が高いと考えられます」로 시작했고, 「算出できておりません」
  「本日」 통일 등 바꿔 쓰기 예시가 그대로 먹혔다. ko F 는 「~해 주십시오」 합쇼체로 맺었다.
- **남은 한계**: 「왜 끊겨?」에도 과거 비교·발생 시각을 덧붙이는 습관은 F 에서 남았다(ko 11문장 452자).
  끝 요약 줄의 지시와 모델 성향이 원인으로, graphio 쪽 G1 과 모델 비교(qwen3.5 등)가 남은 수단이다.
- 일반 질의(agent)는 graphio `[답 언어]` 구역 안에 ビジネス日本語 한 줄을 넣자(§7 G4) 「簡単に」 질문이
  488자 목록·굵게 → 180자 3문장으로 바뀌었다. DataLens prompt_extra 로는 변화가 없었던 것과 대조된다.

---

## ADR-040 — 여는 표지가 빠진 생각 블록 잔재(`thought\n<channel|>`)를 거른다

**상태**: `ACCEPTED` (2026-12-14 — 사용자 승인 · 구현·테스트 완료)

### 맥락

graphio 세션이 "gemma4 가 첫 시도에 「thought\n<channel|>」만 내 재시도로 208초까지 걸렸다"고 보고했다(2026-12-14).
DataLens 기록으로 확인한 사실:

- trace 225(2026-12-14 05:19, agent·ko): schema 1회 뒤 **최종 답이 `thought\n<channel|>` 18자**였다
  (completion 137토큰 · visible 18자 · thinking 청크 0). 이 값이 그대로 답으로 나갔고 대화 이력에 들어가
  다음 두 턴(trace 226·227)의 assistant 이력으로 다시 실렸다. 턴 전체 138초(no-query 되묻기 포함).
- trace 106(2026-11-11, agent·ko): 같은 모양의 최종 답. trace 183(2026-11-11): 도구 호출 단계의 본문에 같은 잔재
  (도구 호출이 있어 답으로는 나가지 않았다). — 한 번의 사고가 아니라 **반복되는 출력 모양**이다.
- 원인: 지금 필터(`strip_thought_blocks`, `ThoughtStreamSanitizer`)는 여는 표지 `<|channel>thought` 가 있어야
  블록으로 본다. Ollama 가 여는 표지(특수 토큰)를 본문에서 떨군 채 `thought\n` 과 닫는 표지 `<channel|>` 만
  남기면 필터를 그대로 통과한다. 그 결과 "빈 답"이 아니라 "18자짜리 답"이 되어 빈 출력 재시도도 타지 않는다.

### 결정

- 본문 **맨 앞**(앞 공백 무시)이 `thought` + 줄바꿈 또는 `thought<channel|>` 로 시작하면, 여는 표지가 떨어진
  생각 블록으로 보고 닫는 표지 `<channel|>` 까지 지운다. 스트림 필터는 판정이 날 때까지 앞 몇 글자를 붙잡는다.
- 지우고 남은 본문이 비면 기존 빈 출력 경로(`LLMEmptyResponse` → 빈 출력 재시도 → 도구 없는 답)를 그대로 탄다.
  새 재시도 경로는 만들지 않는다.
- 본문 중간의 `thought`, `thoughtful` 같은 낱말, 닫는 표지가 없는 경우는 건드리지 않는다(오탐 방지).

### 인수 기준

```
THK-AC-4  "thought\n<channel|>최종 답" → "최종 답" (strip·스트림 모두)
THK-AC-5  청크가 "tho" / "ught\n" / "<chan" / "nel|>답" 으로 쪼개져 와도 "답"만 흘린다
THK-AC-6  "thought\n<channel|>" 만 온 응답은 LLMEmptyResponse 로 처리된다(빈 출력 재시도)
THK-AC-7  "thoughtful 한 답" · 본문 중간의 "thought" · 닫는 표지 없는 "thought\n…" 은 그대로 둔다
THK-AC-8  기존 THK-AC-1~3 유지
```

---

## ADR-041 — 대화 이력: 지난 질문은 질문만, 창은 개수가 아니라 글자 예산, 넘치면 앞부분 요약

**상태**: `ACCEPTED` (2026-12-14 — 사용자 승인 · 구현·테스트 완료 · 운영 컨테이너 반영 · HIS-AC-5 재실측 통과)

### 맥락

graphio 가 증거팩·일반·데이터 질문을 한 세션으로 묶자(graphio 2단계, 2026-12-14) "일반 질문이 2~3개 끼면
history_items 6개 창 밖으로 앞 턴이 밀린다"는 문제가 드러났다. 사용자 요청: 최근 n개가 아니라 **세션 안의 대화는
함께 가거나, 앞 대화 정보를 전달하거나, DB 에서 찾을 방법이라도** 줄 것. 6개 제한은 성능 때문이었을 것.

지금 방식(agent 모드): 최근 6항목(3턴). 지난 user 항목은 graphio 원문(약 7,700자)이라 `_history_content` 가
**끝 600자만** 싣는데, graphio 가 질문을 맨 끝에 두면서 그 600자는 대부분 `[답 언어]`·`[단위 표기]` 규칙문이다.
즉 지난 턴마다 규칙문 꼬리 600자를 싣느라 창이 좁았다.

Ollama 프롬프트 캐시는 gemma4 에서 부분 재사용이 되지 않았다(같은 9.5K 토큰 앞부분 + 마지막 줄만 바꿈 →
37초 → 46초 전부 다시 평가). **이력 토큰은 매 턴 그대로 시간이다**(이 Mac 의 12b 로 약 200토큰/초).

### 실측 (2026-12-14, gemma4:12b, lab · agent 모드 · 실제 graphio 메시지 틀에 10턴 대화 뒤 앞 턴을 묻는 질문)

| 변형 | 내용 | 정답 ja 3문항 / ko 2문항 | 프롬프트 토큰(ja) |
|---|---|---|---|
| V0 지금 | graphio 원문 user 항목 · 최근 6항목 | **0/3 · 0/2** | 8,349~8,427 |
| V1 | 지난 user 항목은 **질문만** · 20항목(10턴) 전부 | **3/3 · 2/2**¹ | **7,555~7,563** |
| V2 | 질문만 · 최근 6항목 + 앞 7턴 요약(질문 80자·답 120자) | **3/3** · — | 7,558~7,566 |

¹ ko P1 은 「원인을」→「원인은」 한 글자가 바뀐 인용.

- V0 은 "처음 질문"에 8번째 질문을 댔고, 2번째 턴에 사용자가 알려 준 보고 대상·기한을 "자료에 없다"고 답했다
  (이 답이 no-query 되묻기를 불러 118초). V1·V2 는 모두 맞혔다.
- **V1 이 10턴 전부를 싣고도 V0(3턴)보다 약 800토큰 적다** — 규칙문 꼬리를 질문으로 바꾼 효과.
- "지금까지를 3줄로" 요약 질문은 V1·V2 가 앞 턴(영향 도메인 discogs·kdreams)까지 담았고 V0 은 담지 못했다.
- 답 시간은 V1·V2 가 V0 과 같거나 짧았다(이상값 71·79초는 재시도 없음 — 같은 시각 다른 Ollama 사용으로 추정).

### 결정

1. **지난 user 항목은 질문만 싣는다**(agent 모드). 질문은 `display_question`(graphio 가 주면) → 표지로 찾은 질문
   (`question_of`) 순. 표지가 없는 직접 질문은 지금처럼 원문(1,200자 넘으면 꼬리)이다. 지금 메시지는 그대로 전부 싣는다.
2. **창은 개수가 아니라 글자 예산**: 최신부터 거꾸로 `history_chars`(기본 8,000자, 설정 화면에서 조정) 안에서
   세션 이력을 싣는다. 저장 상한 `HISTORY_STORE_LIMIT` 24 → 40. 26b 운영 기준으로는 예산을 더 올릴 수 있다.
3. **예산·저장 상한을 넘친 앞부분은 요약 한 덩어리**로 싣는다: 대화 저장소(ADR-038)에서 그 세션의 앞 턴을
   "번호. Q(80자) / A(120자)" 줄로(최대 20줄, LLM 호출 없음). V2 가 V1 과 같은 정답률을 냈다.
4. evidence 모드는 바꾸지 않는다(첫 턴 증거팩 원문이 이력에 있어야 한다 — graphio compact_turns 와 짝).
5. **DB 조회 도구(`conversation_lookup`)는 이번에 넣지 않는다.** 도구 정의 토큰과 도구 단계(12b 에서 1단계 약
   40초)가 들고, 1~3 으로 이번 실측 질문이 모두 풀렸다. 요약에 없는 세부를 되묻는 실패가 보이면 다시 연다.

### 대안

- 개수만 6 → 24 로 올림: 지금 원문 꼬리 600자 × 24 = 이력만 약 1.5만 자(약 6천 토큰, 12b 에서 +30초). 기각.
- LLM 으로 앞 대화를 요약: 턴마다 LLM 호출 1회가 더 든다. 줄 요약(V2)으로 충분했다. 기각.

### 함께 본 것 (이 ADR 범위 밖)

- V0 P2 의 「確認することができません」이 no-query 되묻기(`_GAVE_UP_PHRASES`)를 불렀다. 화면·대화로 답해야 하는
  질문에서 정당한 "자료에 없다"도 되묻기 대상이 된다 — 턴 시간이 두 배가 된다. 별도 계측 대상.

### 인수 기준

```
HIS-AC-1  agent 모드 이력의 지난 user 항목은 질문만이다(graphio 표지·display_question), 표지 없는 질문은 지금과 같다
HIS-AC-2  이력은 최신부터 history_chars 안에서 싣고, 예산을 넘는 항목은 싣지 않는다(항목 중간을 자르지 않는다)
HIS-AC-3  창 밖 앞 턴은 대화 저장소에서 "번호. Q / A" 요약 한 덩어리로 실린다(최대 20줄), 대화 저장소가 memory 면 생략
HIS-AC-4  evidence 모드 이력은 지금과 같다
HIS-AC-5  lab 재실측: 10턴 뒤 앞 턴 질문 ja 3·ko 2 정답, 프롬프트 토큰이 V0 이하
```

**HIS-AC-5 재실측 (2026-12-14 15:54, 배포 컨테이너 · V0 과 같은 graphio 원문 이력 · 화면 기본 설정)**: ja 3/3 · ko 2/2
정답(ko P1 은 V1 과 같은 한 글자 변형 인용), 프롬프트 7,555~7,675토큰(V0 8,349~8,444), 답 시간 25~47초(V0 37~118초).
"요약해 달라"(P4)는 앞 턴의 영향 도메인까지 담았다.

---

## ADR-042 — agent 프롬프트 다이어트: 필요한 것만 싣고 나머지는 요청하게 + 데이터 용어 사전

**상태**: `ACCEPTED` (2026-12-14 승인·구현 — lab 실측 56회, QF ADR-035 와 함께)

### 맥락

사용자 목표(2026-12-14): DataLens 는 데이터와 결과를 다 주고 LLM 은 **판단만** 한다. 「모른다·알 수 없다·확인할 수
없다」 없이, 여러 데이터를 조합해 명확한 결론을 내야 한다. 또 프롬프트가 크면 느리다 — gemma4 는 프롬프트 캐시가
부분 재사용되지 않아(12-14 실측) **단계마다 프롬프트 전체를 다시 읽는다**(이 Mac 의 12b 약 200토큰/초).

실측(gemma4:12b, 정답을 QueryForge 로 직접 확정한 DB 질문 7종 × 2회 · ko/ja · graphio 화면 포장 1종 포함):

| 배치 | 내용 | 건수 정답 | 회피 답 | 평균 시간 | 프롬프트(마지막 단계) |
|---|---|---|---|---|---|
| L0 지금 | QueryForge 사용 설명 전체(4,619자) | **4/14** | 1 | 84초 | 7~15K 토큰 |
| L1 | 사용 설명을 `get_tool_spec` 응답으로 옮김(핵심 737자) | 3/14 · 도구 한도 초과 3 | 2 | 116초 | — |
| L1G | L1 + 데이터 용어 사전(약 800자) | 10/14 | **0** | 130초 | 11.6~14.5K |
| **L2** | L1G + 도구 정의를 목록에 펼치지 않음 · 앞 단계 schema 결과 요약 · 바뀌는 세션 정보는 맨 뒤 | **11/14** | **0** | **90초** | **6.7~7.6K** |

실패 원인(단계 기록):
- **업무 용어를 모른다**(L0·L1 의 주원인): 「호 시도」를 핸드오버(HO)로 알고 `PM_COR_HO_PAIR_CP_1M` 을, 「切断」을
  DISCONNECT·OPR_STATUS 로 찾았다 — 표를 9번 뒤지다 되묻거나, 틀린 수를 단정했다(「0件です」).
- **사용 설명만 빼면** 조회 규칙을 몰라 단계가 늘고 도구 한도(12회)에 3번 걸렸다 → 용어 사전이 그 자리를 메운다.
- 펼쳐진 query 정의(약 1.25만 자)와 앞 단계 describe_table 결과(70개 컬럼·설명, 약 1.2만 자)가 **이후 모든 단계에서
  다시 읽혔다**(기록상 한 턴 5만 자). L2 는 이 둘을 걷어 프롬프트를 절반으로 줄였고 정답률도 올랐다(Q5·Q6 는 L2 만 맞힘).
- 남은 오차: 성공률을 손으로 나눠 98.8~98.93%(정답 98.98·99.05·99.09%). 범위 「17:09〜17:10」을 끝 미포함으로 읽은
  답 1건(475,921 = 17:09 한 분).

### 결정

agent 모드 지시문·도구 맥락을 L2 로 바꾼다. **언제·얼마나 실을지는 DataLens 가, 내용의 정본은 QueryForge 가** 갖는다.

**역할 분담**

| 무엇 | 정본 | DataLens 가 하는 일 |
|---|---|---|
| 도구 사용 규칙 | QueryForge `guide`(QF ADR-035, level index·brief·full) | 받아서 시점에 맞게 싣는다 |
| 업무 용어 사전 | QueryForge Domain Pack `glossary`(설명 오버레이 YAML) | locale 표기로 받아 매 요청에 싣는다 |
| DataLens 고유 규칙(답변 방식·근거 없는 서술 금지·기억 활용) | DataLens `prompts/` | 그대로 |
| 시점·분량 정책 | DataLens 런타임 설정 | 아래 1~5 |

**공통 모듈** `datalens/infrastructure/tool_guide.py`(포트 `ToolGuidePort`):
- 기동 시 `GET /guide` 로 index·brief·full 과 glossary(ko·ja)를 받아 캐시한다. `guide_version` 이 바뀔 때만 다시 받는다
  (QueryForge 의 `schema` 응답 또는 주기 확인).
- QueryForge 가 응답하지 않으면 마지막 캐시, 그것도 없으면 이미지에 묶인 스냅샷으로 동작한다(답을 막지 않는다).
- agent·lab·설정 화면이 같은 모듈을 쓴다. 이 모듈 밖에서 QueryForge 규칙 문구를 들고 있지 않는다
  (`prompts/*/system.txt` 의 파티션·기간·인자·결과 읽기 절을 지운다).

**싣는 시점(DataLens 정책, 런타임 설정으로 조절)**

1. 매 요청: DataLens 핵심 지시문 + `guide(index, all)` + glossary. 기본값. 26b 처럼 여유가 있으면 `brief, essential` 까지
   늘릴 수 있게 설정 `guide_level_always`(index|brief)를 둔다.
2. 모델이 `get_tool_spec(name)` 을 부르면 `guide(full, [name])` 을 돌려준다. 모델이 규칙을 받지 않고 도구를 바로 불러
   인자 오류가 나면 그 도구의 `brief` 를 오류 응답에 붙인다(안전망).
3. 받은 정의는 **도구 목록에 펼쳐 두지 않는다**(그 턴 대화에만 남는다). 정의의 깊은 설명·제목은 뺀다.
4. 앞 단계의 schema 결과는 다음 단계부터 **요약본**(컬럼 이름:타입, 파티션 키·보유 구간)으로 싣고 "더 필요하면 다시 요청"
   을 붙인다. 마지막 도구 결과와 query 결과(수치)는 그대로다.
5. 매 요청 바뀌는 세션 정보(now·today·datasets)는 **질문 바로 앞**으로 옮긴다 — 캐시가 되는 서버에서 앞부분이 재사용되게.

**구현(2026-12-14)**
- `ports/tool_guide.py`(`ToolGuidePort`) · `infrastructure/tool_guide.py`(`QueryForgeToolGuide`): `GET /guide` 를 brief+glossary(ko·ja)
  와 full 로 받아 합친다. `tool_guide_refresh_seconds`(300) 마다 다시 받고, 실패하면 그 간격 동안 다시 두드리지 않는다.
  받은 안내는 `tool_guide_cache_path`(`/var/lib/datalens/tool_guide.json`, 볼륨)에 남기고, 그것도 없으면
  `prompts/tool_guide.snapshot.json`(도구 안내만, 용어 사전 없음)으로 동작한다.
- `prompts/<locale>/system.txt` 는 DataLens 고유 규칙만 남겼다(ko 5.8KB → 2.8KB): 답변 방식 · 근거 없는 서술 금지 ·
  **[결론]**(새로 — 결론 단정, 「확인할 수 없다」는 조건을 바꿔도 0행일 때만) · 기간 해석(상대 날짜) · 데이터셋 재사용(세션 목록) ·
  기억 활용(회상 힌트와 함께만 실림) · 오류 처리. 파티션 · 데이터가 없을 때 · 스키마 탐색 · query 인자 · 결과 읽기는 QF guide 로 갔다.
- 런타임 설정 `guide_always`(agent 기본 index | brief). summary·full 도구 단계는 전체 규칙을 함께 싣는다.
- lazy 도구 목록 설명은 guide summary, get_tool_spec 응답은 `usage_rules`(full) + 깊은 설명을 뺀 입력 스키마. 거부된 호출에는 brief.
- 용어 사전 정본: QueryForge `config/descriptions.yaml`(예시 `descriptions.yaml.example`, compose `QUERYFORGE_DESCRIPTIONS_FILE`).
- 실험 시제품의 `prompts/*/glossary.txt` 는 쓰지 않는다 — 조회 규칙 줄은 QF guide query 규칙으로, 결론 줄은 DataLens [결론] 으로 나눴다.

**재실측(DIET-AC-5, 2026-12-14, gemma4:12b, 7종×2)**

| 회차 | 건수 정답 | 회피 | 평균 | 비고 |
|---|---|---|---|---|
| D1 구현 그대로 | 2/4 에서 중단 | 0 | — | lazy 설명에서 예시가 빠져 `list_tables`+`table_pattern`(무시됨)을 10번 되풀이 → 시간 초과·도구 한도 |
| D2 수정 후 | **9/14** | **0** | 114초 | Q1·Q2·Q3·Q6 ✓✓ · Q4 ✓✗(도구 한도) · Q5 ✗✗(상위 eNB 다른 값 — 정답 142904·989222·188973 재확인) · Q7 ✗✗(한도 1 · 17:09 한 분) |

D1 → D2 수정: QF `list_tables` 가 `table_pattern` 도 표 이름 필터로 받는다 · QF schema 설명 첫 줄에 인자 예시 · DataLens lazy
설명 = guide summary + QF 예시 첫 줄 · 용어 사전 머리말에 「여기 있는 표는 찾지 말고 describe_table → query」.
D2 판정: 미달. 단계 기록으로 원인을 찾았다 — 모델은 14회 모두 `get_tool_spec` 을 **한 번도 부르지 않았다**. 규칙 없이
SQL 버릇으로 인자를 쓰다(`"SUM(X) as y"` · 대문자 `SUM` · `{열: between}` 필터·파티션) 거부되고, 고치다 복구 예산(5)을 다 쓰거나
(Q4·Q7), 바로 된 조회도 `order_by`·`limit` 없이 1000행+ 를 받아 미리보기 100행에서 「상위 3」을 골랐다(Q5).

D2 → D3 수정: ① `query_args.normalize` — SQL 버릇 모양을 뜻 그대로 QuerySpec 으로(위 넷 + 같은 열 eq 여러 개 AND → in)
② 거부된 호출에 붙는 규칙을 brief → **full** ③ QF guide query brief 에 「Top N = group_by + order_by alias desc + limit N」·
「"A~B" 는 양 끝 포함」 ④ `guide_always` 기본값 index → **brief**(schema·query 핵심 규칙 약 1.1천 자를 매 요청).

| 회차 | 건수 정답 | 회피 | 평균 | 프롬프트 |
|---|---|---|---|---|
| D3 | 10/14 (Q7 정답표 정정 시 **12/14**) | **0** | **56초** | 3.7~9.5K |

- Q7 정답표 정정: graphio 화면 맥락이 「조회 범위: 시각 창 17:09:00 ~ 17:09:00(끝 포함) · 해소 17:10:00 은 그 분의 끝」으로
  정한다 → 정답은 17:09 한 분(475,921 / 471,557). 처음 정답표(두 분 952,337)가 틀렸다.
- 성공률 손계산이 계속 틀렸다(471,557 ÷ 475,921 → 98.8%, 실제 99.08% · Q1 98.95%(98.98) · Q2 98.9%(99.05)).

D3 → D4 수정: ⑤ 한 행 집계(그룹 없음)의 sum·count 2~4개면 DataLens 가 비율을 계산해 결과에 `ratios` 로 싣는다
(`"S / A": "99.08%"`, 근거 수집 앞 — 답에 써도 되는 수치) ⑥ group_by 의 `DATE_FORMAT(T,'%…%H')`·`HOUR(T)`·`DATE(T)` → 시간 버킷
⑦ DataLens [기간 해석] 에 「17時台 = 17:00:00〜17:59:59, 화면이 시각 창을 정하면 그 창 그대로」(Q4 가 17時台 끝을 17:00:00 으로 잡아 13,664).
D4 부터 채점은 성공률(소수 둘째 자리)까지 맞아야 정답이다.

서버 26b 재실측(a32d930, gemma4:26b-a4b-it-qat, 2026-12-14): 9/14 · 평균 46초 · 회피 0 · 프롬프트 3.8K~12K 토큰.
실패 5건 중 4건은 같은 거부를 복구 예산이 다할 때까지 되풀이한 것이다 — select 에 집계 별칭(`TOTAL_ATTEMPT`)을 넣음(UNKNOWN_COLUMN, Q2·Q7),
시간 버킷으로 묶은 `EVENT_TIME` 을 select 에 raw 로 둠(INVALID_QUERY_SPEC, Q4 ×2 — hint 가 바로 그 말을 했는데도 5번 같은 인자).
수정: ⑧ `query_args` 가 select 에서 집계 별칭·버킷 원본 열을 빼고, column·from·to 만 있는 partition_scope 에 `kind: time_range` 를 채운다.
Q7 ✗✗(「17:09〜17:10」을 두 분으로 집계)은 graphio 화면 맥락의 규칙 충돌이다 — 「질문이 시각을 명시하면 그 시각」과
「해소 17:10:00 은 17:09 분의 끝」이 함께 있어, 질문의 끝 시각이 해소 시각이면 to 를 마지막 분(17:09:00)으로 둔다는 문장이 graphio 쪽에 필요하다.
로컬 12b D4(a32d930, 1회차 7문항): 6/7 · 평균 73초 · 회피 0 — Q5 ✗: QueryForge 가 select 에 없는 group_by 열을 결과에 싣지 않아 eNB 번호가 빠졌고, 정렬 없이 limit 3 이라 아무 3곳이 왔다. 수정 ⑨ QF 0f00e68 묶음 열 항상 출력 ⑩ 묶음 집계 limit + order_by 없음 → 첫 별칭 내림차순(88c1dec).
로컬 12b D5(88c1dec, 13문항에서 중단): 9/13 · 평균 81초 · 회피 0 — Q4·Q5 ✗ 모두 잘린 미리보기(20/210, 20/1000+)로 추이·순위를 답했다.
수정 ⑪ 묶음 결과가 preview 에 다 안 들어오면 `partial` 한 줄(일부로 답하지 말고 bucket·order_by+limit 로 다시 조회) ⑫ 시간 아닌 열로 묶은 집계에 order_by 가 없으면 첫 별칭 내림차순. 노트북 부하로 로컬 재측정은 멈췄고 검증은 서버 26b 재실측으로 넘긴다.
서버 26b 재실측(6fd7ac6 + QF 0f00e68, gemma4:26b-a4b-it-qat, 7문항 × 2): **14/14 · 평균 40초 · 회피 0** (9/14 → 14/14).
Q4 508,456 / 529,631 / 549,359 / 346,982 · Q5 142904 · 989222 · 188973 · Q7 475,921 · 99.08% — Q7 은 graphio 화면 맥락을 고치지 않고 맞았다.
서버 worker1 에 2차·3차 반영 완료(guide · /v1/sessions 200 · ERROR 0). graphio 실제 질문 52.6초 · 이어 묻기 17.3초(맥락 유지).
관찰(1회): 26b 실측과 동시에 돌린 graphio 질문은 253.9초이고 이어 묻기에서 첫 질문을 잃었다 — Ollama 하나를 같이 쓰는 경합으로 본다. 별도 계측 대상.
서버 배포본 실측(worker1 · 6fd7ac6+0f00e68 · 서버 보관 2일이라 날짜를 12-13 으로 바꾼 7문항 × 2): 11/14 · 회피 0.
Q3 ✗✗ 는 문항 오류다 — 12-12 가 보관 범위 밖이고 모델은 「보관 범위 밖」이라고 바르게 답했다(1회째는 ok 인 group_by 조회를 9번 되풀이해 도구 한도).
Q4 ✗(1/2): select 에 bucket 항목 → schema 거부, 이어 group_by 에 "hour_bucket"·"hour_of_day" 를 열처럼 넣어 UNKNOWN_COLUMN 5회.
수정 ⑬ select 의 bucket 항목은 group_by 버킷으로 옮기고, group_by 문자열이 표에 없는 이름이며 hour/day/minute/month 를 담으면 시간 파티션 키의 그 단위 버킷으로 바꾼다(이번 턴에 열 목록을 봤고 파티션 키가 하나일 때만). 원래 12-10 문항은 6/7 이 「보관 범위 밖」으로 답했다 — 지어낸 숫자 0.
서버 배포본 재측정(4차 46dcfc0): 9/10 · 회피 0 — Q4 3/3(버킷 이름 UNKNOWN_COLUMN 0회). Q3 rep0 ✗ 는 오류 없이 틀린 답이다: 「12-13 과 12-14 의 16시대 비교」를 from 12-13 16:00 to 12-14 16:59 + day 버킷 한 번으로 조회해 서로 다른 시간대를 비교했다(「2.08배」).
7문항 중 6문항의 첫 query 가 모양 오류로 한 바퀴 돌았다(select 의 "HOUR(T) as h", group_by {function:hour}, order_by alias·"DESC", source 누락, select SQL 집계가 aggregations 와 중복).
수정 ⑭ day·month 버킷인데 창이 자정에서 시작·끝나지 않으면 `partial` 에 「첫날·끝날은 하루 일부 — 같은 시간대 비교는 날마다 따로 조회」 ⑮ 위 모양들을 query_args 에서 고친다.
서버 배포본 재측정(5차 43d8f32, 2026-12-15): **10/10 · 평균 43.3초 · 회피 0** — Q3 2/2(날짜마다 따로 조회), Q4 3/3(시간 함수 모양이 거부 없이 버킷으로).
남은 관찰(이 ADR 에서 더 고치지 않는다): ① Q4 3회 모두 to 를 2026-12-17 로 잘못 줘 여러 날이 함께 왔다 — 모델이 12-13 행만 골라 맞혔지만 행이 많으면 preview 에 걸린다 ② Q1 select 가 따옴표가 깨진 한 문자열("SUM(A) as A', 'SUM(B) as B'")이라 한 번 거부 ③ Q6 SUM(A - B) 식은 거부 3회 뒤 따로 합계로 회복.

원본 행 보기(2026-12-15 · 사용자 「DB의 CF_APP_CODE테이블 데이터 5개만 조회해줘」 가 거절됨) — 위 7문항은 모두 집계 질문이라 이 경로를 재지 않았다.
원인 ① 거절 문장은 graphio `rca/llm.py` 의 `_CHAT_SCOPE_RULE` 이다(DataLens 에는 그런 규칙이 없다) ② 표 이름은 `CM_APP_CODE` 이고 QueryForge 는 비슷한 이름을 알려 주지 않았다
③ 거절이 없었더라도 DataLens 에서 `select *`·select 생략·`limit "20"` 이 모두 거부됐다(로컬 QF 로 재현).
수정 ⑯ 열 목록을 본 표의 `select *`·select 생략은 앞 12열로 펼치고 빠진 열 이름을 내역에 적는다 ⑰ system.txt [데이터 보기] — 행을 요약하지 않고 표로 보인다(기본 10행)
⑱ QueryForge 가 없는·허용되지 않은 표에 `did_you_mean` 을 준다(허용된 표에서만). DataLens 는 제안이 있으면 `TABLE_NOT_ALLOWED` 를 복구 가능으로 본다. ①은 graphio 쪽에서 고친다. LLM 을 거친 확인은 아직 없다.

### 열린 항목(이 ADR 범위 밖)

- 비율 계산 오차: QueryForge 집계에 나눗셈이 없다. 계산 도구 또는 DataLens 후처리 검산 — 별도 계측.
- 되묻기 안내문(`_UNBACKED_RETRY`)이 「조회 못 한 값은 『確認できなかった』라고 써라」로 회피를 부추긴다 — 문구 개정 별도.
- 같은 컬럼 eq 여러 개(AND) → in 자동 교정(Q7 L0 의 0행 원인) — `query_args.normalize` 후보.
- 기억(recipes)·용어집 기능은 로컬에서 꺼져 있다(bge-m3 미설치). 운영 설정 확인 필요.
- 26b·운영 서버(VPN)에서 같은 측정과 프롬프트 캐시 동작 확인.
- `PM_HIST_*` 표 설명이 글자 깨짐(UTF-8 이중 인코딩)으로 모델에 간다 — QueryForge/DB 주석 쪽.

### 인수 기준

```
DIET-AC-1  agent 시스템 지시문 = DataLens 핵심 + guide index + glossary(ko·ja), QueryForge 규칙 문구는 tool_guide 모듈 밖에 없다
DIET-AC-1b QueryForge 가 꺼져 있어도 캐시/스냅샷으로 답한다 · guide_version 이 같으면 다시 받지 않는다
DIET-AC-2  get_tool_spec 뒤에도 도구 목록은 요약본 그대로 · 응답 정의에 깊은 description/title 없음
DIET-AC-3  마지막이 아닌 schema 도구 결과는 요약본으로 실린다(query 결과·마지막 결과는 원문)
DIET-AC-4  session context 는 마지막 user 메시지 바로 앞
DIET-AC-5  lab 재실측(7종×2): 건수 정답 ≥ 12/14, 회피 답 0, 평균 시간 L0 이하
```

---

## ADR-043 — 답변 형식 기본값: 운영자에게 풀어 쓰는 설명 (ADR-039 어순 개정)

**상태**: `ACCEPTED` (2026-12-25 — 사용자 요청을 graphio 룸이 전달. 구현·시험 완료, 서버 반영 전)

### 맥락

사용자가 graphio 화면의 준비된 질문(evidence 모드) 답을 보고 「너무 딱딱하고 앵무새처럼 반복만 한다. 더 많은 정보를
갖고 더 풀어 줘야 한다」고 했다. 답은 화면 카드에 이미 있는 문구와 숫자를 여섯 문장으로 옮긴 것이었다.

DataLens 가 이 경로에 넣는 것은 두 가지다 — 시스템 지시 `prompts/<locale>/evidence.txt` 와 `[답변 형식]` 구역. 원인:

1. **ADR-039 의 어순 문구** 「묻지 않은 영향·조치·과거 비교는 꼭 필요한 것만 한 문장으로」. 12-14 에 "왜 끊겨?"에도 14문장
   보고서가 나오던 것을 줄이려고 넣었는데, 설명을 요청한 질문까지 짧게 만들었다. graphio 규칙 20 도 우리가 인계서 §7 로
   요청한 같은 뜻의 문장이다.
2. `evidence.txt` 「자료에 있는 사실과 수치만 쓰세요」 — 용어·구간의 뜻까지 막아, 모델이 할 수 있는 일이 옮겨 적기뿐이었다.
3. **일본어 요청에 한국어 구역이 끼워졌다.** 언어를 `**일본어**로` 문구로 가렸는데 graphio 가 12-14 부터 ja 지시문 전체를
   일본어로 보내 그 문구가 없다.

파라미터(temperature 0.2 · num_predict 2048 · think 꺼짐)는 원인이 아니다 — 모두 `stop` 으로 끝났고 출력은 600토큰 아래다.

### 결정

- `answer_style.explain`(기본 켬 · 설정 화면 「풀어 쓰는 설명」)을 둔다. 켜면 결론 → 무슨 일인지(구간·지표의 뜻) → 평소와 비교 →
  그렇게 보는 이유 또는 확정하지 못하는 이유 → 다음에 확인할 것을 문단으로 잇는다. 제목은 강제하지 않고 없는 항목은 건너뛴다.
  값 하나를 묻는 질문에는 짧게 답한다. 최대 문장 수 기본 10 → 16.
- 이 장애의 숫자·시각·장비·지역·원인은 자료에 있는 것만 쓴다. 통신 용어의 일반 설명은 허용하되 숫자와 근거 ID 를 붙이지 않고
  「일반적으로 …」로 구분한다. 특정 장애에 맞춘 문구는 두지 않는다.
- 끄면(`explain: false`, `max_sentences: 10`) ADR-039 문구 그대로다. 저장된 12-14 기본값 스냅샷은 새 기본값으로 올린다.
- 일본어 판별은 구역 자체에 가나가 있는지로도 한다(증거의 일본 지명은 보지 않는다).

### 실측 (로컬 gemma4:12b · seed 고정 · 경우마다 1회 · 질문 「지금 결론이 무엇인가요? 근거와 영향 범위를 함께 설명해 주세요.」)

「검사」는 graphio 검증기를 흉내 낸 `ask_check` 가 버릴 것으로 본 줄 수다. 미확정 사건은 실제 증거팩의 판정만 미확정으로 바꾼 합성이다.

| 경우 | 전 | 후 | 후 + graphio 지시문 수정 가정 |
|---|---|---|---|
| 원인 확정 · ko | 506자 · 검사 1줄 | 931자 · 0 | 1,007자 · 0 |
| 원인 미확정 · ko | 437자 · 검사 0 | 668자 · 0 | 740자 · 0 |
| 원인 미확정 · ja | 355자 · ko 로 잘못 판별 | 671자 · 0 · ja | — |

첫 문구로는 「왜 확정하지 못하는지」 문장이 「때문입니다」로 끝나 검증기가 버릴 문장이 되었다. 그래서 이유 문장의 끝맺음을 규칙으로 정했다.

graphio 지시문 끝에 `[답변 형식]` 이라는 글자를 한 번 더 적었더니 표지가 한 쌍이 아니게 되어 구역이 바뀌지 않았고 답이 다시 짧아졌다(456자).
graphio 는 이 표지를 구역 밖에 쓰지 않는다.

### 남은 한계

- 서버 모델(26b)과 실제 화면에서는 재지 않았다. 1회씩이라 문장 수·시간은 흔들린다.
- 「용어의 일반 설명」은 근거 ID 가 없는 문장이라 graphio 검증기가 옳고 그름을 가리지 못한다. 문구로만 막는다.
- 영향 장비 나열은 여전히 길게 나올 때가 있다. graphio `_DEVICES_ASK` 지시가 함께 있어서다.

### 개정 (2026-12-25) — 비교한 값을 묶어 말한다

서버 26b 답에서 graphio 룸이 「값을 늘어놓기만 하고 그래서 무슨 상황인지 말하지 않는다」고 짚었다. 흐름의 「평소와 비교」 뒤에
「그래서 어떤 상황인지」 한두 문장을 둔다. 실제 증거(EVT-690ad5170b)와 graphio 새 지시문(`explain_1225`)으로 만든 프롬프트를
로컬 gemma4:12b 에 넣어 문구를 여섯 번 고쳤다. 버린 문구와 까닭:

- 상황을 **먼저** 말하고 값을 뒤에 — 종합 문장이 사라지고 ja 가 없는 원인을 말했다.
- 「서로 맞지 않아 보이는 값을 찾아 설명」 — 어긋나지 않은 두 값을 억지로 짝지었다. 이용자 불편과 망 평균값이 다를 때로 좁혔다.
- 「평소와 비슷한 것은 값 없이 묶는다」 — **소통률이 9.1%p 떨어진 장애에서 「평소와 비슷」이라고 썼다.** 숫자가 없어 graphio 검증기가
  잡지 못한다. 그래서 그대로인 것도 두 값과 근거 ID 를 들고, 두 값이 없으면 비슷하다고 쓰지 않는다.

확정한 문구의 결과(1회씩): 미확정 ko 892자 → 1,013자, ja 940자 → 1,044자(seed 7)·790자(seed 11), 원인 확정 ko 1,125자. 종합 문장은
모두 있었다. 남은 한계: ja seed 11 은 줄어든 코어 지연을 「悪化」로 읽었다. 종합 문장에는 숫자가 없어 검증기가 가리지 못하므로
26b 에서 사람이 읽어 확인한다.

### 인수 기준

```
EXPL-AC-1  explain 기본 켬 · 끄고 2~10문장이면 ADR-039 문구와 같다
EXPL-AC-2  구역에 가나가 있으면 ja 구역 · 한국어 요청의 증거에 일본 지명이 있어도 ko 구역
EXPL-AC-3  저장된 12-14 기본값 스냅샷은 새 기본값으로 · 사용자가 바꾼 값은 그대로
EXPL-AC-4  (서버) 26b 로 ko·ja 각 1회 — 용어 설명·평소 비교·판단 이유가 있고 증거팩 밖 숫자 0
```

---

## ADR-044 — 질문과 어긋난 조회, 칸이 바뀐 표는 한 번 되묻는다

**상태**: `ACCEPTED` (2026-12-29 — 구현·단위 시험 완료, 실제 모델로는 아직 재지 않았다)

### 맥락

서버 실측 두 질문이 오류 없이 틀렸다. 모두 도구 결과는 정상이라 기존 검사(인자 모양·근거 없는 수치)에 걸리지 않았다.

- 콜 유형을 말한 질문에 유형 조건이 없었다 — 유형 코드의 뜻이 모델에게 간 적이 없다.
- 「성공률이 가장 낮은 3곳」에 시도 많은 순 3곳을 답했다 — QueryForge 에 비율 집계가 없어 두 번 거절된 뒤 돌아간 길이다.
- 답의 표에서 시도와 성공 값이 서로 바뀌었다 — 결과는 맞았고 모델이 옮겨 적으며 바꿨다.

### 결정 (`application/query_check.py`)

1. **조회를 실행하기 전에 질문과 대조한다.** 어긋나면 실행하지 않고 고칠 말을 준다(`QUERY_QUESTION_MISMATCH`). 종류마다 한 턴에 한 번이고
   복구 예산을 쓰지 않는다. 또 어긋나면 실행하되 결과에 `check_note`, 경고에 `DATALENS_QUERY_MISMATCH` 를 남긴다.
   - 값 이름: QueryForge 가 `labels` 로 준 이름을 질문이 말했는데 그 값을 고르지 않음
   - 순위: 「가장 낮은·상위」와 정렬 방향이 반대이거나, 비율을 물었는데 합계·건수 순으로 자름. `limit` 으로 자를 때만 본다
   - 정렬 이름: 정의하지 않은 비율 이름으로 정렬 — `ratio_pct` 쓰는 법을 바로 준다
2. **특정 표·열·질문을 코드에 적지 않는다.** 표에 대한 지식은 QueryForge 설명 파일에만 있다. 판단할 근거가 모자라면 넘긴다.
3. **답의 표를 결과 행과 대조한다.** 같은 행의 시도·성공·실패 값이 서로 다른 이름의 칸에 있으면 맞는 행을 주고 한 번 다시 쓰게 한다.
   문장 속 수(「시도 100건」「100건 성공」)와 행을 짚을 열이 없는 표는 두 값이 서로 맞바뀌었을 때만 어긋났다고 본다.
4. 빠진 `order_by` 를 서버가 채울 때 가장 낮은 쪽을 물었으면 오름차순으로 채운다. `desc: true` 는 `direction` 으로 고친다.

### 남은 한계

- 문장에서 이름과 수가 떨어져 있거나 만·억 단위로 줄여 쓴 것, 두 값 중 하나만 틀린 것은 잡지 못한다.
- `ratio_pct` 를 모르는 옛 QueryForge 에서는 비율 순위 검사를 하지 않는다. `labels` 가 없으면 값 이름 검사도 없다.

---

## ADR-045 — 시간 묶음·기간·종류를 도와주고, 못 한 조회는 말로 답한다

**상태**: `ACCEPTED` (2026-12-29)

### 맥락

「28일 18시부터 19시까지 합계」는 콜 종류 조건은 맞았지만 7시간을 더해 여섯 배 가까운 값을 답했다. 「시간대별」은 모델이 시간 묶음을 바르게
적고도 그 별칭을 `select` 에 한 번 더 적어 `UNKNOWN_COLUMN` 을 되풀이하다 끝났고, 오류 원문이 화면에 나갔다.

### 결정

1. **시간 묶음의 모양을 고친다**(`query_args`). `format`·`interval`·`unit` 으로 적은 것도 버킷으로 바꾸고, 버킷 별칭은 `select` 에서 뺀다.
2. **질문이 말한 시각 구간과 조회 기간을 대조한다**(`query_check.period_problem`). ADR-044 의 되묻기를 그대로 쓴다. 또 어긋나면 틀린 구간을 실행하지 않고 질문의 시각으로 맞춘다.
   종류 이름도 같다 — 질문이 하나만 말했고 조회에 그 조건이 없으면 두 번째에는 넣어서 실행한다. 오전·오후, 매일, 최근처럼
   하루 안의 한 구간으로 읽히지 않으면 검사하지 않는다. 「N시까지」를 정각으로 적어 들어온 1분은 되묻지 않고 뺀다.
3. **종류를 말하지 않은 합계는 종류별로 나눈다.** `separates` 가 있는 열이 하나일 때만이다. 표에 모든 종류 합계 행이 따로 있으면 그 행을 쓴다.
   건수의 합계와 종류 이름은 `kinds` 로 주고, 비율은 합치지 않는다. 묶음 집계의 줄은 preview 설정이 작아도 24줄까지 모델에 준다.
4. **끝내 조회하지 못한 턴은 답으로 끝낸다**(`explain_failure`, main 이 켠다). 무엇을 못 했는지와 다시 물을 방법을 정해진 문장으로 말한다.
   코드와 열 이름은 경고(`DATALENS_QUERY_GAVE_UP`)와 로그에만 남긴다. 모델 연결 실패는 그대로 오류다.
5. **묶음 집계도 줄마다 두 합계의 비율을 계산해 준다**(`ratios`). 실제 모델이 99.34% 를 99.31% 로 적었다.
6. 실제 모델이 되풀이한 모양을 고친다 — 코드 값을 숫자로 적음, 단위 없는 `date_trunc`, 빈 `filters`, 겹친 `all`.

### 남은 한계

- 12시간제로 물은 시각과 날짜가 틀린 조회는 잡지 못한다.
- 앞 질문의 시각을 이어받은 물음(「그럼 실패는?」)은 대조하지 않는다.

---

## ADR-046 — 계산한 값의 순위, 과거 표, 지금 시각 기준의 연도

**상태**: `ACCEPTED` (2026-12-29)

### 맥락

새로 물은 8건에서 넷이 어긋났다. 실패 건수 순위는 시도 수로 줄을 세우고 실패 건수를 답에 적지 않았다. 종류의 이름을 값으로 적어
0행을 받고 「그런 곳이 없다」고 답했다. 며칠 전 자료는 다른 표에 있는데 없다고 했다. 연도를 2024 로 적은 답도 있었다.

### 결정 (`query_answer`)

1. **실패·성공의 건수나 비율을 묻는 순위는 그 값을 만들어 줄을 세운다.** 시도 열과 성공 열이 하나씩으로 정해질 때만이다.
   실패 건수는 QueryForge 의 `sum` + `minus` 를 쓴다. 「시도 30건 이상」은 묶은 합계의 `having` 으로 건다.
2. **순위의 기준 값이 답에 없으면 한 번 다시 쓰게 하고, 그래도 없으면 덧붙인다.**
3. **빈 결과에는 그 조회의 조건을 그대로 돌려준다**(`empty_note`). 종류 이름을 값으로 적은 조건은 값으로 바꾼다.
4. **질문이 연도를 말하지 않은 날짜는 오늘에서 가장 가까운 지난 날이다.** 조회의 연도가 다르면 연도만 맞춘다.
5. **보유 구간보다 앞은 QueryForge 가 알려 준 `older_data` 표에서 같은 조건으로 바로 다시 조회한다.** 어느 표인지와, 건수가 아니라
   비율만 견줄 수 있음을 답에 적는다. 모델이 빠뜨리면 정해진 문장을 덧붙인다.
6. **답의 「조회 기간」은 실제 조회한 구간으로 바꾼다.** 하루치를 시간으로 묶은 조회는 질문의 시각만 읽는다.
7. **질문이 말한 종류가 하나인데 조건이 빠졌으면 되묻지 않고 넣는다**(ADR-045 결정 2 의 두 번째 시도를 첫 번째로 당겼다).
   모든 종류를 줄로 받는 조회도 질문이 말한 종류로 좁힌다. 옆 줄의 값을 답으로 읽은 적이 있다. 과거 표에도 같은 이름을 쓴다.
8. **시도와 성공을 함께 받으면 그 차를 줄마다 계산해 준다**(`failures`). 조회 결과에 없고 두 값의 합이나 차도 아닌 큰 수나, 조회한 적 없는 연도를 답에 적으면 한 번 다시 쓰게 한다.
9. **질문이 콕 집은 표를 쓸 수 없으면 첫 문장에서 밝힌다.** 표가 있는지는 `schema` 로 확인하고, 확인하지 못하면 말하지 않는다.

### 남은 한계

- 「어제」처럼 상대 표현의 연도가 틀린 조회는 잡지 못한다. 월을 뺀 날짜(「28일」)도 같다.
- 데이터베이스 이름만 다르고 표 이름이 같으면 쓸 수 있는 표로 본다.

---

## ADR-047 — 되풀이되는 거절, 여러 조건, 절단과 실패의 구분

**상태**: `ACCEPTED` (2026-12-29)

### 맥락

질문 8건을 다시 물어 넷이 틀렸다. 거절된 조회를 다섯 번 그대로 되풀이했고, 두 조건·두 시각 가운데 하나만 조회했다. 용어 안내의 식
(`SUM(A) - SUM(B)`)을 열 자리에 그대로 적어 거절됐다. 절단 순위를 맞게 조회했는데 접속 실패 순위로 바꿔 틀린 값을 냈다.

### 결정

1. **묶는 열 없이 합계와 함께 고른 열은 그대로 실행하지 않는다.** 질문이 「별·마다·순위」면 묶는 열로 옮기고, 아니면 빼고 전체 합계로
   조회한다. 무엇을 했는지 결과의 `arguments_normalized` 에 적는다. 시각 열을 나눠 묻는 조회는 단위를 알 수 없어 거절에 맡긴다.
2. **똑같은 조회가 두 번 거절되면 고친 본보기를 준다**(`sample`). 모델이 적은 표·열·기간 가운데 받을 수 있는 조각만 쓴다.
3. **열 자리의 뺄셈은 `minus` 로 바꾼다.** 합계의 차만이다. 평균·최댓값의 차는 뜻이 달라 바꾸지 않는다.
4. **질문의 조건은 여럿이어도, 비율이어도 `having` 으로 건다.** 「5% 이상 떨어진」은 조건이 아니라 변화라서 보지 않는다.
5. **질문이 시각 구간을 둘 이상 말했는데 조회하지 않은 구간이 있으면 한 번 되묻는다.**
6. **절단과 실패는 다른 순위다.** 시도 − 성공은 실패에만 쓴다. 뺀 값의 좋고 나쁨은 바탕 열로 정하고, 시도에서 뺄 때만 뒤집는다.

### 남은 한계

- 「몇 곳」을 잘린 목록에서 세는 일과 0행의 까닭을 시간 탓으로 말하는 일은 아직 막지 못한다.
- 12시간제로 말한 두 시각은 대조하지 않는다.

---

## ADR-048 — 질문마다 켜고 끄는 think

**상태**: `ACCEPTED` (2026-12-29)

### 결정

1. **`POST …/messages` 에 `think`(true·false, 생략 가능)를 받는다.** 생략하면 모드 설정 그대로이고 응답 모양도 예전과 같다.
2. **켰을 때만 출력 상한을 따로 둔다**(`DATALENS_OLLAMA_THINK_NUM_PREDICT`, 기본 8,192). 생각도 이 상한 안에서 세므로 평소 상한(2,048)으로는
   본문이 나오기 전에 끊긴다. 8,192 는 재지 않고 정한 초기값이다. `num_ctx` 는 바꾸지 않는다. 바꾸면 모델을 다시 올린다.
3. **본문이 비었거나 상한에서 잘렸으면(`done_reason=length`) 끄고 한 번만 다시 답한다.** 잘린 글이 화면에 겹치지 않게, 켠 턴의 글은 끝난 뒤에
   한 번에 내보낸다.
4. **생각의 내용은 답·이력·대화 기록에 남기지 않는다.** 남기는 것은 켰는지, 시간, 글자 수, 다시 답했는지뿐이다(`metadata.think`).

### 남은 한계

- 켜고 끌 때마다 시스템 메시지 첫머리의 표지가 달라져 앞부분 재사용이 끊긴다. 얼마나 느려지는지는 재지 않았다.

---

## 현재 재검토 항목

| 항목 | 상태 |
|---|---|
| MySQL 외 Database Adapter | v1 범위 밖. Adapter 계약을 유지하고 별도 구현 시 재검토 |
| Transform process isolation | QueryForge 2026-10-01 재배포로 해소 — 상주 워커 풀(`transform.workers`, 기본 2)이 들어가고 `isolation` 기본값·제공 설정이 모두 `process`다. 타임아웃 시 워커 프로세스를 kill한다 (ADR-036) |
| 공유/object Dataset Store와 다중 worker | v1 범위 밖. 현재 workers=1 고정 |
| 외부 Semantic Provider | 선택 확장. Core는 Catalog와 구조화 계약만으로 동작 |
| Controlled Mutation | 미구현·비노출. 별도 ADR, credential, policy, approval 계약 없이는 추가하지 않음 |
| 프롬프트 컨텍스트 초과 계측 | 2026-10-15 해소 — `metadata.context` + `llm_context_pressure` WARNING. **사전 차단은 추구하지 않는다**(결정): 계측값을 쌓아 예산을 튜닝하는 쪽으로 간다 (ADR-017 개정 2026-10-15) |

---

## ADR-049 — 고쳐 쓰는 동안의 시간, 되풀이되던 거절, 다른 나라 글자

**상태**: 승인 (2026-12-29)

**본 것** (시험용 서버 · 같은 질문을 자동 · 빠르게 · 깊게로 한 번씩)

* 깊게는 첫 답이 196초에 나왔다. 종류를 어림으로 더한 수가 있어 고쳐 쓰게 했고, 그때도 깊게 생각해 300초를 넘겼다. 부르는 쪽은 끊었고 첫 답은 사라졌다.
* 세 번 모두 조회가 한 번 이상 거절됐다. 비율 식은 맞았다. `group_by` 에 열을 객체로 적은 것, `between` 의 값을 `{from,to}` 로 적은 것,
  장비별로 묶으면서 콜 종류를 섞은 것이다. 로그 요약이 비율의 분자 · 분모를 빼고 적어 식이 빠진 것처럼 보였다.
* 빠르게의 답에 아랍 글자 낱말이 하나 섞였다. 답의 글자를 보는 검사가 없었다.

**결정**

1. **고쳐 쓸 때는 생각하지 않는다.** 검사에 걸린 뒤의 생성은 모두 think 를 끈다.
2. **첫 답을 들고 간다.** 남은 시간이 마지막 생성에 든 시간보다 짧으면 고쳐 쓰지 않는다. 고쳐 쓰다 시간이 다하거나 실패해도 첫 답을 낸다.
   둘 다 확인하지 못한 부분을 답 맨 앞에 밝힌다. 경고는 `DATALENS_REWRITE_SKIPPED` · `DATALENS_FIRST_ANSWER_KEPT` 다.
   첫 답이 있을 때만 도는 생성을 마감에서 끊는다(ADR-033 의 예외). `DATALENS_AGENT_REPLY_RESERVE_SECONDS`(10초)를 마감 앞에 남긴다.
3. **뜻이 하나뿐인 모양은 고쳐서 실행한다.** 시간 단위가 없는 객체 묶음은 열 이름으로, 형식이 날짜 · 시각이 아닌 열의 시간 묶음은 열 이름으로,
   `{from,to}` 는 두 끝 값으로 바꾼다. 형식을 모르면 두고 거절에 맡긴다.
4. **다른 열로 묶은 조회도 종류를 나눈다.** QueryForge 가 반드시 거절하는 모양(비율이거나 갈리는 수치 둘 이상)일 때만이다. 순위 · 줄 수 제한 · 말한 종류가 있으면 그대로 둔다.
5. **질문에도 조회 결과에도 없는 다른 나라 글자가 답에 있으면 한 번 고쳐 쓰게 한다.**

## ADR-050 — 비교 말의 다른 표기, 열 이름을 열쇠로 쓴 거름, 답에서 빠진 지표

**상태**: 승인 (2026-12-29)

**본 것** (시험용 서버 · 같은 질문을 자동 · 깊게로 한 번씩)

* 깊게의 첫 조회가 비교 말을 `ge` · `le` 로 적어 거절됐다. 같은 조회에 `partition_scope` 도 없어 말만 고쳐서는 또 거절된다.
* 자동은 첫 조회가 통과한 뒤 같은 조회를 다시 냈고, 그때 거름을 `{"열": "값"}` 으로 적어 거절됐다.
* 자동의 답에 물어본 비율이 없었다. 조회는 두 합계만 냈고 줄이 66개라, 24줄까지만 싣는 비율 계산도 빠져 있었다.

**결정**

1. **뜻이 하나뿐인 비교 말은 받는 말로 바꾼다.** `like` · `is` 처럼 여럿으로 읽히는 말은 두고 거절에 맡긴다.
2. **`{열: 값}` 은 같음, `{열: [값…]}` 은 그 값들 중 하나, `{열: {비교 말: 값}}` 은 그 조건으로 바꾼다.** 날짜는 바꾸지 않는다 — 하나면 그날인지 그 시각인지,
   둘이면 구간인지 각각인지 알 수 없다. 표 정의를 본 뒤에는 그 표에 있는 열만 바꾼다. 한 쌍이라도 분명하지 않으면 묶음 전체를 그대로 둔다.
3. **파티션 시간 열의 두 끝이 거름에만 있으면 `partition_scope` 로 옮긴다.** 끝이 날짜뿐인 「이하」는 뜻이 달라져 옮기지 않는다.
4. **질문이 달라고 한 비율 · 건수가 조회 결과에 있는데 답에 하나도 없으면 한 번 고쳐 쓰게 한다.** 시도와 성공 합계가 함께 왔으면 받은 줄의 비율을 계산해 함께 준다.
   순위의 기준 값이 빠진 것(ADR-046)과 **같은 한 번을 나눠 쓴다** — 모델을 부르는 횟수의 상한은 그대로다. 결과에 없는 지표는 말하지 않는다.

## ADR-051 — 겹쳐 센 줄의 합계, 다른 것까지 센 수치, 다르게 옮겨 적은 비율

**상태** ACCEPTED (2026-12-29)

**문제.** 조회는 맞았는데 답의 수가 틀렸다.

1. 같은 기록이 장비 종류마다 한 번씩 든 표를 종류별로 나눠 받은 뒤 「전체 합계」로 3배를 말했다. 종류별로 나눈 것도, 합계(`total_of_all_rows`)를 실어 준 것도 DataLens 였다.
2. 66줄 결과에서 99.77% 를 99.79% 로 적었다. 줄이 잘리면 비율을 계산해 주지 않아 모델이 손으로 나눴고, 답의 비율을 결과와 견주는 검사가 없었다.
3. 절단 수치에 정상 해제가 함께 세어져 있는데 빼지 않았다.

**결정.**

* 더해도 되는 묶음인지는 QueryForge 가 schema 결과에 실어 주는 `repeats` 로만 정한다. 그 열로 묶은 결과에는 합계를 내지 않고, 모든 줄이 같으면 그 값이 전체라고 알려 준다. 답에 그 줄을 더한 수가 있으면 한 번 고쳐 쓰게 한다.
* `net_of` 로 적힌 수치는 빼고 더한다. 질문이 열 이름을 그대로 적었거나 함께 센 것을 말했으면 두고 본다. 고친 내역은 결과에 남긴다.
* 비율은 줄이 잘렸어도 보이는 줄마다 계산해 준다. 답의 표는 줄을 짚어 견주고, 문장은 0.5%p 안에서 어긋난 것만 본다. 틀리면 맞는 값을 주고 한 번 고쳐 쓰게 한다.
* 되묻기는 틀린 수의 되묻기와 합쳐 한 턴에 한 번이다. 고쳐 쓴 답에도 남아 있으면 답 맨 앞에 밝힌다.
* 정렬 · 조건 자리에 적은 「A - B」는 집계로 만들어 그 이름을 쓴다. 만들지 않은 실패 건수 이름으로 줄을 세우면 시도 − 성공으로 만든다. 「많은 기지국 3곳」도 순위로 읽는다.

**한계.** 시각으로 묶은 줄의 비율은 줄을 짚지 못해 문장 검사만 한다. transform 으로 더한 값은 보지 않는다.

## ADR-052 — 조회가 담은 범위와 답이 말하는 범위

**상태** ACCEPTED (2026-12-29)

**문제.** 조회는 오류 없이 끝났거나 거절됐는데 답이 틀렸다.

1. 표에 없는 열을 고른 뒤 나머지 인자만 바꿔 같은 거절을 되풀이하다 답을 포기했다. 똑같은 인자일 때만 되풀이로 보았다.
2. 「시간대별」을 물었는데 시각 열 그대로 묶어, 보이는 앞 줄(첫 몇십 분)로 답했다.
3. 미리보기 줄 수를 전체 곳수로 답했다.
4. 두 기간을 따로 조회한 뒤 증감률을 모델이 셈해 틀렸다.
5. 「상태가 나쁜 곳」처럼 기준이 없는 질문에 어떤 값으로 골랐는지 밝히지 않았다.

**결정.** 새 모듈 `answer_scope` 에 둔다.

* 같은 표의 같은 없는 열이 두 번째 거절되면 인자가 달라도 되풀이로 본다. QueryForge 가 알려 준 실제 열과 그 열을 가진 표를 다시 말한다(QueryForge ADR-044 보충).
* 질문이 시간대별 · 일별이면 조회 기간을 건 시각 열의 묶음을 한 시간 · 하루로 고친다. 분 단위를 말했거나 「3시간별」이면 두고 본다. 고친 내역은 결과에 남긴다.
* 열 하나로 묶은 결과가 다 보이지 않았으면 전체 수를 함께 준다. 잘려서 모르면 모른다고 하고 세는 방법을 준다. 보인 줄 수를 곳수로 말한 답은 한 번 고쳐 쓰게 한다.
* 「몇 곳」을 물은 묶음 조회는 줄 상한을 올린다 — 기본 상한에서 잘린 1,000 이 곳수로 답해졌다.
* 대상과 종류로 함께 묶고 비율로 줄을 세운 조회는 한 번 되돌려 종류 하나를 고르게 한다. 원래 성공이 없는 종류가 맨 앞에 와 「나쁜 장비」로 답해졌다.
* 기간만 다른 두 조회, 또는 두 구간으로 나온 시간 묶음의 차와 증감률은 서버가 계산해 `changes` 로 준다. 기준은 앞선 기간이다. 비율은 %p 로 준다. 길이가 다른 기간의 합계는 견주지 않는다.
* 합과 건수로 나눠 담긴 값(`X_SUM` · `X_CNT`)의 평균은 두 합계로 바꿔 조회하고, 나눈 값을 `averages` 로 준다. 열 설명이 마이크로초면 ms 로 바꾼다. 줄마다의 합을 평균한 천만 단위의 수가 응답시간으로 답해졌다. 평균의 순위를 물었으면 줄마다 평균을 더해 그 순서로 놓고, 답에 첫 줄의 평균이 없으면 한 번 고쳐 쓰게 한다 — 합계가 가장 큰 곳을 답했다. 줄을 전부 받았을 때만 한다. 합계를 낸 열이나 두 합계의 나눗셈을 `select` 에 다시 적은 것은 뺀다 — 거절된 조회를 별칭만 바꿔 되풀이했다. 평균을 물었는데 합계로 정렬한 것도 푼다 — 합계에 「평균」이라는 별칭을 붙여 한 줄만 받았다. 건수의 순위를 물었으면 빠지거나 뒤집힌 정렬 방향을 질문에 맞춘다.
* 시도 · 성공이 아닌 두 합계의 비율(재전송률)도 물었는데 답에 없으면 빠진 값으로 본다.
* 기준이 없는 질문에는 쓴 기준을 첫 문장에 밝히게 하고, 답에 없으면 한 번 고쳐 쓰게 한다.
* 되묻기는 이미 있던 두 번(틀린 수 · 빠진 값)에 합친다 — 모델을 부르는 횟수의 상한은 그대로다.
* 인자 검증에서 거절된 까닭을 로그에 자리와 규칙 이름으로 남긴다. 값은 남기지 않는다.
* 시간 묶음의 여러 줄 가운데 둘을 골라 견준 답은 미리 계산해 줄 수 없으므로, 답에 적힌 두 값으로 증감률을 다시 계산해 견준다.

**한계.** 표가 다른 두 조회의 증감은 계산하지 않는다.

## 개정 이력

| 버전 | 일자 | 내용 |
|---|---|---|
| 0.30 | 2026-12-29 | ADR-050 추가 — 비교 말의 다른 표기, 열 이름을 열쇠로 쓴 거름, 거름에 적은 시간 구간, 답에서 빠진 지표 |
| 0.32 | 2026-12-29 | ADR-052 추가 — 없는 열의 되풀이, 시간대별 묶음, 보인 줄 수와 곳수, 서버가 계산한 증감, 기준이 없는 질문 |
| 0.31 | 2026-12-29 | ADR-051 추가 — 겹쳐 센 줄의 합계, 다른 것까지 센 수치, 다르게 옮겨 적은 비율 |
| 0.29 | 2026-12-29 | ADR-049 추가 — 고쳐 쓸 때 think 끄기와 첫 답 보관, 묶음 · 구간 모양 고침, 묶은 조회의 종류 나누기, 다른 나라 글자 |
| 0.28 | 2026-12-29 | ADR-048 추가 — 질문마다 켜고 끄는 think, 켰을 때의 출력 상한과 한 번 다시 답하기 |
| 0.27 | 2026-12-29 | ADR-047 추가 — 되풀이되는 거절의 본보기, 뺄셈 식, 여러 조건과 두 시각, 절단과 실패의 구분 |
| 0.26 | 2026-12-29 | ADR-046 추가 — 계산한 값의 순위, 과거 표, 지금 시각 기준의 연도, 실제 조회 기간 |
| 0.25 | 2026-12-29 | ADR-045 추가 — 시간 묶음 모양 고침, 시각 구간 대조, 종류를 말하지 않은 합계 나누기, 실패를 말로 답하기 |
| 0.24 | 2026-12-29 | ADR-044 추가 — 질문과 어긋난 조회(값 이름·순위)와 칸이 바뀐 답 표를 한 번 되묻기 |
| 0.23 | 2026-12-25 | ADR-043 개정 — 설명 흐름에 비교 뒤 종합 문장, 그대로인 지표도 두 값과 근거 ID 를 들게, 건수·비율의 대상을 밝히게 |
| 0.22 | 2026-12-25 | ADR-043 — 답변 형식 기본값에 풀어 쓰는 설명(`explain`) 추가(ADR-039 어순 개정) · 최대 문장 수 10→16 · evidence.txt 용어의 일반 설명 허용 · 일본어 구역 판별 수정 · 12-14 기본값 스냅샷 승격 |
| 0.21 | 2026-12-14 | ADR-042 — agent 프롬프트 다이어트: QueryForge guide(QF ADR-035) 를 받아 싣는 `tool_guide` 모듈 · system.txt 는 DataLens 고유 규칙만 · 용어 사전은 QF Domain Pack · 펼친 정의 비유지 · 앞 단계 schema 결과 요약 · session context 맨 뒤 · 설정 `guide_always` |
| 0.20 | 2026-12-14 | ADR-040 — 여는 표지가 떨어진 생각 블록(`thought\n<channel|>`) 거르기(strip·스트림, 남는 본문이 없으면 빈 출력 경로). ADR-041 — agent 이력: 지난 질문만 · `history_chars` 글자 예산(기본 8,000) · 창 밖 앞 턴 줄 요약(대화 저장소) · `HISTORY_STORE_LIMIT` 24→40 · `POST …/messages` 의 `display_question`. `question_of` 를 `application/question.py` 로 옮김 |
| 0.19 | 2026-12-14 | ADR-038 리뷰 반영 — ① DELETE 가 QueryForge 반납을 기다리는 사이 끝난 턴이 대화 행을 다시 만들던 경합 차단(삭제 id 기록) ② 되살리기를 질문 경로로 한정(`require` 는 되살리지 않음 — dataset·미리보기 GET 이 `metadata.resumed` 를 삼키던 문제) ③ 되살림 안내는 되살린 그 턴에만 ④ id 중복 조회 실패가 세션 생성을 막지 않음. 남은 한계: 늦게 온 graphio 판정이 같은 세션의 다음 evidence 턴 답을 덮을 수 있다(판정 본문에 턴 식별자 없음 — 기존 evidence_turns 와 같은 방식) |
| 0.18 | 2026-12-14 | ADR-039 승인·구현 — 답변 형식 기본값 2~10문장 질문 맞춤·첫 문장 직답·ko 합쇼체/ja ビジネス日本語 지침(`guide`), ja 요청은 구역을 일본어로, 옛 기본값 스냅샷 자동 승격. lab 실측 근거 수록 |
| 0.17 | 2026-12-14 | ADR-038 승인·구현(ACCEPTED) — `SqliteConversationStore`(conversations·conversation_turns 표, WAL), 만료·재시작 대화 되살리기(`metadata.resumed`), client_ref·목록·메타·턴 조회 API, 보존 정리(30일·2,000개), `DATALENS_CONVERSATION_STORE=sqlite\|memory`. 인수 시험 tests/i17 (CONV-AC-1~10) |
| 0.16 | 2026-12-14 | ADR-038 초안 등록(PROPOSED) — 대화 영속화: 대화(SQLite)와 실행 상태(메모리·TTL) 수명 분리, 만료 대화 되살리기, client_ref·목록·턴 조회 API |
| 0.15 | 2026-10-15 | ADR-017 개정 — 조용한 프롬프트 절단을 사후 추적 가능하게: `prompt_eval_count`·`num_ctx`·보낸 글자 수만으로 `ok`/`tight`/`truncated`/`unknown`을 역산해 턴 `metadata.context`와 `llm_context_pressure` WARNING 양쪽으로 내보낸다. 상류 추가 호출 없음, 본문 미수록, 한 턴의 최대 압박 호출 기준 |
| 0.14 | 2026-10-15 | ADR-017 개정 — 사용자 메시지 문자 상한을 8,192 → 16,384자로 상향(2.15자/토큰 실측으로 num_ctx 16384에서 역산, 요청받은 32,768자는 조용한 프롬프트 절단을 불러 기각). 검증 실패 사유를 `details.fields`에 노출(입력값 제외), `ValueError`(Malformed JSON)와 `ValidationError`를 분리 |
| 0.1 | 2026-08-10 | 초안. ADR-001~019 등록 |
| 0.2 | 2026-08-10 | ADR-005 확정 (MySQL 8.x). 액션 아이템 #1 해소 |
| 0.3 | 2026-08-10 | Semantic 제안 검토(SEM-REVIEW-001) 반영. ADR-020~027 신규 등록. ADR-009 개정(Domain Pack SoT 유지), ADR-010 개정(3분할 및 게이트 명시). 액션 아이템 #4 해소, #8~12 신규 등록 |
| 0.4 | 2026-08-21 | ADR-028 추가. 독립 제품·Capability/session/policy/type mapping/lifecycle/Future Mutation 경계 반영 |
| 0.5 | 2026-08-21 | ADR-006 개정, ADR-029~032 통합. 영속 DatasetStore, lifecycle 분리, serialization, capability detection, shutdown, retry, Query Cost Guard 반영 |
| 0.6 | 2026-08-26 | 공식 MCP SDK session, 독립 versioned image 배포, 현재 구현·재검토 항목 반영 |
| 0.7 | 2026-08-30 | ADR-017 개정 — mcp.max_response_bytes 재정의(Agent 컨텍스트 보호 → 서버 자원 보호), 기본값 32,768 → 10,485,760 |
| 0.8 | 2026-10-01 | ADR-034 1단계 계측 보정(주장 단위 계수 — 중복 제거·날짜 묶음·occurrences), ADR-035 등록(세션 데이터셋 계보 노출, done 이벤트 warnings 전달) |
| 0.8 | 2026-09-08 | Phase 0 consistency gate. DataLens의 QueryForge wheel runtime 의존 제거, 현재 Dataset/Preview 계약 반영, 세 Session 및 Agent/deadline 소유권 명확화 |
| 0.9 | 2026-09-29 | ADR-033 신규·승인(ACCEPTED) — 무응답 워치독을 활동 기반 생존 판정으로 설계·구현. 실측 트레이스 원인 판정, OBS 계측, progress 이벤트, num_predict 상한, complete() 스트리밍 통일 |
| 0.13 | 2026-10-06 | ADR-037 재작성 — 2축으로 환원: ① 청킹은 저술 시점에 끝난다(`card_unit` 경계 선언·`card_key` 필터·절 제목 맥락) ② FTS5(BM25) 1차 + 서술 카드만 임베딩. 고정 500자 청킹과의 실측 비교(경계 파괴 27개 대 0, 지식 1건당 500자 대 28~158자)를 근거로 수록. 직전 개정의 `terms` 테이블·weight·문서빈도 배제·후보 상한·계층 색인·등급 3종은 BM25가 흡수해 삭제. 주입 예산의 자기모순(카드 3장 + 2,000자) 해소 |
| 0.12 | 2026-10-06 | ADR-037 개정 — 1호 스킬북(13장) 실측 반영: 턴 입력은 등록된 색인이고 생성 공정은 계약이 아님, 카드 분할을 `card_unit`(row/section) 선언 기반으로, 2단 색인 신설(`terms` 테이블 — 1차는 벡터·임베딩 호출 0), 선언 없는 책은 거부 대신 우선순위 강등, 민감 표기 등록 제외, 메타는 manifest 일원화, pull은 별도 step으로 분리·후순위. 인수 기준 SKB-AC-11~17 추가 |
| 0.11 | 2026-10-06 | ADR-036 신규·승인(ACCEPTED) — QueryForge 재배포 계약 추종: 프롬프트를 상류 도구 계약에 맞춤(시간 버킷·조건부 집계·search_columns·join·EMPTY_TIME_RANGE), notice·next_page 통과와 근거 집합 제외, preview 20행·num_ctx 16384·턴 마감 300초·호출 타임아웃 70초 분리. 구 ADR-036(SKILL BOOK) → ADR-037 |
| 0.10 | 2026-10-01 | ADR-037 초안 등록(PROPOSED, 등록 시 번호는 036) — SKILL BOOK 책장: 파일 원본·SQLite 캐시, 별칭 2단 검색, push 주입 + skillbook_search 로컬 도구 |
