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
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from PIL import Image, ImageOps
from pydantic import BaseModel, Field, ValidationError

try:  # iPhone photos can be HEIC
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    pass

# --- Parser settings --------------------------------------------------------
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434")
MODEL = os.environ.get("MODEL", "qwen3-vl:2b-instruct")
API_TOKEN = os.environ["API_TOKEN"]
MAX_SIDE = int(os.environ.get("MAX_SIDE", "1280"))
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MIN_CONFIDENCE = float(os.environ.get("MIN_CONFIDENCE", "0.5"))
MAX_SPREAD_MONTHS = 36

# --- ezBookkeeping settings -------------------------------------------------
EBK_URL = os.environ.get("EBK_URL", "http://ezbookkeeping:8080").rstrip("/")
EBK_TOKEN = os.environ["EBK_TOKEN"]
EBK_TIMEZONE = os.environ.get("EBK_TIMEZONE", "UTC")  # IANA name, e.g. Europe/Berlin
EBK_DEFAULT_ACCOUNT = os.environ["EBK_DEFAULT_ACCOUNT"]  # account name in ezBookkeeping
# payment_method -> account name, e.g. {"paypal": "PayPal", "apple_pay": "Credit Card"}
EBK_ACCOUNT_MAP: dict[str, str] = json.loads(os.environ.get("EBK_ACCOUNT_MAP", "{}"))
# Used when the model picks no category or one of the wrong type
EBK_FALLBACK_EXPENSE_CATEGORY = os.environ.get("EBK_FALLBACK_EXPENSE_CATEGORY", "")
EBK_FALLBACK_INCOME_CATEGORY = os.environ.get("EBK_FALLBACK_INCOME_CATEGORY", "")
EBK_MERCHANT_TAGS = os.environ.get("EBK_MERCHANT_TAGS", "true").lower() == "true"
COMMENT_MAX_LEN = 200  # conservative; the server-side limit is not documented

TZ = ZoneInfo(EBK_TIMEZONE)

# ezBookkeeping enums (from the API docs)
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
inference_lock = asyncio.Lock()  # CPU only: one inference at a time


# --- ezBookkeeping client ---------------------------------------------------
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
    # label ("Parent / Sub") -> category id, per direction
    categories: dict[str, dict[str, str]]
    # account name -> {"id": ..., "currency": ...}
    accounts: dict[str, dict[str, str]]
    # lower-cased tag name -> tag id
    tags: dict[str, str]


async def load_lookups(ebk: Ebk) -> Lookups:
    raw_cats = await ebk.call("GET", "transaction/categories/list.json")
    categories: dict[str, dict[str, str]] = {"income": {}, "expense": {}}
    for key, kind in ((EBK_CAT_INCOME, "income"), (EBK_CAT_EXPENSE, "expense")):
        for parent in raw_cats.get(key, []):
            if parent.get("hidden"):
                continue
            for sub in parent.get("subCategories") or []:  # only secondary categories are usable
                if not sub.get("hidden"):
                    categories[kind][f"{parent['name']} / {sub['name']}"] = sub["id"]

    accounts: dict[str, dict[str, str]] = {}
    for acc in await ebk.call("GET", "accounts/list.json"):
        if acc.get("hidden"):
            continue
        subs = acc.get("subAccounts") or []
        if subs:  # parent accounts can't hold transactions; use their sub-accounts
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
    for name, cat_id in cats.items():  # accept "Parent / Sub" or just "Sub"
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
    """Upload the screenshot; the returned picture id is then linked via pictureIds."""
    result = await ebk.call(
        "POST",
        "transaction/pictures/upload.json",
        files={"picture": (f"{image_id}.jpg", jpeg, "image/jpeg")},
    )
    return result["pictureId"]


# --- Helpers ----------------------------------------------------------------
def to_cents(amount: float) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    m += 1
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def split_cents(total: int, parts: int) -> list[int]:
    base = total // parts
    return [base] * (parts - 1) + [total - base * (parts - 1)]  # remainder on the last part


def to_ebk_time(d: date) -> tuple[int, int]:
    """Unix time plus UTC offset in minutes. Today uses the current time; other dates
    use noon so timezone shifts can't move them to a different day."""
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
    return text[: COMMENT_MAX_LEN - len(suffix)] + suffix  # marker must survive truncation


async def book_payment(
    ebk: Ebk, lookups: Lookups, p: Payment, image_id: str, jpeg: bytes, index: int, spread_months: int
) -> dict:
    base = {"index": index, "merchant": p.merchant, "amount": p.amount, "direction": p.direction}

    if p.direction not in ("expense", "income"):
        return {**base, "status": "skipped", "reason": f"direction '{p.direction}' is not booked"}
    if p.confidence < MIN_CONFIDENCE:
        return {**base, "status": "skipped", "reason": f"confidence {p.confidence} < {MIN_CONFIDENCE}"}
    cents = to_cents(p.amount)
    if cents <= 0:
        return {**base, "status": "skipped", "reason": "amount must be positive"}

    account_name = EBK_ACCOUNT_MAP.get(p.payment_method, EBK_DEFAULT_ACCOUNT)
    account = lookups.accounts.get(account_name)
    if not account:
        return {**base, "status": "error", "reason": f"account '{account_name}' not found"}
    if p.currency and p.currency.upper() != account["currency"].upper():
        return {
            **base,
            "status": "skipped",
            "reason": f"currency {p.currency} differs from account currency {account['currency']}",
        }

    category_id = find_category(lookups, p.direction, p.category)
    if not category_id:
        return {**base, "status": "error", "reason": f"no usable {p.direction} category (model said '{p.category}')"}

    tag_id = await get_or_create_tag(ebk, lookups, p.merchant)
    first_date = parse_date(p.date)
    created, duplicates, picture_errors = [], 0, []

    for part, part_cents in enumerate(split_cents(cents, spread_months)):
        marker = f"[monet:{image_id}:{index}:{part}]"
        if await marker_exists(ebk, marker):
            duplicates += 1
            continue

        # A picture can only belong to one transaction, so upload one copy per
        # transaction (one per month part when spreading, one per payment).
        # A failed upload must not block the booking itself.
        picture_ids: list[str] = []
        try:
            picture_ids.append(await upload_picture(ebk, jpeg, image_id))
        except (httpx.HTTPError, EbkError) as exc:
            picture_errors.append(f"part {part}: {exc}")

        ts, offset = to_ebk_time(add_months(first_date, part))
        tx = await ebk.call(
            "POST",
            "transactions/add.json",
            json={
                "type": EBK_TX_EXPENSE if p.direction == "expense" else EBK_TX_INCOME,
                "categoryId": category_id,
                "time": ts,
                "utcOffset": offset,
                "sourceAccountId": account["id"],
                "sourceAmount": part_cents,
                "tagIds": [tag_id] if tag_id else [],
                "pictureIds": picture_ids,
                "comment": build_comment(p, marker, part, spread_months),
            },
        )
        created.append(tx["id"])

    status = "created" if created else "duplicate"
    result = {**base, "status": status, "account": account_name, "transaction_ids": created, "duplicates": duplicates}
    if picture_errors:
        result["picture_errors"] = picture_errors
    return result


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


# --- Routes -----------------------------------------------------------------
@app.get("/health")
async def health():
    return {"status": "ok", "model": MODEL}


@app.post("/upload")
async def upload(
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

    image_id = hashlib.sha256(raw).hexdigest()[:16]  # used in the de-duplication marker
    jpeg = prepare_image(raw)

    async with ebk_client() as http:
        ebk = Ebk(http)
        try:  # fail fast, before the slow inference, if ezBookkeeping is unreachable
            lookups = await load_lookups(ebk)
        except (httpx.HTTPError, EbkError) as exc:
            raise HTTPException(status_code=502, detail=f"ezBookkeeping lookup failed: {exc}")

        labels = sorted(set(lookups.categories["expense"]) | set(lookups.categories["income"]))
        schema = MultiplePayments.model_json_schema()
        schema["$defs"]["Payment"]["properties"]["category"]["enum"] = labels + [""]

        payload = {
            "model": MODEL,
            "think": False,
            "stream": False,
            "format": schema,  # constrains the output, including the category enum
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
                raise HTTPException(status_code=502, detail=f"Ollama request failed: {exc}")
            elapsed = time.perf_counter() - started

        body = resp.json()
        content = body.get("message", {}).get("content", "")
        try:
            parsed = MultiplePayments.model_validate_json(content)
        except ValidationError:
            print(f"[{image_id}] invalid model output: {content!r}", flush=True)
            raise HTTPException(status_code=422, detail="Model returned invalid JSON")

        bookings = []
        for i, payment in enumerate(parsed.payments):
            try:
                bookings.append(await book_payment(ebk, lookups, payment, image_id, jpeg, i, spread_months))
            except (httpx.HTTPError, EbkError) as exc:
                bookings.append({"index": i, "merchant": payment.merchant, "status": "error", "reason": str(exc)})

    result = {
        "image_id": image_id,
        "payments": parsed.model_dump(),
        "bookings": bookings,
        "meta": {
            "model": MODEL,
            "elapsed_s": round(elapsed, 1),
            "prompt_tokens": body.get("prompt_eval_count"),
            "output_tokens": body.get("eval_count"),
        },
    }
    print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)
    return result