"""Upload a screenshot. A local vision-language model (via Ollama) extracts the
payments, and they are created as transactions in ezBookkeeping.

TLS is handled by Caddy in front of this app; the app itself speaks plain HTTP.
"""

import asyncio
import base64
import calendar
import hashlib
import hmac
import io
import json
import os
import time
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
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


PROMPT = """You read screenshots of payment notifications, payment app screens and receipts
(EC Card/Debit Card, PayPal, bank apps). Extract the most prominent payments, DO NOT include smaller
payments that make up a larger payment. For payment direction, consider + and - (plus and minus)
sign as well as color or any surrounding text.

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
- Use an empty string for text fields that are not visible. Never guess.
- Return an empty payments array if the image shows no payment.
"""

app = FastAPI(title="monet-poc")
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


async def load_lookups(ebk: Ebk) -> Lookups:
    raw_cats = await ebk.call("GET", "transaction/categories/list.json")
    categories: dict[str, dict[str, str]] = {"income": {}, "expense": {}}
    for key, kind in ((EBK_CAT_INCOME, "income"), (EBK_CAT_EXPENSE, "expense")):
        for parent in raw_cats.get(key, []):
            if parent.get("hidden"):
                continue
            for sub in parent.get("subCategories") or []:
                if not sub.get("hidden"):
                    categories[kind][f"{parent['name']} / {sub['name']}"] = sub["id"]

    accounts: dict[str, dict[str, str]] = {}
    for acc in await ebk.call("GET", "accounts/list.json"):
        if acc.get("hidden"):
            continue
        subs = acc.get("subAccounts") or []
        if subs:
            for sub in subs:
                if not sub.get("hidden"):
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


async def background_process_upload(raw: bytes, spread_months: int, image_id: str):
    jpeg = prepare_image(raw)
    async with ebk_client() as http:
        ebk = Ebk(http)
        try:
            lookups = await load_lookups(ebk)
        except Exception as exc:
            await notify("ezBookkeeping Error", f"Lookup failed: {exc}", "x")
            return

        labels = sorted(set(lookups.categories["expense"]) | set(lookups.categories["income"]))
        schema = MultiplePayments.model_json_schema()
        schema["$defs"]["Payment"]["properties"]["category"]["enum"] = labels + [""]

        payload = {
            "model": MODEL,
            "think": False,
            "stream": False,
            "format": schema,
            "keep_alive": "30m",
            "options": {"temperature": 0.1, "num_ctx": 4096},
            "messages": [
                {
                    "role": "user",
                    "content": PROMPT.format(
                        today=datetime.now(TZ).date().isoformat(),
                        categories="\n".join(f"  - {label}" for label in labels),
                    ),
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
                base = {"index": i, "merchant": payment.merchant, "amount": payment.amount, "direction": payment.direction}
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

                    picture_ids = []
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
                # bookings.append(payment.merchant or "Transaction")
                connective = 'to' if payment.direction == 'expense' else 'from'
                bookings.append(f'[{payment.amount} {payment.currency} - {payment.direction} {connective} {payment.merchant}]')
            except Exception as exc:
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


@app.get("/health")
async def health():
    return {"status": "ok", "model": MODEL}


@app.post("/upload")
async def upload(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    spread_months: int = Form(1),
    authorization: str = Header(default=""),
):
    if not hmac.compare_digest(authorization, f"Bearer {API_TOKEN}"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not 1 <= spread_months <= MAX_SPREAD_MONTHS:
        raise HTTPException(status_code=400, detail=f"spread_months must be 1-{MAX_SPREAD_MONTHS}")

    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large")

    image_id = hashlib.sha256(raw).hexdigest()[:16]
    
    # Hand off execution to background task so the endpoint responds immediately
    background_tasks.add_task(background_process_upload, raw, spread_months, image_id)

    return {"status": "accepted", "image_id": image_id}