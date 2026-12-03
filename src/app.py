"""Proof of concept: upload a screenshot, a local vision-language model (via
Ollama) extracts the payment as structured JSON, which is printed to the console.

TLS is handled by Caddy in front of this app; the app itself speaks plain HTTP.
"""

import asyncio
import base64
import hashlib
import hmac
import io
import json
import os
import time
from datetime import date
from typing import Literal

import httpx
from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from PIL import Image, ImageOps
from pydantic import BaseModel, Field, ValidationError

try:  # iPhone photos can be HEIC
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    pass

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434")
MODEL = os.environ.get("MODEL", "qwen3-vl:2b-instruct")
API_TOKEN = os.environ["API_TOKEN"]
MAX_SIDE = int(os.environ.get("MAX_SIDE", "1280"))
MAX_UPLOAD_BYTES = 15 * 1024 * 1024


class Payment(BaseModel):
    direction: Literal["expense", "income", "transfer", "unknown"]
    amount: float = Field(description="Positive number, decimal point, no currency symbol")
    currency: str = Field(description="ISO code such as EUR, or empty string")
    merchant: str = Field(description="Merchant or counterparty name, or empty string")
    date: str = Field(description="YYYY-MM-DD, or empty string if not visible")
    payment_method: Literal["apple_pay", "paypal", "card", "bank_transfer", "cash", "unknown"]
    description: str = Field(description="Give a detailed description of the products/services that were bought, or empty string")
    confidence: float = Field(description="0.0 to 1.0, how sure you are about the values")

class MultiplePayments(BaseModel):
    extracted_from: str = Field(description="A short note about the source that the payments are extracted from")
    payments: list[Payment] = Field(description="All prominent payments extracted from this source, empty array if none is found")

PROMPT = """You read screenshots of payment notifications, payment app screens and receipts
(Apple Pay, PayPal, bank apps). Extract the most prominent payments, DO NOT include smaller
payments that make up a larger payment. For payment direction, consider + and - (plus and minus)
sign as well as color or any surrounding text.

Rules:
- amount: positive number. Convert decimal commas (12,50) to decimal points (12.50).
- direction: "expense" if money leaves the user, "income" if money arrives,
  "transfer" if it moves between the user's own accounts.
- currency: ISO code like EUR.
- date: YYYY-MM-DD. Resolve words like "Today" or "Yesterday" using today's date: {today}.
- Use an empty string for text fields that are not visible. Never guess.
- Set is_payment to false if the image shows no payment.
"""

app = FastAPI(title="monet-poc")
inference_lock = asyncio.Lock()  # CPU only: one inference at a time


def prepare_image(raw: bytes) -> bytes:
    try:
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img).convert("RGB")
    except Exception:
        raise HTTPException(status_code=400, detail="File is not a readable image")
    img.thumbnail((MAX_SIDE, MAX_SIDE))  # fewer pixels = fewer image tokens = faster on CPU
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=92)
    return out.getvalue()


@app.get("/health")
async def health():
    return {"status": "ok", "model": MODEL}


@app.post("/upload")
async def upload(file: UploadFile = File(...), authorization: str = Header(default="")):
    if not hmac.compare_digest(authorization, f"Bearer {API_TOKEN}"):
        raise HTTPException(status_code=401, detail="Unauthorized")

    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large")

    image_id = hashlib.sha256(raw).hexdigest()[:16]  # handy later for de-duplication
    jpeg = prepare_image(raw)

    payload = {
        "model": MODEL,
        "think": False,
        "stream": False,
        "format": MultiplePayments.model_json_schema(),  # constrains the output to the schema
        "keep_alive": "30m",
        "options": {"temperature": 0.1, "num_ctx": 4096},
        "messages": [
            {
                "role": "user",
                "content": PROMPT.format(today=date.today().isoformat()),
                "images": [base64.b64encode(jpeg).decode()],
            }
        ],
    }

    async with inference_lock:
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(600.0)) as client:
                resp = await client.post(f"{OLLAMA_URL}/api/chat", json=payload)
                resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Ollama request failed: {exc}")
        elapsed = time.perf_counter() - started

    body = resp.json()
    content = body.get("message", {}).get("content", "")
    try:
        payments = MultiplePayments.model_validate_json(content)
    except ValidationError:
        print(f"[{image_id}] invalid model output: {content!r}", flush=True)
        raise HTTPException(status_code=422, detail="Model returned invalid JSON")

    result = {
        "image_id": image_id,
        "payments": payments.model_dump(),
        "meta": {
            "model": MODEL,
            "elapsed_s": round(elapsed, 1),
            "prompt_tokens": body.get("prompt_eval_count"),
            "output_tokens": body.get("eval_count"),
        },
    }
    print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)
    return result