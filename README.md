# Monet

Monet is a self-hosted transaction extraction service that turns payment screenshots, receipts, and voice notes into structured financial transactions in [ezBookkeeping](https://github.com/mayswind/ezbookkeeping).

It uses a locally hosted multimodal Large Language Model (LLM) through [Ollama](https://ollama.com/) to identify payments, extract relevant information, and automatically create corresponding transactions in ezBookkeeping.

Everything runs on your own infrastructure. No external AI API or cloud-based LLM is required.

## Features

- **Screenshot processing:** Extract payments from bank notifications, PayPal, card payment notifications, receipts, and banking applications.
- **Voice note processing:** Extract transactions from spoken descriptions of purchases and received payments.
- **Combined input:** Submit a screenshot together with a voice note. The voice note can provide additional context, such as what was purchased or which category to use.
- **Multiple transactions:** Extract multiple payments from a single input.
- **Automatic categorization:** Match extracted transactions against categories configured in ezBookkeeping.
- **Account mapping:** Automatically select the appropriate ezBookkeeping account based on the payment method.
- **Merchant tagging:** Automatically create and assign merchant tags.
- **Duplicate protection:** Prevent duplicate transactions using unique markers.
- **Installment spreading:** Distribute a transaction across multiple consecutive months.
- **Notifications:** Optionally send processing results and errors through [ntfy](https://ntfy.sh/).
- **Privacy:** AI inference runs locally using Ollama.

## Architecture

Monet consists of three primary components:

| Component | Responsibility |
|---|---|
| Monet | FastAPI webserver responsible for receiving uploads, preparing media, orchestrating processing, and creating transactions. |
| Ollama | Hosts and runs the local multimodal LLM that extracts payment information. |
| ezBookkeeping | Stores the resulting financial transactions, categories, accounts, tags, and receipt images. |

### Processing workflow

The following describes the complete lifecycle of an uploaded payment.

1. **Upload:** A client sends a screenshot, voice note, or both to Monet's `/upload` endpoint.
2. **Authentication:** Monet validates the supplied API token.
3. **Media preparation:**
   - Images are normalized, rotated using EXIF metadata, resized, and converted to JPEG.
   - Audio is converted into 16 kHz, mono, 16-bit WAV using FFmpeg.
4. **Lookup:** Monet retrieves available accounts, transaction categories, and merchant tags from ezBookkeeping.
5. **AI extraction:** Monet sends the prepared media and a dynamically generated prompt to Ollama.
6. **Structured response:** The LLM returns payment information in a predefined JSON schema.
7. **Validation:** Monet validates the response and filters out unsupported transaction types, low-confidence results, invalid amounts, and transactions without matching accounts or categories.
8. **Transaction creation:** Valid payments are converted into ezBookkeeping transactions.
9. **Notification:** Monet optionally sends a notification describing the processing result.

The expensive AI inference and transaction processing happen in a background task. The upload endpoint returns immediately after accepting and preparing the submitted media.

### Transaction extraction

The LLM extracts the following information for each payment:

| Field | Description |
|---|---|
| `direction` | Expense, income, transfer, or unknown. |
| `amount` | Transaction amount. |
| `currency` | ISO currency code, such as EUR. |
| `merchant` | Merchant or counterparty name. |
| `date` | Transaction date in YYYY-MM-DD format. |
| `payment_method` | PayPal, bank account, transfer, cash, or unknown. |
| `category` | Best matching ezBookkeeping category. |
| `description` | Description of purchased products or services. |
| `confidence` | Confidence score between 0 and 1. |

Monet uses the categories retrieved from ezBookkeeping to constrain the model's category selection.

Transfers are currently not recorded as transactions. Only expenses and income are processed.

### Screenshot and voice note combination

Monet supports three input modes:

- Screenshot only: Extract the most prominent payment visible in the image.
- Audio only: Extract every payment mentioned in the voice note.
- Screenshot and audio: Combine information from both sources.

When both are provided, the screenshot takes precedence if information conflicts. The voice note can provide additional details, such as the purchased item or payment category.

The model is instructed not to create additional transactions from unrelated payments mentioned in a combined voice note.

### Installment spreading

The `/upload` endpoint accepts an optional `spread_months` parameter.

When greater than one, Monet divides the extracted amount into equal monthly transactions.

For example, a payment of €120 spread across three months results in:

| Month | Amount |
|---|---:|
| Month 1 | €40.00 |
| Month 2 | €40.00 |
| Month 3 | €40.00 |

Any rounding remainder is assigned to the final installment.

The original transaction date is used for the first installment, with subsequent installments assigned to consecutive months.

### Duplicate protection

Monet calculates a SHA-256 hash of the uploaded media and generates unique transaction markers.

These markers are stored in the transaction comments and checked against existing ezBookkeeping transactions before creating new entries.

This helps prevent duplicate transactions when the same upload is submitted more than once.

---

## Requirements

Before installing Monet, make sure you have:

- Docker Engine
- Docker Compose v2
- An accessible ezBookkeeping installation
- An ezBookkeeping API token with permission to manage transactions, accounts, categories, tags, and transaction pictures
- Sufficient RAM and CPU resources to run your chosen Ollama model

A GPU is not strictly required. Ollama can run models using CPU inference, although processing will generally be slower.

The supplied Docker configuration uses a CPU-oriented Ollama setup with resource limits.

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/TimDev9492/monet.git
cd monet
```

### 2. Configure environment variables

Copy the example environment file:

```bash
cp .env.example .env
```

Generate a secure API token:

```bash
openssl rand -hex 24
```

Edit `.env`:

```env
API_TOKEN=your-generated-monet-api-token
EBK_TOKEN=your-ezbookkeeping-api-token
MONET_PORTS=127.0.0.1:8000:8000
```

The variables have the following purposes:

| Variable | Description |
|---|---|
| `API_TOKEN` | Authentication token required when uploading media to Monet. |
| `EBK_TOKEN` | API token used by Monet to communicate with ezBookkeeping. |
| `MONET_PORTS` | Docker port mapping for the Monet webserver. |

Keep both API tokens secret. Never commit your `.env` file to version control.

The example port mapping exposes Monet only on localhost. This is recommended when accessing it through a reverse proxy.

### 3. Configure Docker Compose

Copy the example Compose configuration:

```bash
cp compose.yml.example compose.yml
```

Open `compose.yml` and configure the Monet service.

The most important settings are:

```yaml
monet:
  environment:
    OLLAMA_URL: http://ollama:11434

    MODEL: gemma4:e4b

    API_TOKEN: ${API_TOKEN:?set API_TOKEN in .env}

    MAX_SIDE: "1280"

    EBK_URL: "https://your-ezbookkeeping-domain.com"
    EBK_TOKEN: "${EBK_TOKEN}"

    EBK_TIMEZONE: "Europe/Berlin"

    EBK_DEFAULT_ACCOUNT: "Primary Bank Account"

    EBK_ACCOUNT_MAP: '{"paypal": "PayPal", "cash": "Cash", "bank_account": "Primary Bank Account"}'

    EBK_FALLBACK_EXPENSE_CATEGORY: "Miscellaneous / Other Expense"
    EBK_FALLBACK_INCOME_CATEGORY: "Miscellaneous / Other Income"

    MIN_CONFIDENCE: "0.5"
```

Adjust the values to match your ezBookkeeping installation.

**Important:** Account and category names must match the names configured in ezBookkeeping. The default account and fallback categories are examples, not automatically created resources.

The `EBK_ACCOUNT_MAP` setting maps detected payment methods to existing ezBookkeeping accounts.

For example:

```json
{
  "paypal": "PayPal",
  "cash": "Cash",
  "bank_account": "Primary Bank Account"
}
```

If a payment method does not have a mapping, Monet uses `EBK_DEFAULT_ACCOUNT`.

### 4. Start the services

Build and start Monet and Ollama:

```bash
docker compose up -d --build
```

This starts two containers:

- `ollama`: Runs the local LLM inference server.
- `monet`: Runs the FastAPI application.

### 5. Download the LLM model

The default configuration uses:

```text
gemma4:e4b
```

Download it using:

```bash
docker compose exec ollama ollama pull gemma4:e4b
```

Alternatively, you can select another compatible multimodal model by changing the `MODEL` environment variable.

The model must support both image and audio inputs through Ollama's chat API.

The example Compose configuration also includes alternative model names:

```yaml
# MODEL: qwen3-vl:2b-instruct
# MODEL: qwen3-vl:4b-instruct
# MODEL: gemma4:e2b

MODEL: gemma4:e4b
```

Make sure the model you select is available in Ollama and supports the required input modalities.

### 6. Verify the installation

Check whether the Monet container is running:

```bash
docker compose ps
```

Check its logs:

```bash
docker compose logs -f monet
```

Test the health endpoint:

```bash
curl http://localhost:8000/health
```

Expected response:

```json
{
  "status": "ok",
  "model": "gemma4:e4b"
}
```

At this point, Monet should be ready to accept uploads.

---

## API Usage

Monet exposes a small HTTP API through FastAPI.

### Health check

**GET `/health`**

Returns the current application status and configured model.

```bash
curl http://localhost:8000/health
```

### Upload a screenshot

**POST `/upload`**

Upload a screenshot or receipt using the `file` multipart form field.

Authentication is required using a Bearer token.

```bash
curl -X POST http://localhost:8000/upload \
  -H "Authorization: Bearer YOUR_MONET_API_TOKEN" \
  -F "file=@receipt.jpg"
```

### Upload a voice note

Upload audio using the `audio` multipart form field:

```bash
curl -X POST http://localhost:8000/upload \
  -H "Authorization: Bearer YOUR_MONET_API_TOKEN" \
  -F "audio=@payment.m4a"
```

### Upload both screenshot and voice note

Both input types can be submitted together:

```bash
curl -X POST http://localhost:8000/upload \
  -H "Authorization: Bearer YOUR_MONET_API_TOKEN" \
  -F "file=@payment.png" \
  -F "audio=@payment.m4a"
```

### Spread a payment across multiple months

Use the `spread_months` form parameter:

```bash
curl -X POST http://localhost:8000/upload \
  -H "Authorization: Bearer YOUR_MONET_API_TOKEN" \
  -F "file=@receipt.jpg" \
  -F "spread_months=3"
```

The supported range is 1–36 months. The default is 1.

### Successful response

Uploads are processed asynchronously. A successful response means the upload has been accepted, not that the transaction has already been created.

Example:

```json
{
  "status": "accepted",
  "image_id": "a1b2c3d4e5f67890",
  "has_image": true,
  "has_audio": false
}
```

---

## Configuration Reference

The following environment variables control Monet's behavior.

### AI and image processing

| Variable | Default | Description |
|---|---|---|
| `OLLAMA_URL` | `http://ollama:11434` | Ollama API endpoint. |
| `MODEL` | `gemma4:e4b` | Model used for payment extraction. |
| `MAX_SIDE` | `1280` | Maximum image dimension in pixels. |
| `MIN_CONFIDENCE` | `0.5` | Minimum confidence required to create a transaction. |
| `NUM_CTX` | `4096` | Ollama context window size. |
| `MAX_UPLOAD_BYTES` | 15 MB | Maximum image upload size. Defined in the application. |

### Audio processing

| Variable | Default | Description |
|---|---|---|
| `MAX_AUDIO_SECONDS` | `30` | Maximum audio duration in seconds. |

Audio uploads are limited to 25 MB and normalized to 16 kHz mono WAV.

### ezBookkeeping integration

| Variable | Description |
|---|---|
| `EBK_URL` | Base URL of your ezBookkeeping installation. |
| `EBK_TOKEN` | ezBookkeeping API token. |
| `EBK_TIMEZONE` | Timezone used for transaction dates and API requests. |
| `EBK_DEFAULT_ACCOUNT` | Default account used when no payment method mapping exists. |
| `EBK_ACCOUNT_MAP` | JSON mapping of payment methods to account names. |
| `EBK_FALLBACK_EXPENSE_CATEGORY` | Fallback category for expenses. |
| `EBK_FALLBACK_INCOME_CATEGORY` | Fallback category for income. |
| `EBK_MERCHANT_TAGS` | Enable or disable automatic merchant tagging. |

### Notifications

| Variable | Default | Description |
|---|---|---|
| `NTFY_TOPIC` | Empty | ntfy topic used for notifications. |
| `NTFY_URL` | `https://ntfy.sh` | ntfy server URL. |

To enable notifications, add the following to the Monet service's environment:

```yaml
NTFY_TOPIC: "your-private-topic"
NTFY_URL: "https://ntfy.sh"
```

Monet sends notifications for successfully created transactions, uploads without valid payments, and processing errors.

---

## Project Structure

```text
monet/
├── src/
│   └── app.py
├── .env.example
├── .gitignore
├── Dockerfile
├── compose.yml.example
└── requirements.txt
```

### Main files

**`src/app.py`**

Contains the entire FastAPI application, including:

- API endpoints
- Authentication
- Image and audio preprocessing
- LLM prompts and structured output validation
- Ollama integration
- ezBookkeeping API integration
- Account and category lookup
- Transaction creation
- Duplicate protection
- Notifications

**`Dockerfile`**

Builds the Monet application container using Python 3.12. Installs the Python dependencies and FFmpeg before starting Uvicorn.

**`compose.yml.example`**

Defines the Docker Compose deployment with separate Ollama and Monet services.

**`requirements.txt`**

Contains the Python dependencies:

- FastAPI
- Uvicorn
- python-multipart
- HTTPX
- Pillow
- pillow-heif
- Pydantic

---

## Running Without Docker

Docker Compose is the recommended deployment method because it also manages the Ollama service.

However, Monet can be run directly with Python if you already have an accessible Ollama instance.

Requirements:

- Python 3.12
- FFmpeg
- Ollama running with a compatible multimodal model

Install the dependencies:

```bash
pip install -r requirements.txt
```

Set the required environment variables:

```bash
export API_TOKEN="your-monet-api-token"
export EBK_TOKEN="your-ezbookkeeping-api-token"
export EBK_URL="https://your-ezbookkeeping-domain.com"
export EBK_DEFAULT_ACCOUNT="Primary Bank Account"
export OLLAMA_URL="http://localhost:11434"
```

Set any additional configuration variables as needed, then start the application:

```bash
uvicorn app:app --host 0.0.0.0 --port 8000
```

Run the command from the `src` directory, where `app.py` is located.

---

## Security Considerations

- Always use strong, randomly generated API tokens.
- Do not expose Monet directly to the public internet without additional security measures.
- Prefer placing Monet behind a reverse proxy such as Caddy or Nginx.
- Use HTTPS for external access.
- Keep the Ollama API private. The supplied Compose configuration does not publish its port.
- Protect your `.env` file and never commit API tokens to Git.
- Remember that extracted transactions are created automatically. Review the confidence threshold and fallback categories before using Monet with real financial data.

The application itself communicates over plain HTTP. TLS termination is expected to be handled by an external reverse proxy.

## Troubleshooting

### Monet cannot connect to Ollama

Check whether the Ollama container is running:

```bash
docker compose logs ollama
```

Verify the configured `OLLAMA_URL`:

```text
http://ollama:11434
```

When running through Docker Compose, use the service name `ollama`, not `localhost`.

### Model not found

Download the configured model:

```bash
docker compose exec ollama ollama pull gemma4:e4b
```

Verify that the model is available:

```bash
docker compose exec ollama ollama list
```

### Transactions are not created

Check the Monet logs:

```bash
docker compose logs -f monet
```

Common causes include:

- Invalid ezBookkeeping API token.
- Incorrect ezBookkeeping URL.
- Account names that do not match existing accounts.
- Missing or incorrectly configured transaction categories.
- Confidence scores below `MIN_CONFIDENCE`.
- Unsupported transaction directions.
- Invalid model output.

### Audio processing fails

Make sure FFmpeg is installed in the container.

The supplied Dockerfile installs it automatically.

You can verify its availability with:

```bash
docker compose exec monet ffmpeg -version
```

### Check service status

```bash
docker compose ps
docker compose logs -f
```

---

## Technology Stack

| Technology | Purpose |
|---|---|
| Python 3.12 | Application runtime |
| FastAPI | HTTP API framework |
| Uvicorn | ASGI server |
| Pydantic | Structured model output validation |
| HTTPX | Asynchronous HTTP requests |
| Pillow | Image processing |
| pillow-heif | HEIC image support |
| FFmpeg | Audio normalization |
| Ollama | Local LLM inference |
| Docker | Containerization |
| ezBookkeeping | Financial transaction management |
| ntfy | Optional notifications |

## License

Check the repository for its applicable license before redistributing or modifying the project.

---

## Acknowledgements

- [Ollama](https://ollama.com/) – Local LLM inference.
- [ezBookkeeping](https://github.com/mayswind/ezbookkeeping) – Personal finance and transaction management.
- [FastAPI](https://fastapi.tiangolo.com/) – Web framework.
- [ntfy](https://ntfy.sh/) – Push notifications.

**Repository:** https://github.com/TimDev9492/monet