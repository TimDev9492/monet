"""Upload a screenshot and/or a voice note. A local multimodal model (via Ollama)
extracts the payments, and they are created as transactions in ezBookkeeping.

TLS is handled by Caddy in front of this app; the app itself speaks plain HTTP.

Requires `ffmpeg` on the PATH (used to normalise uploaded audio).
"""

import asyncio
import base64
import calendar
import hashlib
import hmac
import io
import json
import os
import tempfile
import time
import wave
from asyncio.subprocess import DEVNULL, PIPE
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, UploadFile
from PIL import Image, ImageOps
from pydantic import BaseModel, Field, ValidationError

try:  # iPhone photos can be HEIC
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    pass

# --- Parser settings --------------------------------------------------------
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434")
MODEL = os.environ.get("MODEL", "gemma4:e4b")
API_TOKEN = os.environ["API_TOKEN"]
MAX_SIDE = int(os.environ.get("MAX_SIDE", "1280"))
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MIN_CONFIDENCE = float(os.environ.get("MIN_CONFIDENCE", "0.5"))
MAX_SPREAD_MONTHS = 36
NUM_CTX = int(os.environ.get("NUM_CTX", "4096"))  # raise (e.g. 8192) if image + audio get truncated

# --- Audio settings ---------------------------------------------------------
MAX_AUDIO_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_AUDIO_SECONDS = int(os.environ.get("MAX_AUDIO_SECONDS", "30"))
AUDIO_SAMPLE_RATE = 16000
MIN_AUDIO_SECONDS = 0.3
FFMPEG_TIMEOUT = 30.0

# --- Notifications (ntfy) ---------------------------------------------------
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
NTFY_URL = os.environ.get("NTFY_URL", "https://ntfy.sh").rstrip("/")

# --- ezBookkeeping settings -------------------------------------------------
EBK_URL = os.environ.get("EBK_URL", "http://ezbookkeeping:8080").rstrip("/")
EBK_TOKEN = os.environ["EBK_TOKEN"]
EBK_TIMEZONE = os.environ.get("EBK_TIMEZONE", "UTC")
EBK_DEFAULT_ACCOUNT = os.environ["EBK_DEFAULT_ACCOUNT"]
EBK_ACCOUNT_MAP: dict[str, str] = json.loads(os.environ.get("EBK_ACCOUNT_MAP", "{}"))
EBK_FALLBACK_EXPENSE_CATEGORY = os.environ.get("EBK_FALLBACK_EXPENSE_CATEGORY", "")
EBK_FALLBACK_INCOME_CATEGORY = os.environ.get("EBK_FALLBACK_INCOME_CATEGORY", "")
EBK_MERCHANT_TAGS = os.environ.get("EBK_MERCHANT_TAGS", "true").lower() == "true"
EBK_ACCOUNT_EXCLUDE = os.environ.get("EBK_ACCOUNT_EXCLUDE", "")
EBK_TRANSACTION_CATEGORY_EXCLUDE = os.environ.get("EBK_TRANSACTION_CATEGORY_EXCLUDE", "")
COMMENT_MAX_LEN = 200

TZ = ZoneInfo(EBK_TIMEZONE)

EBK_TX_INCOME, EBK_TX_EXPENSE = 2, 3
EBK_CAT_INCOME, EBK_CAT_EXPENSE = "1", "2"


class Payment(BaseModel):
    direction: Literal["expense", "income", "transfer", "unknown"]
    amount: float = Field(description="Positive number, decimal point, no currency symbol")
    currency: str = Field(description="ISO code such as EUR, or empty string")
    merchant: str = Field(description="Merchant or counterparty name, or empty string")
    date: str = Field(description="YYYY-MM-DD, or empty string if not visible")
    payment_method: Literal["paypal", "bank_account", "transfer", "cash", "unknown"]
    category: str = Field(description="Best matching category from the allowed list, or empty string")
    description: str = Field(description="Give a detailed description of the products/services that were bought, or empty string")
    confidence: float = Field(description="0.0 to 1.0, how sure you are about the values")


class MultiplePayments(BaseModel):
    extracted_from: str = Field(description="A short note about the source that the payments are extracted from")
    payments: list[Payment] = Field(description="All prominent payments extracted from this source, empty array if none is found")


# --- Prompt -----------------------------------------------------------------
# Keyed by (has_image, has_audio).
PROMPT_INTRO = {
    (True, False): """You read screenshots of payment notifications, payment app screens and receipts
(EC Card/Debit Card, PayPal, bank apps). Extract the most prominent payments, DO NOT include smaller
payments that make up a larger payment. For payment direction, consider + and - (plus and minus)
sign as well as color or any surrounding text.""",
    (False, True): """You listen to a short voice note in which the user describes one or more payments they
made or received using german language. Extract every payment the speaker mentions. For payment direction, go by the
speaker's wording (e.g. "bezahlt", "gekauft", "ausgegeben", "an (...) geschickt" = expense; "bekommen", "(...) hat mir (...) geschickt", "gehalt" = income).""",
    (True, True): """You are given a screenshot of a payment notification, payment app screen or receipt
AND a voice note from the user. The voice note adds context to the screenshot (what was bought, which
category, how it was paid, corrections). If the voice note talks about the payment shown in the screenshot,
merge both into ONE payment; where they conflict, the screenshot wins. If the voice note also mentions
further, separate payments that are not in the screenshot, ignore them. In the screenshot,
extract only the most prominent payments and DO NOT include smaller payments that make up a larger
payment. For payment direction, consider + and - (plus and minus) sign, color or surrounding text in
the screenshot, and the speaker's wording in the voice note.""",
}

PROMPT_RULES = """
Rules:
- amount: positive number. Convert decimal commas (12,50) to decimal points (12.50).
- direction: "expense" if money leaves the user, "income" if money arrives,
  "transfer" if it moves between the user's own accounts.
- currency: ISO code like EUR.
- date: YYYY-MM-DD. Resolve words like "Today" or "Yesterday" using today's date: {today}.
- payment_method: Use unknown if you are unsure. Apple Pay as well as EC card or Debit card payments
  almost always belong to 'bank_account'
- category: choose the best match from this list, or an empty string if nothing fits:
{categories}
- Use an empty string for text fields that are not {visible}. Never guess.
{extra_rules}- Return an empty payments array if {no_payment}.
"""

AUDIO_RULES = """- The speaker may use any language. Spoken amounts such as "twelve fifty" or "zwölf Euro fünfzig" mean 12.50.
- payment_method: if the speaker says how they paid (PayPal, cash, card, bank transfer), use that.
"""


def build_prompt(has_image: bool, has_audio: bool, categories: list[str]) -> str:
    if has_image and has_audio:
        visible, no_payment = "visible or audible", "neither the image nor the audio contains a payment"
    elif has_audio:
        visible, no_payment = "mentioned", "the audio does not mention a payment"
    else:
        visible, no_payment = "visible", "the image shows no payment"
    rules = PROMPT_RULES.format(
        today=datetime.now(TZ).date().isoformat(),
        categories="\n".join(f"  - {label}" for label in categories),
        visible=visible,
        extra_rules=AUDIO_RULES if has_audio else "",
        no_payment=no_payment,
    )
    return PROMPT_INTRO[(has_image, has_audio)] + "\n" + rules


app = FastAPI(title="monet")
inference_lock = asyncio.Lock()


class EbkError(Exception):
    pass


class Ebk:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def call(self, method: str, path: str, **kwargs):
        resp = await self.client.request(method, f"/api/v1/{path}", **kwargs)
        try:
            body = resp.json()
        except ValueError:
            raise EbkError(f"{path}: HTTP {resp.status_code}, non-JSON response")
        if not body.get("success"):
            raise EbkError(f"{path}: {body.get('errorMessage')} (code {body.get('errorCode')})")
        return body["result"]


def ebk_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=EBK_URL,
        timeout=30.0,
        headers={"Authorization": f"Bearer {EBK_TOKEN}", "X-Timezone-Name": EBK_TIMEZONE},
    )


class Lookups(BaseModel):
    categories: dict[str, dict[str, str]]
    accounts: dict[str, dict[str, str]]
    tags: dict[str, str]


async def load_lookups(ebk: Ebk, account_id_exclude: list[str] = [], category_id_exclude: list[str] = []) -> Lookups:
    raw_cats = await ebk.call("GET", "transaction/categories/list.json")
    categories: dict[str, dict[str, str]] = {"income": {}, "expense": {}}
    for key, kind in ((EBK_CAT_INCOME, "income"), (EBK_CAT_EXPENSE, "expense")):
        for parent in raw_cats.get(key, []):
            if parent.get("hidden"):
                continue
            for sub in parent.get("subCategories") or []:
                if not sub.get("hidden") and sub.get("id") not in category_id_exclude:
                    categories[kind][f"{parent['name']} / {sub['name']}"] = sub["id"]

    accounts: dict[str, dict[str, str]] = {}
    for acc in await ebk.call("GET", "accounts/list.json"):
        if acc.get("hidden") or acc.get("id") in account_id_exclude:
            continue
        subs = acc.get("subAccounts") or []
        if subs:
            for sub in subs:
                if not sub.get("hidden") and sub.get("id") not in account_id_exclude:
                    info = {"id": sub["id"], "currency": sub["currency"]}
                    accounts[f"{acc['name']} / {sub['name']}"] = info
                    accounts.setdefault(sub["name"], info)
        else:
            accounts[acc["name"]] = {"id": acc["id"], "currency": acc["currency"]}

    tags = {}
    if EBK_MERCHANT_TAGS:
        for tag in await ebk.call("GET", "transaction/tags/list.json"):
            if not tag.get("hidden"):
                tags[tag["name"].lower()] = tag["id"]

    return Lookups(categories=categories, accounts=accounts, tags=tags)


def find_category(lookups: Lookups, direction: str, label: str) -> str | None:
    cats = lookups.categories[direction]
    if label in cats:
        return cats[label]
    fallback = EBK_FALLBACK_EXPENSE_CATEGORY if direction == "expense" else EBK_FALLBACK_INCOME_CATEGORY
    if not fallback:
        return None
    for name, cat_id in cats.items():
        if name == fallback or name.split(" / ", 1)[-1] == fallback:
            return cat_id
    return None


async def get_or_create_tag(ebk: Ebk, lookups: Lookups, name: str) -> str | None:
    name = name.strip()
    if not EBK_MERCHANT_TAGS or not name:
        return None
    key = name.lower()
    if key not in lookups.tags:
        tag = await ebk.call("POST", "transaction/tags/add.json", json={"groupId": "0", "name": name})
        lookups.tags[key] = tag["id"]
    return lookups.tags[key]


async def marker_exists(ebk: Ebk, marker: str) -> bool:
    result = await ebk.call(
        "GET", "transactions/list.json", params={"keyword": marker, "count": 1, "max_time": 0}
    )
    return bool(result.get("items"))


async def upload_picture(ebk: Ebk, jpeg: bytes, image_id: str) -> str:
    result = await ebk.call(
        "POST",
        "transaction/pictures/upload.json",
        files={"picture": (f"{image_id}.jpg", jpeg, "image/jpeg")},
    )
    return result["pictureId"]


def to_cents(amount: float) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    m += 1
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def split_cents(total: int, parts: int) -> list[int]:
    base = total // parts
    return [base] * (parts - 1) + [total - base * (parts - 1)]


def to_ebk_time(d: date) -> tuple[int, int]:
    now = datetime.now(TZ)
    dt = now if d == now.date() else datetime(d.year, d.month, d.day, 12, 0, tzinfo=TZ)
    return int(dt.timestamp()), int(dt.utcoffset().total_seconds() // 60)


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return datetime.now(TZ).date()


def build_comment(p: Payment, marker: str, part: int, parts: int) -> str:
    text = " – ".join(x for x in (p.merchant.strip(), p.description.strip()) if x)
    if parts > 1:
        text = f"{text} ({part + 1}/{parts})" if text else f"({part + 1}/{parts})"
    suffix = f" {marker}"
    return text[: COMMENT_MAX_LEN - len(suffix)] + suffix


async def notify(title: str, message: str, tags: str = "white_check_mark"):
    print(title, message, tags)
    if not NTFY_TOPIC:
        return
    try:
        async with httpx.AsyncClient() as client:
            await client.post(
                f"{NTFY_URL}/{NTFY_TOPIC}",
                headers={"Title": title, "Tags": tags},
                content=message.encode("utf-8"),
            )
    except Exception:
        pass


async def background_process_upload(
    jpeg: bytes | None, wav: bytes | None, spread_months: int, image_id: str, account_id_exclude: list[str] = [], category_id_exclude: list[str] = []
):
    async with ebk_client() as http:
        ebk = Ebk(http)
        try:
            lookups = await load_lookups(ebk, account_id_exclude, category_id_exclude)
        except Exception as exc:
            await notify("ezBookkeeping Error", f"Lookup failed: {exc}", "x")
            return

        labels = sorted(set(lookups.categories["expense"]) | set(lookups.categories["income"]))
        schema = MultiplePayments.model_json_schema()
        schema["$defs"]["Payment"]["properties"]["category"]["enum"] = labels + [""]

        # Ollama's native /api/chat takes audio through the same base64 `images` list
        # as pictures (the type is detected from the bytes). Audio goes first.
        media: list[str] = []
        if wav:
            media.append(base64.b64encode(wav).decode())
        if jpeg:
            media.append(base64.b64encode(jpeg).decode())

        payload = {
            "model": MODEL,
            "think": False,  # with thinking on, audio requests can come back empty
            "stream": False,
            "format": schema,
            "keep_alive": "30m",
            "options": {"temperature": 0.1, "num_ctx": NUM_CTX},
            "messages": [
                {
                    "role": "user",
                    "content": build_prompt(jpeg is not None, wav is not None, labels),
                    "images": media,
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
                await notify("ezBookkeeping Error", f"Ollama request failed: {exc}", "x")
                return
            elapsed = time.perf_counter() - started

        body = resp.json()
        content = body.get("message", {}).get("content", "")
        try:
            parsed = MultiplePayments.model_validate_json(content)
        except ValidationError:
            await notify("ezBookkeeping Error", "Model returned invalid JSON", "x")
            return

        bookings = []
        for i, payment in enumerate(parsed.payments):
            try:
                if payment.direction not in ("expense", "income"):
                    continue
                if payment.confidence < MIN_CONFIDENCE:
                    continue
                cents = to_cents(payment.amount)
                if cents <= 0:
                    continue

                account_name = EBK_ACCOUNT_MAP.get(payment.payment_method, EBK_DEFAULT_ACCOUNT)
                account = lookups.accounts.get(account_name)
                if not account:
                    continue

                category_id = find_category(lookups, payment.direction, payment.category)
                if not category_id:
                    category_id = find_category(lookups, payment.direction, EBK_FALLBACK_EXPENSE_CATEGORY if payment.direction == "expense" else EBK_FALLBACK_INCOME_CATEGORY)
                if not category_id:
                    continue

                tag_id = await get_or_create_tag(ebk, lookups, payment.merchant)
                first_date = parse_date(payment.date)

                for part, part_cents in enumerate(split_cents(cents, spread_months)):
                    marker = f"[monet:{image_id}:{i}:{part}]"
                    if await marker_exists(ebk, marker):
                        continue

                    # Only the screenshot can be attached; ezBookkeeping pictures are images.
                    picture_ids = []
                    if jpeg:
                        try:
                            picture_ids.append(await upload_picture(ebk, jpeg, image_id))
                        except Exception:
                            pass

                    ts, offset = to_ebk_time(add_months(first_date, part))
                    await ebk.call(
                        "POST",
                        "transactions/add.json",
                        json={
                            "type": EBK_TX_EXPENSE if payment.direction == "expense" else EBK_TX_INCOME,
                            "categoryId": category_id,
                            "time": ts,
                            "utcOffset": offset,
                            "sourceAccountId": account["id"],
                            "sourceAmount": part_cents,
                            "tagIds": [tag_id] if tag_id else [],
                            "pictureIds": picture_ids,
                            "comment": build_comment(payment, marker, part, spread_months),
                        },
                    )
                connective = 'to' if payment.direction == 'expense' else 'from'
                bookings.append(f'[{payment.amount} {payment.currency} - {payment.direction} {connective} {payment.merchant}]')
            except Exception:
                pass

        if bookings:
            summary = ", ".join(bookings)
            await notify("Transaction Added", f"Successfully recorded: {summary} ({round(elapsed, 1)}s)", "moneybag")
        else:
            await notify("Upload Processed", f"No valid payments extracted ({round(elapsed, 1)}s)", "information_source")


def prepare_image(raw: bytes) -> bytes:
    try:
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img).convert("RGB")
    except Exception:
        raise HTTPException(status_code=400, detail="File is not a readable image")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=92)
    return out.getvalue()


async def prepare_audio(raw: bytes) -> bytes:
    """Decode any common audio/video container to 16 kHz mono 16-bit WAV."""
    with tempfile.TemporaryDirectory() as tmp:
        # Real files (not pipes): m4a/mp4 often need seeking, and WAV headers need a seekable output.
        src, dst = Path(tmp, "in"), Path(tmp, "out.wav")
        src.write_bytes(raw)
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-v", "error", "-i", str(src),
                "-vn", "-ac", "1", "-ar", str(AUDIO_SAMPLE_RATE), "-c:a", "pcm_s16le", str(dst),
                stdout=DEVNULL, stderr=PIPE,
            )
        except FileNotFoundError:
            raise HTTPException(status_code=500, detail="ffmpeg is not installed on the server")
        try:
            await asyncio.wait_for(proc.communicate(), timeout=FFMPEG_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            raise HTTPException(status_code=400, detail="Audio decoding timed out")
        if proc.returncode != 0 or not dst.exists():
            raise HTTPException(status_code=400, detail="File is not a readable audio file")
        wav = dst.read_bytes()

    try:
        with wave.open(io.BytesIO(wav)) as w:
            seconds = w.getnframes() / w.getframerate()
    except (wave.Error, EOFError):
        raise HTTPException(status_code=400, detail="File is not a readable audio file")
    if seconds < MIN_AUDIO_SECONDS:
        raise HTTPException(status_code=400, detail="Audio is empty")
    if seconds > MAX_AUDIO_SECONDS:
        raise HTTPException(
            status_code=400, detail=f"Audio is {seconds:.0f}s long, the maximum is {MAX_AUDIO_SECONDS}s"
        )
    return wav


async def read_upload(upload: UploadFile | None, limit: int) -> bytes:
    if upload is None:
        return b""
    data = await upload.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status_code=413, detail="File too large")
    return data


@app.get("/health")
async def health():
    return {"status": "ok", "model": MODEL}


@app.post("/upload")
async def upload(
    background_tasks: BackgroundTasks,
    file: UploadFile | None = File(None, description="Screenshot / receipt image (optional)"),
    audio: UploadFile | None = File(None, description="Voice note (optional)"),
    spread_months: int = Form(1),
    exclude_account_ids: str = Form(""),
    exclude_category_ids: str = Form(""),
    authorization: str = Header(default=""),
):
    exclude_ids_str = EBK_ACCOUNT_EXCLUDE if not exclude_account_ids else exclude_account_ids
    account_id_exclude = exclude_ids_str.split(',') if exclude_ids_str else []

    exclude_transaction_cat_str = EBK_TRANSACTION_CATEGORY_EXCLUDE if not exclude_category_ids else exclude_category_ids
    category_id_exclude = exclude_category_ids.split(',') if exclude_transaction_cat_str else []

    if not hmac.compare_digest(authorization, f"Bearer {API_TOKEN}"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not 1 <= spread_months <= MAX_SPREAD_MONTHS:
        raise HTTPException(status_code=400, detail=f"spread_months must be 1-{MAX_SPREAD_MONTHS}")

    raw_image = await read_upload(file, MAX_UPLOAD_BYTES)
    raw_audio = await read_upload(audio, MAX_AUDIO_UPLOAD_BYTES)
    if not raw_image and not raw_audio:
        raise HTTPException(status_code=400, detail="Provide an image ('file'), audio ('audio'), or both")

    # Validate/convert up front so bad input gets a proper 400 instead of failing silently in the
    # background task. The heavy part (inference + booking) still runs in the background.
    jpeg = await asyncio.to_thread(prepare_image, raw_image) if raw_image else None
    wav = await prepare_audio(raw_audio) if raw_audio else None

    # Image-only uploads hash exactly as before, so existing dedup markers keep working.
    image_id = hashlib.sha256(raw_image + (b"\x00" + raw_audio if raw_audio else b"")).hexdigest()[:16]

    background_tasks.add_task(background_process_upload, jpeg, wav, spread_months, image_id, account_id_exclude, category_id_exclude)

    return {
        "status": "accepted",
        "image_id": image_id,
        "has_image": jpeg is not None,
        "has_audio": wav is not None,
    }