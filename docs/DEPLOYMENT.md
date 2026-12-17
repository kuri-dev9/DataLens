# DataLens Phase 0 test-server deployment

## Topology and ownership

This repository deploys only the versioned `datalens:0.1.0` image. QueryForge and
Ollama remain independently deployed services, and MySQL is reachable only through
QueryForge. External testers call the published DataLens HTTP port; they do not need
QueryForge endpoints or credentials.

QueryForge must be deployed using its own image and Compose contract. Its named volume
mounted at `/var/lib/queryforge` retains Parquet datasets, `datasets.sqlite3`, the
catalog snapshot, and interaction logs across container replacement. DataLens does not
create or manage that volume. QueryForge must be configured with a read-only MySQL
account and its catalog refresh must be completed before the live Agent test.

## Prerequisites

- Docker Engine with the Docker Compose plugin
- `curl` on the test server
- A running QueryForge deployment and a DataLens-specific QueryForge API key
- A running Ollama service with the configured model already installed
- Network reachability from the DataLens container to both services
- A read-only MySQL target reachable from QueryForge

Do not use `127.0.0.1` for a dependency running outside the DataLens container. Use a
container DNS name on a shared operator-managed network, or a routable server hostname/IP.
On Docker Desktop only, `host.docker.internal` can address a host service. The supplied
Compose file intentionally does not own or join QueryForge/Ollama lifecycle.

## Configure

```sh
cp .env.example .env
vi .env
```

Replace every placeholder and set at least:

- `DATALENS_API_KEY`
- `DATALENS_QUERYFORGE_API_KEY`, only if QueryForge has API keys (`QUERYFORGE_CLIENTS`); leave it empty otherwise
- `DATALENS_QUERYFORGE_ENDPOINT`, ending in `/mcp`
- `DATALENS_QUERYFORGE_DATA_BASE_URL`, the same QueryForge origin without `/mcp`
- `DATALENS_OLLAMA_BASE_URL` and `DATALENS_OLLAMA_MODEL`
- request, session, Agent, QueryForge, and Ollama timeout/policy values as needed

`DATALENS_HTTP_HOST=0.0.0.0` is required inside the container. `DATALENS_BIND_HOST` and
`DATALENS_BIND_PORT` control host publication (default host port `20005`; the container
keeps listening on `DATALENS_HTTP_PORT=8000`). Keep the default bind host `127.0.0.1`
unless a reverse proxy, firewall, and test-server access policy explicitly permit remote
access. Completed `.env` files must remain server-side and uncommitted. Docker/Compose
secret injection may be used instead, provided the same environment names reach the
container.

## CPU-only embedding server (optional)

DataLens learns from successful turns and needs an embedding model to recall them.
By default it reuses the LLM Ollama, which loads `bge-m3` onto the GPU. When GPU
memory is tight, Ollama evicts the LLM to make room and reloads it on the next call;
DataLens embeds twice per turn, so a tight GPU turns into two model reloads per turn.

`docker-compose.embeddings.yml` runs a second Ollama with no GPU devices attached.
This is physical isolation rather than a `CUDA_VISIBLE_DEVICES` convention, so the
embedding model cannot reach the GPU regardless of the host configuration.

```sh
docker compose -f docker-compose.yml -f docker-compose.embeddings.yml up -d
docker compose -f docker-compose.yml -f docker-compose.embeddings.yml \
  exec ollama-embed ollama pull bge-m3
```

Then point DataLens at it. Both services share the Compose project network, so the
service name resolves directly.

```sh
DATALENS_EMBEDDING_BASE_URL=http://ollama-embed:11434
```

`bge-m3` is a 568M-parameter model and each turn embeds two short strings, so CPU
latency stays far below a single LLM round trip. An OpenAI-compatible server such as
`llama-server --embeddings` works too; set `DATALENS_EMBEDDING_API=openai`.

If the embedding server is unreachable, turns still complete without recall. Check
`GET /v1/ready` — `checks.memory` reports `ok`, `unavailable`, or `disabled`.

## Deploy and check

```sh
./dl.sh preflight
./dl.sh rebuild
./dl.sh status
./dl.sh health
./dl.sh smoke
```

`preflight` validates configuration syntax, placeholders, Docker, and Compose without
contacting dependencies. `health` checks unauthenticated liveness and authenticated
QueryForge/Ollama readiness. `smoke` creates and deletes a DataLens session without an
LLM completion.

After QueryForge, its external MySQL, and Ollama are ready, run the final live path:

```sh
./dl.sh agent-check
```

This performs three Korean turns through DataLens HTTP only and deletes the session in a
`finally` path. It does not call QueryForge HTTP/MCP directly.

Operational commands:

```sh
./dl.sh logs
./dl.sh restart
./dl.sh down
./dl.sh up
```

`down` does not delete volumes. DataLens keeps its persistent state in the
`datalens-memory` volume (`/var/lib/datalens`): learned memory, evidence/agent traces, and —
since ADR-038 — conversations. Session *runtime* state (QueryForge Application Session,
dataset lineage) stays in memory. Container logs go to stdout/stderr and are available through
`docker compose logs`.

## 대화 보존 (ADR-038)

세션은 두 층이다. **대화**(질문·답 기록)는 `DATALENS_MEMORY_PATH`(기본
`/var/lib/datalens/memory.sqlite3`)의 `conversations`·`conversation_turns` 표에 남고, **실행 상태**
(QueryForge 세션·데이터셋 계보)는 메모리에 있다가 `DATALENS_SESSION_TTL_SECONDS`(기본 1800초) 유휴나
재시작에 거둬진다. 거둬진 뒤 같은 `session_id`로 질문이 오면 대화 기록으로 이력을 다시 채워 이어 간다
(응답 `metadata.resumed=true`, 앞 데이터셋은 되살리지 않는다).

| 변수 | 기본 | 뜻 |
|---|---|---|
| `DATALENS_CONVERSATION_STORE` | `sqlite` | `sqlite` 면 대화를 디스크에 남긴다. `memory` 면 예전처럼 만료·재시작에 대화까지 사라지고 대화 조회 API는 503 `DL_CONVERSATION_DISABLED` |
| `DATALENS_CONVERSATION_RETENTION_DAYS` | `30` | 마지막 턴(턴이 없으면 만든 시각)에서 이 일수가 지나면 지운다 |
| `DATALENS_CONVERSATION_MAX` | `2000` | 대화 개수 상한. 넘으면 오래된 것부터 지운다 |

- 메모리 기능 스위치 `DATALENS_MEMORY_ENABLED` 와 **독립**이다. 메모리를 꺼도 대화 저장은 같은 파일·볼륨으로 동작한다.
- 정리는 세션 만료 거두기(요청마다 도는 `reap_expired`)에 얹혀 최대 60초에 한 번 돈다. 실행 상태가 살아 있는 대화는 지우지 않는다.
- **대화 원문이 디스크에 남는다.** 사용자 턴은 모델에 보낸 원문(graphio 증거팩 포함)과 표시용 질문, 어시스턴트
  턴은 최종 답이다. 같은 파일의 `agent_traces`·`evidence_turns` 와 같은 범주지만, 보존 기간은 운영 정책에 맞춰
  정한다. 즉시 지우려면 `DELETE /v1/sessions/{id}` (대화 행까지 삭제)를 쓴다.
- SQLite 는 WAL 로 연다(`memory.sqlite3-wal`·`-shm` 파일이 생긴다). 볼륨을 백업할 때 세 파일을 함께 둔다.

## Shutdown behavior

Compose sends SIGTERM and allows 40 seconds before forced termination. The ASGI lifespan
stops accepting new work, releases every remaining QueryForge Application Session on a
best-effort basis, then closes Ollama HTTP and MCP resources. A failed release neither
blocks other sessions nor exposes the QueryForge session identifier. Complex active-turn
draining remains a live-verification item.

## Versioning and health

The default image is `datalens:0.1.0`, independently versioned from QueryForge. Override
`DATALENS_IMAGE` only with another immutable/versioned release tag; do not rely on `latest`
as the sole deployment identity. The Docker healthcheck uses `/v1/health` and needs no
secret. `/v1/ready` requires the DataLens API key and is intentionally checked by
`./dl.sh health`, not by Docker.
