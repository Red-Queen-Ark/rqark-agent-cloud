# Architecture Overview

## 1. Project Structure

```
rqark-agent-cloud/
├── main.py                          uvicorn entry (`main.py debug` enables reload)
├── pyproject.toml                   metadata, dependencies, tooling config
├── uv.lock / .python-version        uv lockfile and Python version pin
├── docker-compose.yml / docker-compose.production.yml  local and production compose
├── docker/                          Dockerfile + entrypoint.sh
├── .github/workflows/               release.yml multi-arch image build
├── src/
│   ├── app.py                       FastAPI app factory
│   ├── apps/                        feature routers (chat, voice, asr, workspace, ping)
│   │   ├── chat/                    WebSocket chat: routes, service, runner, room, replay, recover, lock
│   │   ├── voice/                   streaming voice: routes, service, registry
│   │   ├── asr/                     POST /api/asr transcription
│   │   ├── workspace/               sandbox file/skills API (routes, skills)
│   │   └── ping/                    GET /api/ping health check
│   ├── config/                      environment settings
│   ├── middleware/                  CORS and auth (bearer token vs data cloud)
│   ├── utils/                       logging, Redis pool
│   └── libs/                        placeholder (empty)
├── tests/                           pytest suite
├── _docs/                           sandbox and workspace API notes
├── AGENTS.md / CONTRIBUTING.md      agent and contribution rules
├── README.md                        project overview and reference
└── LICENSE
```

## 2. High-Level System Diagram

```
                       ┌────────────────────────────┐
                       │   Clients                  │
                       │  (rqark-tui, web/PWA UI)   │
                       └──────────┬─────────────────┘
                                  │ HTTP / WebSocket (Bearer token / ?token=)
                                  ▼
┌────────────────────────────────────────────────────────────────────┐
│                    rqark-agent-cloud (FastAPI / uvicorn)           │
│  API prefix /api                                                   │
│                                                                    │
│  /api/ping                                                         │
│  /api/chat  ── WS /ws/{session_id}, replay, revert, active         │
│      │                                                             │
│      │ Room runner (rqark-app AgentApp)                            │
│      ├── rqark-core agent loop                                     │
│      ├── rqark-app session/provider rotation                       │
│      └── rqark-sandbox swapped tools (workspace container)         │
│                                                                    │
│  /api/workspace  ── file/stat/upload/archive/skills                │
│  /api/asr        ── one-shot transcription (rqark-voice)           │
│  /api/voice/ws   ── streaming wake/VAD/transcription               │
│  /api/voice/health                                                 │
└─────────┬───────────────────┬───────────────────────┬──────────────┘
          │                   │                       │
          ▼                   ▼                       ▼
   ┌────────────┐    ┌──────────────────┐    ┌─────────────────────┐
   │   Redis    │    │ rqark-data-cloud │    │ Docker daemon       │
   │ pub/sub,   │    │ (auth users/me,  │    │ per-user sandbox    │
   │ replay log,│    │ sessions,        │    │ container           │
   │ locks,     │    │ providers,       │    │ (rqark-sandbox)     │
   │ leases     │    │ projects, skills)│    │ /workspace volume   │
   └────────────┘    └──────────────────┘    └─────────────────────┘
```

Data flow for a chat turn:

```
Client ──WS frame {content, provider, agent, images}──▶ Chat service
Chat service ──▶ Room runner ──▶ rqark-app AgentApp ──▶ rqark-core loop
AgentApp ──▶ rqark-data-cloud (session, provider credentials)
AgentApp ──▶ rqark-sandbox tools ──▶ Docker workspace container
Agent events ──▶ replay.record() (Redis) ──▶ room.publish() (Redis pub/sub) ──▶ client socket
```

## 3. Core Components

### 3.1 FastAPI Application (`src/app.py`)

- **Description**: Application factory creating a FastAPI app with a configurable API prefix, CORS middleware, exception handlers, and a lifespan handler that shuts down chat runners and drains pending writes on exit.
- **Technologies**: FastAPI, uvicorn, Pydantic.
- **Deployment**: Started by `docker/entrypoint.sh` (`uvicorn src.app:create_fastapi_app --factory --workers 2`) or locally via `python main.py`.

### 3.2 Configuration (`src/config/`)

- **Description**: Reads all environment variables at import time for app, CORS, Redis, data cloud, chat, images, speech, and sandbox settings. Sandbox defaults are re-exported from `rqark_sandbox.config`.
- **Technologies**: Python `os.getenv`.
- **Deployment**: Provided via env file / compose environment variables.

### 3.3 Authentication Middleware (`src/middleware/auth.py`)

- **Description**: Extracts bearer tokens from the `Authorization` header and validates them by calling the data cloud `users/me` through `RQArkDataCloudClient`. Maps data cloud failures to `AuthError` responses.
- **Technologies**: FastAPI dependencies, `rqark_app.cloud.client.RQArkDataCloudClient`, `httpx`.
- **Deployment**: In-process middleware/dependency.

### 3.4 Chat Application (`src/apps/chat/`)

- **Description**: WebSocket conversation service per session. Maintains room membership via Redis pub/sub, records a replay log with monotonic sequence numbers, applies a Redis-based per-room chat lock, runs a per-room session runner over `rqark-app`/`rqark-core`, validates image attachments, supports replay and revert HTTP endpoints, and bounds each turn with a per-turn idle/retry watchdog (`CHAT_IDLE_TIMEOUT`/`CHAT_IDLE_CHECK`, driven by `helper._watch_progress` from the chat turn). Routes: `WS /api/chat/ws/{session_id}`, `GET /api/chat/{session_id}/replay`, `POST /api/chat/{session_id}/revert`, `GET /api/chat/sessions/active`.
- **Technologies**: FastAPI WebSocket, Redis (pub/sub, lists, locks), `rqark-app`, `rqark-core`, `rqark-sandbox`, `websockets`.
- **Deployment**: Mounted always; runs inside the uvicorn process.

### 3.5 ASR Application (`src/apps/asr/`)

- **Description**: Single-upload speech-to-text endpoint using `rqark_voice.stt` transcriber and audio decoding. Returns Cantonese normalised text plus duration/elapsed timing; exposes engine health.
- **Technologies**: `rqark-voice`, ffmpeg (for non-WAV decoding).
- **Deployment**: Mounted only when `SPEECH_ENABLED=true`; imports are lazy.

### 3.6 Voice Application (`src/apps/voice/`)

- **Description**: Streaming WebSocket speech service with PCM frame ingestion, optional always-on wake word mode, VAD segmentation, and per-utterance transcription. Admission is limited globally and per user through in-process counting backed by Redis leases. Health endpoint reports connection counts, wake/VAD state, and ASR queue depth.
- **Technologies**: FastAPI WebSocket, `rqark-voice` (openWakeWord, Silero VAD, transcriber), Redis leases.
- **Deployment**: Mounted only when `SPEECH_ENABLED=true`.

### 3.7 Workspace Application (`src/apps/workspace/`)

- **Description**: HTTP API for browsing and manipulating the caller's sandbox `/workspace` (and optional project subdirectory): list, complete, stat, file download, archive download, upload, raw file write, mkdir, move, delete, plus skill list/install/delete. Sensitive files are redacted on read; project ownership is checked against the data cloud.
- **Technologies**: FastAPI, `rqark-sandbox` Workspace DTO/primitive, Docker SDK via `rqark-sandbox`.
- **Deployment**: Mounted only when `SANDBOX_ENABLED=true`; requires the Docker socket on the host.

### 3.8 Ping Application (`src/apps/ping/`)

- **Description**: Unauthenticated `GET /api/ping` returning `{"message": "pong"}`.
- **Technologies**: FastAPI.
- **Deployment**: Always mounted.

### 3.9 Utilities (`src/utils/`)

- **Description**: `logging.py` configures standard logging from `LOG_LEVEL`; `redis.py` lazily creates a shared async Redis connection pool with a 5-second connect timeout and degrades gracefully if Redis is unavailable.
- **Technologies**: `logging`, `redis.asyncio`.
- **Deployment**: In-process.

## 4. Data Stores

| Store | Purpose | Keys / Data | Notes |
| --- | --- | --- | --- |
| Redis | Chat pub/sub, replay, locks, active session discovery, voice leases | `chat:{room}`, `chat:control:{room}`, `chat:replay:{room}`, `chat:seq:{room}`, `chat:busy:{room}`, `voice:user:{user_id}`, `voice:slot:{slot}` | Configured via `REDIS_URL`, or `REDIS_SERVER`/`REDIS_PORT` (default `redis://localhost:6379/0`). Redis is optional: failures degrade to per-worker behavior. |
| rqark-data-cloud | Identity, sessions, providers, projects, skills | Accessed through `RQArkDataCloudClient` | External service at `DATA_CLOUD_URL` (default `http://localhost:7302`). This repository keeps no account store. |
| Sandbox `/workspace` volume | Per-user files and skills | `/workspace`, `/workspace/.rqark/skills/{name}` | Stored in Docker volumes owned by the sandbox container. |
| Docker | Sandbox container lifecycle | Sandbox containers created from `SANDBOX_IMAGE` at `SANDBOX_IMAGE_DIGEST` | Accessed through `/var/run/docker.sock`. |

## 5. External Integrations / APIs

| Integration | Direction | Purpose | Reference |
| --- | --- | --- | --- |
| rqark-data-cloud | Outbound HTTP | Validate bearer tokens (`users/me`), authorize sessions, load projects, download skills, store chat sessions | `DATA_CLOUD_URL`, `DATA_CLOUD_TIMEOUT` |
| Redis | Outbound | Pub/sub, replay, locks, voice leases, active sessions | `REDIS_URL` / `REDIS_SERVER` / `REDIS_PORT` |
| Docker daemon | Outbound | Create/manage sandbox workspace containers | `/var/run/docker.sock` |
| rqark-app / rqark-core | In-process libraries | Agent loop, sessions, provider rotation, event stream | `rqark-app`, `rqark-core` |
| rqark-sandbox | In-process library | Workspace primitives and tool/prompt swapping | `rqark-sandbox` |
| rqark-voice | In-process library | ASR engines, wake word, VAD, post-processing | `rqark-voice` |
| Provider LLM APIs | Indirect, via rqark-app + data-cloud stored provider | Model responses for chat turns | This service never holds the provider key |
| ffmpeg | Local binary | Decode non-WAV audio uploads | Installed in image |

Exposed HTTP/WebSocket API surface (all under `API_PREFIX`, default `/api`):

- `GET /ping`
- `WS /chat/ws/{session_id}`
- `GET /chat/{session_id}/replay`
- `POST /chat/{session_id}/revert`
- `GET /chat/sessions/active`
- `POST /asr`, `GET /asr/health` (when `SPEECH_ENABLED`)
- `WS /voice/ws`, `GET /voice/health` (when `SPEECH_ENABLED`)
- `GET|POST|PUT|PATCH|DELETE /workspace/...` and `/workspace/skills...` (when `SANDBOX_ENABLED`)
- OpenAPI document at `/api/openapi.json`, Swagger UI at `/api/docs`, ReDoc at `/api/redoc` (configurable).

## 6. Deployment & Infrastructure

- **Runtime**: Single container built from `docker/Dockerfile` (uv's Python bookworm slim base image plus system packages `git`, `ca-certificates`, `curl`, `unzip`, `ffmpeg`). Entrypoint runs uvicorn with 2 workers on port 8000.
- **Local deployment**: `docker compose up -d` using `docker-compose.yml`: publishes `8000:8000`, mounts `/var/run/docker.sock`, maps `host.docker.internal`, reads `.env`, points data cloud and Redis at the host, sets `stop_grace_period: 90s`, `restart: unless-stopped`.
- **Production deployment**: `docker-compose.production.yml`: exposes no ports on the compose file, joins external network `rqark-project`, resolves data cloud as `http://server:7302` and Redis as `redis`, `mem_limit` `${MEM_LIMIT:-4g}`, mounts Docker socket, `stop_grace_period: 90s`, `restart: unless-stopped`. Host prerequisites: `/var/run/docker.sock` and a local copy of the sandbox image (pulled before deploy).
- **CI/CD**: `.github/workflows/release.yml` runs on `v*` tags (and manual dispatch restricted to tags) and builds multi-architecture (`linux/amd64`, `linux/arm64`) images with `docker/build-push-action`, pushing to `ghcr.io` as `X.Y.Z` and `X.Y` tags via a manifest merge job. There is no CI test workflow; checks are run locally.
- **Cloud provider**: GHCR (`ghcr.io`) for images; production host networking uses the `rqark-project` Docker network. Cloud hosting provider: TBD.
- **Monitoring**: No dedicated monitoring stack in repository. Health endpoints: `/api/ping`, `/api/asr/health`, `/api/voice/health`. Logging to stdout via standard logging configured by `LOG_LEVEL`. External monitoring: TBD.

## 7. Security Considerations

- **Authentication**:
  - HTTP routes use `Authorization: Bearer <token>` validated against the data cloud `users/me`.
  - WebSockets (`/api/chat/ws/{session_id}`, `/api/voice/ws`) accept token via `?token=` query parameter; authentication failure closes with `4401`.
  - Data cloud errors map to `AuthError` codes (e.g., `UNAUTHORIZED`, `FORBIDDEN`).
- **Authorization**:
  - Chat session access is checked via data cloud session authorization (`authorize_session`), rejecting unowned sessions with 403 / close `4403`.
  - Redis keys are namespaced by `user_id:session_id` derived from the data cloud user id.
  - Workspace project access is checked against the data cloud, and paths are constrained to the sandbox `/workspace` (path traversal/symlink escapes rejected by `rqark-sandbox`).
  - Voice connections are capped per account and globally (`VOICE_MAX_PER_USER`, `VOICE_MAX_CONNECTIONS`) with Redis leases.
- **Data Encryption**:
  - Transport encryption: TBD (no TLS configuration in repository; expected to terminate upstream).
  - At-rest encryption: TBD.
- **Key Security Tools/Practices**:
  - Provider credentials remain in the data cloud; this service does not store keys.
  - Sensitive workspace files (`.env*`, `.git/config`, `.npmrc`, `.netrc`, `.git-credentials`, `.pypirc`, SSH keys, etc.) are redacted on HTTP read with `X-Content-Redacted: true`.
  - Sandbox image pinned by digest (`SANDBOX_IMAGE_DIGEST`) to prevent tag drift.
  - Known risks documented in `_docs/sandbox.md`: Docker socket is mounted into the app container (host-root equivalent); tokens may be written into sandbox `.git/config`; no egress allowlist; no idle container reaper yet; TOCTOU window in workspace path checks.

## 8. Development & Testing Environment

- **Python**: version declared in `pyproject.toml` (`requires-python`) and `.python-version`.
- **Dependency management**: `uv` (`uv sync`, `uv run ...`).
- **Local setup**:
  ```bash
  uv sync
  python main.py          # port 8000
  python main.py debug    # reload enabled
  ```
  Requires Redis and a reachable data cloud; `.env` points at localhost defaults.
- **Testing framework**: `pytest` with `pytest-asyncio` (`asyncio_mode = "auto"`), tests in `tests/`.
  ```bash
  uv run pytest
  ```
- **Code quality tools**:
  - `ruff` (lint + format; line length 240, single quotes, target version from `pyproject.toml`, rules E/F/I/N/W with E501 ignored).
  - `ty` type checker (`uv run ty check --fix`, excludes `tests/`).
  - `pyright` and `mypy` for type safety confirmation.
- **Coding rules**: No code comments/annotations in this repository. Commits/PRs/releases follow `CONTRIBUTING.md`; no CI test workflow, run checks locally.

## 9. Future Considerations / Roadmap

From repository documents (`README.md`, `_docs/`):

- Rate limiting for workspace and auth requests (should be added at gateway or Redis).
- ETag / `If-Match` support for workspace writes.
- Resumable uploads and range downloads.
- Zip streaming error handling; streaming truncates after headers (known limitation).
- Sandbox container reaper to stop idle containers (volumes retained).
- Environment egress proxy with allowlist for sandbox containers.
- Narrow Docker socket access using a socket proxy.
- Credential helper proxy for git clone tokens instead of writing tokens into `.git/config`.
- In-process `_locks` dictionary in `rqark-sandbox` `workspace.py` cleanup to avoid long-term leaks.
- Worker-count caution: `_runners`/`_locks` are per-process; the entrypoint runs 2 workers.
- Opus audio support for the voice socket; the socket expects PCM s16le at 32KB/s.
- Any other roadmap: TBD.

## 10. Project Identification

- **Project Name**: rqark-agent-cloud (Red Queen Ark Agent Cloud)
- **Primary Contact/Team**: RedQueenArk
- **License**: MIT

## 11. Glossary / Acronyms

- **RQArk**: Red Queen Ark, the umbrella ecosystem for this project.
- **rqark-core**: Stateless agent engine library.
- **rqark-app**: Stateful agent engine library built on rqark-core (sessions, providers, agents).
- **rqark-data-cloud**: Data and identity service (accounts, stored data, provider credentials).
- **rqark-sandbox**: Docker-based workspace library providing file, shell, and git tools.
- **rqark-voice**: Speech library providing ASR, TTS, wake word, VAD, and post-processing.
- **rqark-task**: Worker that runs scheduled agent tasks (not called by this service).
- **ASR**: Automatic Speech Recognition.
- **VAD**: Voice Activity Detection.
- **TTS**: Text To Speech.
- **PCM**: Pulse-Code Modulation (raw audio format; expected `pcm_s16le`, mono, 16kHz).
- **OpenCC**: Open Chinese Convert library; used for `s2hk` conversion to Hong Kong Traditional.
- **Wake word**: A phrase detected by an always-on listening stage (`openWakeWord` ONNX models).
- **openWakeWord**: Wake-word detection framework used by rqark-voice.
- **Silero VAD**: Voice activity detection model used by rqark-voice.
- **GHCR**: GitHub Container Registry.
- **uvicorn**: ASGI server running the FastAPI application.
- **uv**: Python package/environment manager.
- **room**: A namespaced chat channel keyed by `user_id:session_id`.
- **replay**: Redis-backed transcript log of chat frames with sequence numbers.
- **lease**: Time-expiring Redis key used to count voice connections across workers.
- **digest**: SHA-256 content address pinning a container image.
