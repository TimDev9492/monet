# Monet

Monet is a self-hosted transaction-extraction service. It accepts payment screenshots, receipts and voice notes, uses a locally hosted multimodal model through Ollama to extract payment details, and creates transactions in [ezBookkeeping](https://github.com/mayswind/ezbookkeeping).

This deployment adds an MCP layer to the original Monet architecture:

- **Monet** — FastAPI upload API, media preparation, extraction orchestration and direct ezBookkeeping transaction creation.
- **Ollama** — local multimodal LLM inference.
- **Ollama MCP Bridge** — Ollama-compatible `/api/chat` proxy that connects MCP tools and orchestrates tool calls.
- **ezBookkeeping MCP** — exposes selected ezBookkeeping tools to the bridge.
- **Scalable Capital MCP** — remote MCP server authenticated through OAuth using `mcp-remote`.

The model and financial services run on infrastructure you control. Scalable Capital is a remote service and its MCP connection necessarily communicates with Scalable's servers.

## Contents

- [Architecture and request flow](#architecture-and-request-flow)
- [Repository layout](#repository-layout)
- [Requirements](#requirements)
- [Initial setup](#initial-setup)
- [Environment variables](#environment-variables)
- [MCP configuration and secrets](#mcp-configuration-and-secrets)
- [GPU acceleration](#gpu-acceleration)
- [Starting, stopping and updating](#starting-stopping-and-updating)
- [OAuth setup and persistence](#oauth-setup-and-persistence)
- [Health checks and troubleshooting](#health-checks-and-troubleshooting)
- [Monet API](#monet-api)
- [Security notes](#security-notes)

## Architecture and request flow

```text
Client
  |
  | POST /upload (Bearer API_TOKEN)
  v
Monet (FastAPI)
  |-- prepares image/audio
  |-- retrieves ezBookkeeping accounts/categories/tags
  |
  | POST /api/chat
  v
Ollama MCP Bridge
  |-- forwards model inference to Ollama
  |-- makes configured MCP tools available to the model
  |
  +--------------------------+
  |                          |
  v                          v
Ollama                   MCP servers
(local model)              |-- ezBookkeeping MCP
                           |-- Scalable Capital MCP
```

The bridge listens on container port `11434` and forwards model requests to Ollama at `http://ollama:11434`. Monet must use `http://ollama-mcp-bridge:11434` as its Ollama URL so model requests pass through the MCP integration. Do not point Monet directly at the `ollama` service if it is expected to use MCP tools.

The host does not need to publish Ollama's or the bridge's chat port. Compose's private network makes those services reachable to each other. The only default host-published ports are:

- Monet: `127.0.0.1:8000` (configurable with `MONET_PORTS`).
- Scalable OAuth callback: `127.0.0.1:3335` (configurable with `MCP_OAUTH_CALLBACK_PORT`).

The callback is bound to loopback on the host. `mcp-remote` listens on the corresponding port inside the bridge container.

### Upload processing

The Monet application supports screenshots, audio notes, or both. The existing application workflow is:

1. Authenticate the upload with Monet's `API_TOKEN`.
2. Normalize images (including EXIF orientation, resizing and JPEG conversion) and audio (FFmpeg, 16 kHz mono WAV).
3. Retrieve account, category and merchant-tag information from ezBookkeeping.
4. Send prepared media and a structured-output request to the configured Ollama-compatible endpoint.
5. Validate extracted fields and filter unsupported or low-confidence results.
6. Create valid expense/income transactions in ezBookkeeping.
7. Optionally publish a result/error notification through ntfy.

The upload endpoint accepts the media and returns before background processing has necessarily completed. Transfers are not currently recorded. Screenshot information takes precedence over conflicting audio details when both are submitted. `spread_months` can split a payment into equal monthly transactions (supported range 1–36); rounding remainder goes into the final installment. Duplicate markers are derived from uploaded media hashes and stored in transaction comments.

## Repository layout

The deployment files should be arranged approximately like this:

```text
monet/
├── src/
│   └── app.py
├── ollama-mcp-bridge/
│   └── Dockerfile
├── mcp-auth/                 # runtime OAuth state; do not commit
├── .env                      # local secrets/config; do not commit
├── .env.example              # safe template; commit this
├── .gitignore
├── Dockerfile                # Monet image
├── requirements.txt
├── compose.yml
├── compose.gpu.yml            # optional NVIDIA override
├── mcp-config.json            # runtime config with env placeholders
└── README.md
```

If the repository currently uses `compose.yml.example`, copy it to `compose.yml` and maintain the example alongside it. This README assumes the active Compose file is named `compose.yml`.

## Requirements

- Docker Engine with Docker Compose v2 or newer.
- Ollama-compatible model supporting the media inputs used by the application.
- ezBookkeeping with its API enabled and, if using its MCP server, MCP enabled.
- An ezBookkeeping API token for Monet's direct API integration.
- A separate ezBookkeeping MCP token for the MCP server (if using that server).
- For Scalable Capital: an account with MCP/agentic access enabled and OAuth authorization.
- For NVIDIA acceleration: a working host NVIDIA driver and NVIDIA Container Toolkit configured for Docker.

A GPU is optional. Ollama can run on CPU; a supported NVIDIA GPU can accelerate inference. The model may be partially offloaded to system RAM if it does not fit in available VRAM.

## Initial setup

### 1. Prepare configuration files

Copy the environment template and edit it:

```bash
cp .env.example .env
$EDITOR .env
```

Generate a Monet upload token:

```bash
openssl rand -hex 24
```

Set the result as `API_TOKEN`. Set the ezBookkeeping base URL, Monet's ezBookkeeping API token, account/category names and the MCP token/URL as described below.

Create the OAuth state directory:

```bash
mkdir -p mcp-auth
chmod 700 mcp-auth
```

Create the runtime Compose and MCP config files from the examples if needed:

```bash
cp compose.yml.example compose.yml
cp mcp-config.json.example mcp-config.json
```

Do not overwrite existing working files without first reviewing and merging the examples.

### 2. Configure ezBookkeeping

Monet's direct integration and the ezBookkeeping MCP server are two distinct connections:

- `EBK_URL` and `EBK_TOKEN` are used by the Monet application.
- `EBK_MCP_URL` and `EBK_MCP_TOKEN` are used by the MCP bridge.

Enable ezBookkeeping's MCP endpoint in its configuration and generate an MCP token in the ezBookkeeping user security settings. The MCP endpoint is normally the instance URL plus `/mcp`. Check the endpoint and token format against your ezBookkeeping version.

Account names and category names in `.env` must match existing ezBookkeeping resources. `EBK_ACCOUNT_MAP` is a JSON object mapping normalized payment methods (for example `paypal`, `cash`, `bank_account`) to account names.

### 3. Build and start

```bash
docker compose config
docker compose up -d --build
```

`docker compose config` renders the merged configuration and catches missing required variables or YAML errors. Treat its output as sensitive because resolved environment values may be visible.

Check startup:

```bash
docker compose ps
docker compose logs -f ollama-mcp-bridge
docker compose logs -f monet
```

The bridge waits for Ollama's health check. Monet waits for the bridge's health check, which only succeeds after bridge application startup. The bridge startup logs should report connected MCP servers and a total tool count.

### 4. Download the model

The default model in `.env.example` is `gemma4:e4b`:

```bash
docker compose exec ollama ollama pull "$MODEL"
docker compose exec ollama ollama list
```

If your shell does not have the `.env` variables exported, use the literal model name shown in `.env` or run `docker compose exec ollama ollama pull gemma4:e4b`.

Choose a model compatible with the image/audio payloads and structured JSON output used by the application.

### 5. Verify

```bash
curl http://127.0.0.1:8000/health
docker compose ps
```

The Monet health endpoint should report its configured model. The bridge health endpoint is available internally at `http://ollama-mcp-bridge:11434/health`; from the host, publish a temporary port mapping if you need to query it directly, or run the request from another Compose container.

## Environment variables

`.env.example` is the canonical list of deployment variables. Copy it to `.env`; do not commit `.env`.

### Ports and service endpoints

| Variable | Example/default | Purpose |
|---|---|---|
| `MONET_PORTS` | `127.0.0.1:8000:8000` | Host-to-container port mapping for Monet. Docker syntax is `HOST_IP:HOST_PORT:CONTAINER_PORT`. |
| `MCP_OAUTH_CALLBACK_PORT` | `3335` | Host and container callback port used by `mcp-remote`; keep the Compose mapping and MCP config argument in sync. |
| `OLLAMA_URL` | Set in Compose | Monet's Ollama-compatible endpoint. It must point to `http://ollama-mcp-bridge:11434` in this stack. |
| `EBK_URL` | Your ezBookkeeping URL | Monet's direct ezBookkeeping API base URL. |
| `EBK_MCP_URL` | `https://your-host/mcp` | ezBookkeeping MCP endpoint used by the bridge. |
| `SCALABLE_MCP_URL` | `https://mcp.scalable.capital/mcp` | Scalable Capital's remote MCP endpoint. |

Do not publish host port `11434` for both Ollama and the bridge. They use the same container port on separate services; Docker's internal DNS names distinguish them. The default configuration does not publish either chat port to the host.

### Credentials

| Variable | Used by | Purpose |
|---|---|---|
| `API_TOKEN` | Monet | Bearer token clients send to Monet's `/upload` endpoint. |
| `EBK_TOKEN` | Monet | ezBookkeeping API token for Monet's direct transaction operations. |
| `EBK_MCP_TOKEN` | MCP bridge | ezBookkeeping MCP bearer token. Injected into the MCP config at runtime; it is not written into the JSON file. |
| OAuth state in `mcp-auth/` | `mcp-remote` | Persisted Scalable Capital OAuth credentials/tokens. |

Use separate tokens for Monet's direct API integration and ezBookkeeping MCP unless your ezBookkeeping setup explicitly supports and you intend to reuse a token. Never commit `.env`, `mcp-auth/`, or rendered Compose output containing secrets.

### Monet extraction variables

| Variable | Default | Description |
|---|---:|---|
| `MODEL` | `gemma4:e4b` | Ollama model used for extraction. |
| `MAX_SIDE` | `1280` | Maximum normalized image dimension in pixels. |
| `MIN_CONFIDENCE` | `0.5` | Minimum model confidence for creating a transaction. |
| `NUM_CTX` | `4096` | Context window configured for Ollama requests. |
| `MAX_AUDIO_SECONDS` | `30` | Maximum audio duration. The application also enforces its upload-size limit. |

### ezBookkeeping mapping variables

| Variable | Example | Description |
|---|---|---|
| `EBK_TIMEZONE` | `Europe/Berlin` | Timezone for transaction date handling. |
| `EBK_DEFAULT_ACCOUNT` | `Primary Bank Account` | Default account when a payment method has no mapping. |
| `EBK_ACCOUNT_MAP` | `{"paypal":"PayPal","cash":"Cash"}` | JSON map of payment method to account name. |
| `EBK_FALLBACK_EXPENSE_CATEGORY` | `Miscellaneous / Other Expense` | Fallback expense category. |
| `EBK_FALLBACK_INCOME_CATEGORY` | `Miscellaneous / Other Income` | Fallback income category. |
| `EBK_MERCHANT_TAGS` | `true` | Enable/disable merchant tagging. |

The default account and fallback categories are examples; create or rename them in ezBookkeeping to match your configuration.

### Notifications

| Variable | Default | Description |
|---|---|---|
| `NTFY_TOPIC` | empty | Empty disables ntfy notifications. |
| `NTFY_URL` | `https://ntfy.sh` | ntfy server base URL. |

### Ollama runtime settings

| Variable | Default | Description |
|---|---:|---|
| `OLLAMA_NUM_PARALLEL` | `1` | Maximum parallel model requests. |
| `OLLAMA_MAX_LOADED_MODELS` | `1` | Maximum simultaneously loaded models. |
| `OLLAMA_KEEP_ALIVE` | `5m` | Model keep-alive duration. |

The Ollama service is resource-limited in `compose.yml` (CPU and memory). Adjust those limits for your host; they are not application environment variables.

## MCP configuration and secrets

The bridge supports environment-variable expansion in string values in `mcp-config.json` using `${env:VARIABLE_NAME}`. This is the intended way to keep remote MCP authorization headers out of the committed JSON configuration.

The ezBookkeeping entry in `mcp-config.json` should look like:

```json
{
  "ezbookkeeping": {
    "url": "${env:EBK_MCP_URL}",
    "headers": {
      "Authorization": "Bearer ${env:EBK_MCP_TOKEN}"
    },
    "toolFilter": {
      "mode": "exclude",
      "tools": ["add_transaction", "delete_transaction"]
    }
  }
}
```

The full example file in `mcp-config.json.example` also contains the Scalable Capital entry. The Compose service explicitly passes `EBK_MCP_URL`, `EBK_MCP_TOKEN` and the Scalable endpoint into the bridge container. The bridge expands the placeholders while loading the config. The bearer token therefore does not need to appear in `mcp-config.json`.

The tool filter above preserves the current setup's exclusion of `add_transaction` and `delete_transaction`. Review available tool names and permissions before changing it.

### Scalable Capital OAuth

Scalable Capital is configured as a stdio child process using `mcp-remote`, which bridges the remote Streamable HTTP MCP endpoint to a local stdio MCP connection. The OAuth callback port is passed to `mcp-remote`. The callback is bound to `0.0.0.0` inside the bridge container so Docker can forward the host's loopback-published port to it; the advertised callback hostname remains `localhost`.

The OAuth credential directory is mounted persistently:

```yaml
- ./mcp-auth:/data/mcp-auth
```

Do not delete this directory unless you intentionally want to discard the stored OAuth state and authorize again. Restrict its permissions:

```bash
chmod 700 mcp-auth
```

If the OAuth callback port is changed in `.env`, the Compose port mapping and `mcp-config.json` argument both use the same `MCP_OAUTH_CALLBACK_PORT` value.

## GPU acceleration

The base `compose.yml` is CPU-compatible and does not request a GPU. NVIDIA users can enable GPU access for Ollama by merging the optional `compose.gpu.yml` override:

```yaml
services:
  ollama:
    gpus: all
```

Set this in `.env`:

```dotenv
COMPOSE_FILE=compose.yml:compose.gpu.yml
```

For CPU-only operation:

```dotenv
COMPOSE_FILE=compose.yml
```

Then recreate the services:

```bash
docker compose down
docker compose up -d
```

On Linux with NVIDIA, the host driver and NVIDIA Container Toolkit must be installed and configured for Docker first. Verify passthrough independently:

```bash
docker run --rm --gpus all ubuntu:24.04 nvidia-smi
```

Check Ollama's allocation after loading/running a model:

```bash
docker compose exec ollama ollama ps
watch -n 1 nvidia-smi
```

The `PROCESSOR` column in `ollama ps` indicates CPU/GPU allocation. A model larger than available VRAM may be split between GPU and system RAM.

If you prefer not to use `COMPOSE_FILE` in `.env`, start with explicit files:

```bash
docker compose -f compose.yml -f compose.gpu.yml up -d
```

## Starting, stopping and updating

Start:

```bash
docker compose up -d
```

Rebuild images after changing a Dockerfile or application dependencies:

```bash
docker compose up -d --build
```

Stop and remove containers/networks (persistent named volumes and bind-mounted OAuth data remain):

```bash
docker compose down
```

Follow all logs:

```bash
docker compose logs -f
```

The bridge image installs Python dependencies and `mcp-remote` during image build. Its runtime command uses `uv run --no-sync` to avoid dependency synchronization on every container start. If you change bridge dependencies or the pinned `mcp-remote` version in `ollama-mcp-bridge/Dockerfile`, rebuild the bridge:

```bash
docker compose build ollama-mcp-bridge
docker compose up -d ollama-mcp-bridge
```

Pull a newer model:

```bash
docker compose exec ollama ollama pull "$MODEL"
```

## OAuth setup and persistence

On first startup, `mcp-remote` may print an authorization URL or open an OAuth browser flow. Complete the Scalable Capital login, two-factor authentication and consent steps. The callback reaches the bridge container through the published callback port.

The bridge logs should eventually show the Scalable server connected and its tools discovered. OAuth credentials are stored under `/data/mcp-auth` inside the container and persisted on the host in `./mcp-auth`.

If authorization needs to be repeated, inspect Scalable's account/security settings and the `mcp-remote` logs before deleting the credential directory. Deleting the directory removes persisted OAuth state.

## Health checks and troubleshooting

### Service readiness

```bash
docker compose ps
docker compose logs --tail=150 ollama
docker compose logs --tail=200 ollama-mcp-bridge
docker compose logs --tail=150 monet
```

Startup ordering is health-based:

1. Ollama must pass its `ollama list` health check.
2. The bridge starts and connects to configured MCP servers.
3. The bridge health check must pass.
4. Monet starts.

`depends_on` with `condition: service_healthy` controls startup ordering; it does not automatically restart an already-running dependent service whenever a dependency later becomes unhealthy.

### Bridge says it has no MCP tools

Check the bridge logs for each configured MCP server and its discovered tools. A failed MCP server may be skipped while other servers still start. Confirm:

- `mcp-config.json` is valid JSON.
- `EBK_MCP_URL` and `EBK_MCP_TOKEN` are present in the bridge container.
- The ezBookkeeping MCP feature is enabled and reachable from the bridge container.
- Scalable OAuth has been completed and the `mcp-auth/` mount is writable/persistent.

You can check that required variables exist without printing their values:

```bash
docker compose exec ollama-mcp-bridge sh -lc \
  'test -n "$EBK_MCP_URL" && test -n "$EBK_MCP_TOKEN" && echo "ezBookkeeping MCP environment is set"'
```

### Monet cannot connect to its model endpoint

Inside the Compose network, Monet must use:

```text
http://ollama-mcp-bridge:11434
```

The bridge in turn must use:

```text
http://ollama:11434
```

Do not set the Ollama container's `OLLAMA_URL` to the bridge; `OLLAMA_URL` belongs on the bridge as its upstream Ollama address.

### Model not found

```bash
docker compose exec ollama ollama list
docker compose exec ollama ollama pull gemma4:e4b
```

Make sure `.env` `MODEL` matches a model installed in Ollama.

### Monet accepts an upload but no transaction appears

Uploads are processed asynchronously. Inspect Monet logs and verify the ezBookkeeping API token, URL, account/category names, confidence threshold and model output. Confirm the transaction direction is supported (expenses and income; transfers are not currently recorded).

### Audio processing fails

Check FFmpeg inside Monet:

```bash
docker compose exec monet ffmpeg -version
```

The project Dockerfile should install FFmpeg.

## Monet API

The API behavior below describes the application documented in the previous README.

### Health

```http
GET /health
```

```bash
curl http://127.0.0.1:8000/health
```

### Upload screenshot/receipt

```bash
curl -X POST http://127.0.0.1:8000/upload \
  -H "Authorization: Bearer YOUR_MONET_API_TOKEN" \
  -F "file=@receipt.jpg"
```

### Upload audio

```bash
curl -X POST http://127.0.0.1:8000/upload \
  -H "Authorization: Bearer YOUR_MONET_API_TOKEN" \
  -F "audio=@payment.m4a"
```

### Upload image and audio together

```bash
curl -X POST http://127.0.0.1:8000/upload \
  -H "Authorization: Bearer YOUR_MONET_API_TOKEN" \
  -F "file=@payment.png" \
  -F "audio=@payment.m4a"
```

### Spread a payment over months

```bash
curl -X POST http://127.0.0.1:8000/upload \
  -H "Authorization: Bearer YOUR_MONET_API_TOKEN" \
  -F "file=@receipt.jpg" \
  -F "spread_months=3"
```

The upload response indicates acceptance, not completion of the background transaction creation.

## Security notes

- Keep `.env`, `mcp-auth/` and any backups containing OAuth state private. Add them to `.gitignore`.
- Commit `.env.example` and `mcp-config.json.example`, never their secret-bearing runtime counterparts.
- The ezBookkeeping MCP bearer token is injected from `EBK_MCP_TOKEN`; do not put it literally in `mcp-config.json`.
- The Monet API token, ezBookkeeping API token and ezBookkeeping MCP token have different purposes. Keep them distinct where the upstream service allows.
- The bridge's chat API and Ollama API are not published to the host in the example Compose file. Keep them on the private Compose network.
- Monet is bound to localhost by default. Use a reverse proxy with HTTPS and suitable access controls for remote access.
- The OAuth callback is published on host loopback only. Do not expose it publicly.
- The bridge may expose write-capable MCP tools. The example excludes ezBookkeeping `add_transaction` and `delete_transaction` tools from the MCP model tool list, while Monet itself still creates transactions through its direct API integration.
- Review tool permissions at the upstream provider. A local tool filter is not a substitute for least-privilege credentials.
- AI extraction can be wrong. Review confidence thresholds, fallback categories and transaction results.

## Technology

- Python, FastAPI, Uvicorn, Pydantic and HTTPX
- Pillow and pillow-heif for image processing
- FFmpeg for audio conversion
- Ollama for local multimodal inference
- `jonigl/ollama-mcp-bridge` for Ollama-compatible MCP tool orchestration
- `mcp-remote` for Scalable Capital OAuth/remote MCP transport
- Docker Compose for service orchestration
- ezBookkeeping for transaction storage
- ntfy for optional notifications

## Acknowledgements

- [Ollama](https://ollama.com/)
- [Ollama MCP Bridge](https://github.com/jonigl/ollama-mcp-bridge)
- [mcp-remote](https://github.com/punkpeye/mcp-remote)
- [ezBookkeeping](https://github.com/mayswind/ezbookkeeping)
- [FastAPI](https://fastapi.tiangolo.com/)
- [ntfy](https://ntfy.sh/)

## License

Check the repository's license file for the applicable terms.
