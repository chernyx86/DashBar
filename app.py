"""Single-venue intake service for the DashBar browser prototype."""

import asyncio
import csv
import io
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import date
from pathlib import Path
from time import monotonic
from typing import Literal
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import psycopg
from cryptography.fernet import Fernet
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from psycopg.rows import dict_row

from edi import EdiError, parse_edi
from invoice_vision import (VisionError, needs_visual, read_gemini_invoice,
                            read_visual_invoice, select_visual_draft, visual_pages)
from ocr import IMAGE_FORMATS, MAX_PIXELS, RecognitionError, recognize

HTML = Path(__file__).with_name("index.html")
FORMATS = {".pdf", ".xlsx", ".xls", ".csv", ".tsv", ".txt", ".xml"} | IMAGE_FORMATS
MAX_BYTES = 20 * 1024 * 1024
DRIVE = "https://www.googleapis.com/drive/v3"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
IIKO = "https://api-ru.iiko.services"
TELEGRAM = "https://api.telegram.org"
OPENAI_RESPONSES = "https://api.openai.com/v1/responses"
AI_INSTRUCTIONS = (
    "Ты помощник барменеджера DashBar. Ответь на вопрос по-русски простым текстом без Markdown. "
    "Предлагай конкретные проверяемые действия. Счётчики показывают наличие данных, "
    "по ним нельзя восстановить цены, остатки, суммы или названия. Не выдумывай цифры. "
    "При недостатке данных объясни, какие отчёты открыть. У тебя нет доступа к учётной системе."
)
DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{8,200}$")


class RemoteError(Exception):
    pass


class Store:
    schema = """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY, digest TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL, source TEXT NOT NULL, data BLOB NOT NULL,
            reviewed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP NOT NULL
        );
        CREATE TABLE IF NOT EXISTS seen (
            source TEXT NOT NULL, external_id TEXT NOT NULL,
            PRIMARY KEY (source, external_id)
        );
        CREATE TABLE IF NOT EXISTS audit (
            id INTEGER PRIMARY KEY, action TEXT NOT NULL, target TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP NOT NULL
        );
    """

    def __init__(self, path, cipher):
        self.path, self.cipher = Path(path), cipher
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript(self.schema)

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def execute(self, db, statement, params):
        return db.execute(statement, params)

    def record_audit(self, action, target):
        with closing(self.connect()) as db, db:
            self.execute(db, "INSERT INTO audit(action,target) VALUES (?,?)", (action, target))

    def setting(self, key, default=None):
        with closing(self.connect()) as db:
            row = self.execute(db, "SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(self.cipher.decrypt(row["value"])) if row else default

    def set_setting(self, key, value, audit=False):
        with closing(self.connect()) as db, db:
            self.execute(db, "INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, self.cipher.encrypt(json.dumps(value).encode())))
            if audit:
                self.execute(db, "INSERT INTO audit(action,target) VALUES (?,?)", ("configure", key))

    def has_seen(self, source, external_id):
        with closing(self.connect()) as db:
            return self.execute(db, "SELECT 1 FROM seen WHERE source=? AND external_id=?",
                              (source, external_id)).fetchone() is not None

    def put(self, source, external_id, name, data):
        name = clean_filename(name)
        if not data or len(data) > MAX_BYTES:
            raise ValueError("Допустимы файлы до 20 МБ.")
        digest = hashlib.sha256(data).hexdigest()
        protected_name = self.cipher.encrypt(name.encode())
        with closing(self.connect()) as db, db:
            if external_id and not self.execute(
                db, "INSERT INTO seen VALUES (?,?) ON CONFLICT DO NOTHING", (source, external_id)
            ).rowcount:
                return False
            inserted = self.execute(
                db, "INSERT INTO documents(digest,name,source,data) VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                (digest, protected_name, source, self.cipher.encrypt(data))
            ).rowcount > 0
            if inserted:
                self.execute(db, "INSERT INTO audit(action,target) VALUES (?,?)", ("received", digest))
            return inserted

    def list(self, after_id=0):
        page_size = 250
        with closing(self.connect()) as db:
            rows = self.execute(
                db, """SELECT id,name,source,created_at FROM documents
                   WHERE reviewed=0 AND id>? ORDER BY id LIMIT ?""",
                (after_id, page_size + 1),
            ).fetchall()
        visible = rows[:page_size]
        documents = [{**dict(row), "name": self.cipher.decrypt(row["name"]).decode()} for row in visible]
        return documents, visible[-1]["id"] if len(rows) > page_size else None

    def download(self, ident):
        with closing(self.connect()) as db:
            row = self.execute(db, "SELECT name,data FROM documents WHERE id=?", (ident,)).fetchone()
        if not row:
            raise HTTPException(404, "Файл не найден.")
        return self.cipher.decrypt(row["name"]).decode(), self.cipher.decrypt(row["data"])

    def reviewed(self, ident):
        with closing(self.connect()) as db, db:
            changed = self.execute(db, "UPDATE documents SET reviewed=1 WHERE id=? AND reviewed=0", (ident,)).rowcount
            if changed:
                self.execute(db, "INSERT INTO audit(action,target) VALUES (?,?)", ("reviewed", str(ident)))


class PostgresStore(Store):
    def __init__(self, dsn, cipher):
        self.dsn, self.cipher = dsn, cipher
        schema = (self.schema.replace("id INTEGER PRIMARY KEY", "id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY")
                  .replace(" BLOB ", " BYTEA ")
                  .replace("name TEXT NOT NULL", "name BYTEA NOT NULL")
                  .replace("TEXT DEFAULT CURRENT_TIMESTAMP", "TEXT DEFAULT (CURRENT_TIMESTAMP::text)"))
        with closing(self.connect()) as db, db:
            db.execute(schema)
            db.execute("""
                CREATE TABLE IF NOT EXISTS cloud_profiles (
                    key_hash bytea PRIMARY KEY,
                    snapshot bytea NOT NULL,
                    revision bigint NOT NULL DEFAULT 1
                )
            """)

    def create_profile(self, data):
        key = secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute("INSERT INTO cloud_profiles (key_hash, snapshot) VALUES (%s, %s)",
                       (self.profile_hash(key), self.cipher.encrypt(data)))
        return {"key": key, "revision": 1}

    def read_profile(self, key):
        with self.connect() as db:
            row = db.execute("SELECT snapshot, revision FROM cloud_profiles WHERE key_hash=%s",
                             (self.profile_hash(key),)).fetchone()
        if not row:
            raise HTTPException(404, "Облачный профиль не найден.")
        return {"snapshot": json.loads(self.cipher.decrypt(row["snapshot"])), "revision": row["revision"]}

    def update_profile(self, key, revision, data):
        with self.connect() as db:
            row = db.execute(
                """UPDATE cloud_profiles SET snapshot=%s, revision=revision+1
                   WHERE key_hash=%s AND revision=%s RETURNING revision""",
                (self.cipher.encrypt(data), self.profile_hash(key), revision),
            ).fetchone()
        if not row:
            raise HTTPException(409, "Копия изменилась или ключ неверен. Откройте актуальную копию.")
        return {"revision": row["revision"]}

    @staticmethod
    def profile_hash(key):
        return hashlib.sha256(key.encode()).digest()

    def connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5)

    def execute(self, db, statement, params):
        return db.execute(statement.replace("?", "%s"), params)


def clean_filename(name):
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or len(name) > 240 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("Недопустимое имя файла.")
    if Path(name).suffix.lower() not in FORMATS:
        raise ValueError("Поддерживаются PDF, Excel, CSV, TSV, TXT, XML, JPG, PNG и WEBP.")
    return name


def parse_drive_folder(link):
    try:
        url = urlsplit(link)
        valid = url.scheme == "https" and url.netloc == "drive.google.com"
        match = re.fullmatch(r"/drive/(?:u/\d+/)?folders/([^/]+)/?", url.path)
        key = parse_qs(url.query).get("resourcekey", [""])[0]
        if valid and match and DRIVE_ID.fullmatch(match[1]) and (not key or DRIVE_ID.fullmatch(key)):
            return match[1], key
    except ValueError:
        pass
    raise ValueError("Нужна ссылка вида https://drive.google.com/drive/folders/…")


def parse_sheet_link(link):
    try:
        url = urlsplit(link)
        match = re.fullmatch(r"/spreadsheets/(?:u/\d+/)?d/([^/]+)(?:/edit|/view|/preview)?/?", url.path)
        params = parse_qs(url.query)
        gid = parse_qs(url.fragment).get("gid", params.get("gid", [""]))[0]
        key = params.get("resourcekey", [""])[0]
        if (url.scheme == "https" and url.netloc == "docs.google.com" and match
                and DRIVE_ID.fullmatch(match[1]) and (not key or DRIVE_ID.fullmatch(key))
                and (not gid or re.fullmatch(r"[0-9]{1,10}", gid))):
            return match[1], int(gid) if gid else None, key
    except ValueError:
        pass
    raise ValueError("Укажите ссылку Google Таблиц вида https://docs.google.com/spreadsheets/d/…/edit.")


def sheet_url(sheet_id):
    return f"{SHEETS}/{sheet_id}"


async def queue_sheet(store, client, link):
    sheet_id, gid, resource_key = parse_sheet_link(link)
    headers, params = await asyncio.to_thread(drive_auth)
    if resource_key:
        headers["X-Goog-Drive-Resource-Keys"] = f"{sheet_id}/{resource_key}"
    url = sheet_url(sheet_id)
    meta = await remote_json(client, "GET", url, "Google Таблицы", headers=headers,
                             params={**params, "fields": "properties(title),sheets(properties(sheetId,title,index))"})
    sheets = [item["properties"] for item in meta.get("sheets", []) if "properties" in item]
    if not sheets:
        raise ValueError("В Google Таблице нет доступных листов.")
    target = (min(sheets, key=lambda item: item.get("index", 0)) if gid is None else
              next((item for item in sheets if item.get("sheetId") == gid), None))
    if not target:
        raise ValueError("Лист из ссылки не найден. Откройте нужный лист и скопируйте его ссылку.")
    title = target["title"]
    cell_range = quote("'" + title.replace("'", "''") + "'", safe="")
    payload = await remote_file(client, url + "/values/" + cell_range, "Google Таблицы",
                                params={**params, "valueRenderOption": "FORMATTED_VALUE"}, headers=headers)
    try:
        values = json.loads(payload).get("values", [])
    except (ValueError, AttributeError) as error:
        raise RemoteError("Google Таблицы: не удалось прочитать ответ API.") from error
    if not values:
        raise ValueError("Выбранный лист пуст.")
    csv_file = io.StringIO(newline="")
    csv.writer(csv_file, delimiter=";").writerows(values)
    name = re.sub(r"[\x00-\x1f\x7f/\\]", " ", f"{meta.get('properties', {}).get('title', 'Таблица')} · {title}")
    return store.put("sheets", None, name[:225].strip() + ".csv", csv_file.getvalue().encode("utf-8"))


async def remote_json(client, method, url, service, **kwargs):
    try:
        response = await client.request(method, url, **kwargs)
        if response.is_error:
            raise RemoteError(f"{service}: HTTP {response.status_code}.")
        return response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise RemoteError(f"{service}: запрос не выполнен или ответ не читается.") from error


async def remote_file(client, url, service, **kwargs):
    try:
        async with client.stream("GET", url, **kwargs) as response:
            if response.is_error:
                raise RemoteError(f"{service}: файл недоступен, HTTP {response.status_code}.")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise ValueError("Файл превышает лимит 20 МБ.")
            return bytes(data)
    except httpx.HTTPError as error:
        raise RemoteError(f"{service}: не удалось скачать файл.") from error


def drive_auth():
    account = os.getenv("BM_DRIVE_SERVICE_ACCOUNT")
    if account:
        try:
            from google.auth.transport.requests import Request as GoogleRequest
            from google.oauth2 import service_account
            credentials = service_account.Credentials.from_service_account_file(
                account, scopes=["https://www.googleapis.com/auth/drive.readonly"]
            )
            credentials.refresh(GoogleRequest())
            return {"Authorization": "Bearer " + credentials.token}, {}
        except Exception as error:
            raise RemoteError("Google Drive: не удалось авторизовать сервисный аккаунт.") from error
    key = os.getenv("BM_DRIVE_API_KEY")
    if key:
        return {}, {"key": key}
    raise RemoteError("Google Drive: настройте сервисный аккаунт или ключ API для общей папки.")


def drive_bar_file(name, bar_only):
    marker = r"(?:^|[-–—(,]\s*){}(?=$|[\s.),–—-])"
    stem = Path(name).stem
    if re.search(marker.format("(?:кухня|кальян)"), stem, re.I):
        return False
    return not bar_only or bool(re.search(marker.format("бар"), stem, re.I))


async def sync_drive(store, client, config):
    headers, params = await asyncio.to_thread(drive_auth)
    pending = [(config["folder"], config["resource"])]
    visited = set()
    count, failed, excluded = 0, 0, 0
    while pending:
        folder, key = pending.pop()
        if folder in visited:
            continue
        visited.add(folder)
        query = {**params, "q": f"'{folder}' in parents and trashed = false",
                 "supportsAllDrives": "true", "includeItemsFromAllDrives": "true", "pageSize": 1000,
                 "fields": "nextPageToken,files(id,name,mimeType,size,createdTime,modifiedTime,resourceKey)"}
        request_headers = {**headers, **({"X-Goog-Drive-Resource-Keys": f"{folder}/{key}"} if key else {})}
        while True:
            page = await remote_json(client, "GET", DRIVE + "/files", "Google Drive",
                                     params=query, headers=request_headers)
            for record in page.get("files", []):
                file_id, file_key = record.get("id", ""), record.get("resourceKey", "")
                if not DRIVE_ID.fullmatch(file_id) or (file_key and not DRIVE_ID.fullmatch(file_key)):
                    continue
                if record.get("mimeType") == "application/vnd.google-apps.folder":
                    if config["recursive"]:
                        pending.append((file_id, file_key))
                    continue
                try:
                    name = clean_filename(record.get("name"))
                except ValueError:
                    continue
                stamp = record.get("modifiedTime") or record.get("createdTime") or ""
                if stamp[:10] < config["since"] or int(record.get("size") or 0) > MAX_BYTES:
                    continue
                if not drive_bar_file(name, config.get("bar_only", False)):
                    excluded += 1
                    continue
                revision = file_id + ":" + stamp
                if store.has_seen("drive", revision):
                    continue
                file_headers = dict(headers)
                if file_key:
                    file_headers["X-Goog-Drive-Resource-Keys"] = f"{file_id}/{file_key}"
                try:
                    data = await remote_file(client, f"{DRIVE}/files/{file_id}", "Google Drive",
                                             params={**params, "alt": "media", "supportsAllDrives": "true"},
                                             headers=file_headers)
                    count += store.put("drive", revision, name, data)
                except (ValueError, RemoteError):
                    failed += 1
            if not page.get("nextPageToken"):
                break
            query["pageToken"] = page["nextPageToken"]
    return (f"Добавлено: {count}." + (f" Пропущено по фильтру бара: {excluded}." if excluded else "")
            + (f" Ошибок скачивания: {failed}. Файлы будут проверены снова." if failed else ""))


async def telegram_call(client, token, method, body):
    result = await remote_json(client, "POST", f"{TELEGRAM}/bot{token}/{method}", "Telegram", json=body)
    if not result.get("ok"):
        raise RemoteError("Telegram: запрос отклонён.")
    return result.get("result")


async def sync_telegram(store, client, config):
    token, chat = config["token"], config["chat"]
    offset_key = "telegram_offset:" + hashlib.sha256(token.encode()).hexdigest()
    offset = store.setting(offset_key, 0)
    updates = await telegram_call(client, token, "getUpdates",
                                  {"offset": offset, "limit": 100, "timeout": 1,
                                   "allowed_updates": ["message", "channel_post"]})
    count, skipped = 0, 0
    for update in updates:
        message = update.get("message") or update.get("channel_post") or {}
        if str(message.get("chat", {}).get("id")) == chat:
            document = message.get("document")
            photos = [photo for photo in (message.get("photo") or []) if photo.get("file_id")]
            if not document and photos:
                document = max(photos, key=lambda p: p.get("width", 0) * p.get("height", 0))
                document = {**document, "file_name": f"telegram-{update['update_id']}.jpg"}
            if document:
                try:
                    name = clean_filename(document.get("file_name"))
                    if int(document.get("file_size") or 0) > MAX_BYTES:
                        raise ValueError("Файл больше 20 МБ.")
                    external_id = str(document.get("file_unique_id") or update["update_id"])
                    if not store.has_seen("telegram", external_id):
                        info = await telegram_call(client, token, "getFile", {"file_id": document["file_id"]})
                        path = info.get("file_path")
                        if not path:
                            raise RemoteError("Telegram: у вложения нет пути для скачивания.")
                        data = await remote_file(client, f"{TELEGRAM}/file/bot{token}/{quote(path, safe='/')}", "Telegram")
                        count += store.put("telegram", external_id, name, data)
                except ValueError:
                    skipped += 1
        store.set_setting(offset_key, update["update_id"] + 1)
    return f"Добавлено: {count}." + (f" Неподдерживаемых вложений: {skipped}." if skipped else "")


class DriveConfig(BaseModel):
    link: str = Field(max_length=1000)
    since: date | None = None
    recursive: bool = False
    bar_only: bool = False


class TelegramConfig(BaseModel):
    chat: str = Field(pattern=r"^-?\d{1,20}$")
    token: SecretStr | None = None


class IikoConfig(BaseModel):
    app_id: str = Field(min_length=1, max_length=250)
    client_secret: SecretStr
    api_key: SecretStr


async def iiko_read(client, values):
    result = await remote_json(client, "POST", IIKO + "/api/v2/access_token", "iiko", json={
        "appId": values["app_id"], "clientSecret": values["client_secret"], "apiKey": values["api_key"]
    })
    token = result.get("token")
    if not token:
        raise RemoteError("iiko: в ответе авторизации нет токена.")
    result = await remote_json(client, "POST", IIKO + "/api/1/organizations", "iiko", json={},
                               headers={"Authorization": "Bearer " + token})
    if not isinstance(result.get("organizations"), list):
        raise RemoteError("iiko: в ответе нет списка организаций.")
    return [str(org.get("name", "")) for org in result["organizations"]]


async def synchronize(app, source=None):
    if app.state.lock.locked():
        return
    async with app.state.lock:
        for name, worker in (("drive", sync_drive), ("telegram", sync_telegram)):
            if source and name != source:
                continue
            config = app.state.store.setting(name)
            if not config:
                continue
            if name == "drive" and app.state.drive_folder_lock and config["folder"] != app.state.drive_folder_lock:
                app.state.status[name] = "Папка не относится к настроенному заведению. Подключите его папку."
                continue
            try:
                status = await worker(app.state.store, app.state.client, config)
            except RemoteError as error:
                status = str(error)
            except Exception:
                status = "Не удалось завершить синхронизацию. Попытка повторится."
            app.state.status[name] = status


@asynccontextmanager
async def lifespan(app):
    token = os.environ.get("BM_OPERATOR_TOKEN", "")
    if len(token) < 24:
        raise RuntimeError("BM_OPERATOR_TOKEN должен содержать минимум 24 символа.")
    if os.getenv("BM_PUSH_TOKEN") and (len(os.environ["BM_PUSH_TOKEN"]) < 24 or
                                       hmac.compare_digest(token.encode(), os.environ["BM_PUSH_TOKEN"].encode())):
        raise RuntimeError("BM_PUSH_TOKEN должен быть отдельным ключом минимум из 24 символов.")
    app.state.operator = token
    app.state.push = os.getenv("BM_PUSH_TOKEN", "")
    app.state.ai_key = os.getenv("BM_AI_OPENAI_KEY", "").strip()
    app.state.ai_model = os.getenv("BM_AI_OPENAI_MODEL", "").strip()
    app.state.vision_model = os.getenv("BM_INVOICE_VISION_MODEL", "").strip()
    app.state.vision_openai_key = os.getenv("BM_INVOICE_OPENAI_KEY", "").strip() or app.state.ai_key
    app.state.vision_gemini_key = os.getenv("BM_INVOICE_GEMINI_KEY", "").strip()
    app.state.vision_gemini_model = os.getenv("BM_INVOICE_GEMINI_MODEL", "").strip()
    app.state.drive_folder_lock = os.getenv("BM_DRIVE_FOLDER_LOCK", "").strip()
    cipher = Fernet(os.environ["BM_ENCRYPTION_KEY"])
    postgres_dsn = os.getenv("BM_POSTGRES_DSN")
    app.state.store = (PostgresStore(postgres_dsn, cipher) if postgres_dsn else
                       Store(os.getenv("BM_DB", "data/intake.sqlite3"), cipher))
    app.state.status, app.state.lock = {}, asyncio.Lock()
    app.state.ocr_lock = asyncio.Lock()
    async with httpx.AsyncClient(timeout=30) as client:
        app.state.client = client

        async def poll():
            while True:
                await synchronize(app)
                await asyncio.sleep(max(10, int(os.getenv("BM_INTERVAL_SECONDS", "60"))))

        task = asyncio.create_task(poll())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def authenticate(provided, expected):
    if not expected or not hmac.compare_digest(provided.encode(), ("Bearer " + expected).encode()):
        raise HTTPException(401, "Нужен ключ доступа.")


def operator(request: Request, authorization: str = Header(default="")):
    authenticate(authorization, request.app.state.operator)


@app.get("/")
def index():
    return FileResponse(HTML, headers={"Cache-Control": "no-store"})


@app.get("/healthz")
def health(request: Request):
    try:
        with closing(request.app.state.store.connect()) as db:
            db.execute("SELECT id FROM documents LIMIT 0")
    except (sqlite3.Error, psycopg.Error) as error:
        raise HTTPException(503, "Хранилище очереди недоступно.") from error
    return {"status": "ok"}


app.mount("/assets", StaticFiles(directory=HTML.parent / "assets"), name="assets")
app.mount("/modules", StaticFiles(directory=HTML.parent / "modules"), name="modules")


class AssistantContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoices: int = Field(ge=0, le=1_000_000)
    price_items: int = Field(ge=0, le=1_000_000)
    stock_items: int = Field(ge=0, le=1_000_000)
    counts: int = Field(ge=0, le=1_000_000)
    sales_rows: int = Field(ge=0, le=1_000_000)


class AssistantQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=700)
    context: AssistantContext


@app.post("/api/intake/assistant", dependencies=[Depends(operator)])
async def ask_assistant(request: Request, values: AssistantQuestion):
    state = request.app.state
    if not (state.ai_key and state.ai_model):
        raise HTTPException(503, "Внешний ИИ не настроен.")
    question = values.question.strip()
    if not question:
        raise HTTPException(422, "Введите вопрос.")
    payload = {
        "model": state.ai_model, "instructions": AI_INSTRUCTIONS,
        "input": json.dumps({"question": question, "context": values.context.model_dump()},
                            ensure_ascii=False),
        "store": False, "max_output_tokens": 350,
    }
    state.store.record_audit("assistant_requested", "openai")
    try:
        response = await state.client.post(
            OPENAI_RESPONSES, headers={"Authorization": "Bearer " + state.ai_key},
            json=payload, timeout=15.0, follow_redirects=False,
        )
        response.raise_for_status()
        data = response.json()
        chunks = [
            part["text"] for item in data["output"] if item.get("type") == "message"
            for part in item["content"]
            if part.get("type") == "output_text" and isinstance(part.get("text"), str)
        ]
        answer = "\n".join(chunks).strip()
        if data.get("status") != "completed" or not answer:
            raise ValueError("Incomplete assistant response")
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise HTTPException(502, "Внешний ИИ временно недоступен.") from error
    return {"answer": answer[:2500]}


@app.get("/api/intake", dependencies=[Depends(operator)])
def queue(request: Request, after_id: int = Query(default=0, ge=0, le=2**63-1)):
    store = request.app.state.store
    drive = store.setting("drive")
    telegram = store.setting("telegram")
    documents, next_cursor = store.list(after_id)
    return {"documents": documents, "next_cursor": next_cursor, "status": request.app.state.status,
            "drive": ({k: drive[k] for k in ("since", "recursive")} if drive else None),
            "telegram": ({"chat": telegram["chat"]} if telegram else None),
            "iiko": bool(store.setting("iiko")),
            "assistant_available": bool(request.app.state.ai_key and request.app.state.ai_model)}


@app.put("/api/intake/drive", dependencies=[Depends(operator)])
def configure_drive(request: Request, values: DriveConfig):
    try:
        folder, key = parse_drive_folder(values.link)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    if request.app.state.drive_folder_lock and folder != request.app.state.drive_folder_lock:
        raise HTTPException(422, "Эта папка не относится к настроенному заведению.")
    request.app.state.store.set_setting("drive", {"folder": folder, "resource": key,
        "since": values.since.isoformat() if values.since else "", "recursive": values.recursive, "bar_only": values.bar_only}, audit=True)
    return {"ok": True}


class SheetLink(BaseModel):
    link: str = Field(max_length=2048)


@app.post("/api/intake/sheets", dependencies=[Depends(operator)])
async def import_sheet(request: Request, values: SheetLink):
    try:
        accepted = await queue_sheet(request.app.state.store, request.app.state.client, values.link)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except RemoteError as error:
        raise HTTPException(502, str(error)) from error
    return {"accepted": accepted}


@app.put("/api/intake/telegram", dependencies=[Depends(operator)])
def configure_telegram(request: Request, values: TelegramConfig):
    store = request.app.state.store
    old = store.setting("telegram", {})
    token = values.token.get_secret_value().strip() if values.token else old.get("token", "")
    if not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{20,}", token):
        raise HTTPException(422, "Укажите токен Telegram-бота.")
    store.set_setting("telegram", {"chat": values.chat, "token": token}, audit=True)
    return {"ok": True}


@app.put("/api/intake/iiko", dependencies=[Depends(operator)])
async def configure_iiko(request: Request, values: IikoConfig):
    config = {"app_id": values.app_id.strip(), "client_secret": values.client_secret.get_secret_value(),
              "api_key": values.api_key.get_secret_value()}
    if not all(config.values()):
        raise HTTPException(422, "Нужны App ID, Client Secret и API Key.")
    try:
        organizations = await iiko_read(request.app.state.client, config)
    except RemoteError as error:
        raise HTTPException(502, str(error)) from error
    request.app.state.store.set_setting("iiko", config, audit=True)
    return {"organizations": organizations}


@app.post("/api/intake/sync", dependencies=[Depends(operator)])
async def sync(request: Request, source: Literal["drive", "telegram"] | None = None):
    if source and request.app.state.lock.locked():
        raise HTTPException(409, "Источник сохранён. Синхронизация уже идёт. Обновите документы через минуту.")
    await synchronize(request.app, source)
    if source:
        status = request.app.state.status.get(source)
        return {source: status} if status else {}
    return request.app.state.status


@app.get("/api/intake/documents/{ident}", dependencies=[Depends(operator)])
def download(request: Request, ident: int):
    name, data = request.app.state.store.download(ident)
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"
    })


@app.post("/api/intake/exports", dependencies=[Depends(operator)])
async def enqueue_export(request: Request, filename: str, source: str):
    if source not in {"upload", "edi", "docsinbox"}:
        raise HTTPException(422, "Выберите локальный файл, ЭДО или DocsInBox.")
    try:
        data = await bounded_body(request)
        accepted = await asyncio.to_thread(request.app.state.store.put, source, None, filename, data)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"accepted": accepted}


@app.get("/api/intake/documents/{ident}/edi", dependencies=[Depends(operator)])
def edi_document(request: Request, ident: int):
    name, data = request.app.state.store.download(ident)
    if Path(name).suffix.lower() != ".xml":
        raise HTTPException(422, "Для этого способа нужен XML УПД.")
    try:
        return parse_edi(data)
    except EdiError as error:
        raise HTTPException(422, str(error)) from error


@app.post("/api/intake/documents/{ident}/recognize", dependencies=[Depends(operator)])
async def recognize_document(request: Request, ident: int):
    lock = request.app.state.ocr_lock
    if lock.locked():
        raise HTTPException(409, "Уже распознаётся другой документ. Повторите после завершения.")
    async with lock:
        store = request.app.state.store
        name, data = await asyncio.to_thread(store.download, ident)
        state = request.app.state
        providers = [
            (name, read, key, model)
            for name, read, key, model in (
                ("openai", read_visual_invoice, state.vision_openai_key, state.vision_model),
                ("gemini", read_gemini_invoice, state.vision_gemini_key, state.vision_gemini_model),
            ) if key and model
        ]
        deadline = monotonic() + 120
        result, local_error = None, None
        try:
            result = await asyncio.to_thread(recognize, name, data, budget_seconds=60 if providers else 120)
        except RecognitionError as error:
            local_error = error
        if providers and needs_visual(result) and deadline - monotonic() > 5:
            try:
                async with asyncio.timeout(deadline - monotonic()):
                    angles = (result or {}).get("pageAngles", ())
                    pages = await asyncio.to_thread(visual_pages, name, data, angles)
                    async def call_provider(provider):
                        label, read, key, model = provider
                        await asyncio.to_thread(store.record_audit, "invoice_vision_requested", label)
                        try:
                            async with asyncio.timeout(max(.1, deadline - monotonic() - 1)):
                                return await read(state.client, key, model, pages,
                                                  timeout=max(.1, deadline - monotonic() - 1))
                        except (VisionError, TimeoutError):
                            return None

                    drafts = [draft for draft in await asyncio.gather(
                        *(call_provider(provider) for provider in providers)) if draft]
                if drafts:
                    result = select_visual_draft(result, drafts)
                elif result:
                    result["recognitionNote"] = "Внешнее распознавание не подтвердило черновик. Проверьте локальный результат."
            except (RecognitionError, TimeoutError):
                if result:
                    result["recognitionNote"] = "Внешнее распознавание не завершилось вовремя. Проверьте локальный результат."
        if result is None:
            raise HTTPException(422, str(local_error)) from local_error
        return Response(content=json.dumps(result, ensure_ascii=False),
                        media_type="application/json", headers={"Cache-Control": "no-store"})


@app.post("/api/intake/documents/{ident}/reviewed", dependencies=[Depends(operator)])
def reviewed(request: Request, ident: int):
    request.app.state.store.reviewed(ident)
    return {"ok": True}


async def bounded_body(request: Request):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > MAX_BYTES:
            raise HTTPException(413, "Файл превышает лимит 20 МБ.")
    return bytes(data)


def photos_as_pdf(data, sizes):
    images = []
    offset = 0
    try:
        for size in sizes:
            with Image.open(io.BytesIO(data[offset:offset + size])) as source:
                if source.format not in {"JPEG", "PNG", "WEBP"} or source.width * source.height > MAX_PIXELS:
                    raise ValueError("Нужны фото JPEG, PNG или WebP до 30 мегапикселей.")
                image = ImageOps.exif_transpose(source).convert("RGB")
                image.thumbnail((3200, 3200), Image.Resampling.LANCZOS)
                images.append(image)
            offset += size
        with io.BytesIO() as buffer:
            images[0].save(buffer, "PDF", save_all=True, append_images=images[1:],
                           quality=92, creationDate=None, modDate=None)
            return buffer.getvalue()
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as error:
        raise ValueError("Не удалось открыть одну из страниц. Выберите оригинальные фото ещё раз.") from error
    finally:
        for image in images:
            image.close()


@app.post("/api/intake/photos", dependencies=[Depends(operator)])
async def queue_photos(request: Request, sizes: str = Query(max_length=32)):
    if not re.fullmatch(r"[1-9]\d{0,7}(?:,[1-9]\d{0,7}){0,2}", sizes):
        raise HTTPException(422, "Выберите от одного до трёх фото одной накладной.")
    lengths = [int(size) for size in sizes.split(",")]
    if sum(lengths) > MAX_BYTES:
        raise HTTPException(413, "Фотографии должны занимать не более 20 МБ вместе.")
    data = await bounded_body(request)
    if len(data) != sum(lengths):
        raise HTTPException(422, "Одна из страниц загружена не полностью.")
    try:
        document = await asyncio.to_thread(photos_as_pdf, data, lengths)
        digest = hashlib.sha256(sizes.encode() + b"\0" + data).hexdigest()
        accepted = await asyncio.to_thread(request.app.state.store.put, "photos", digest,
                                           "Накладная с телефона.pdf", document)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"accepted": accepted}


def profile_store(request: Request):
    store = request.app.state.store
    if not isinstance(store, PostgresStore):
        raise HTTPException(503, "Облачные копии доступны на пилоте PostgreSQL.")
    return store


async def profile_body(request: Request):
    data = await bounded_body(request)
    try:
        profile = json.loads(data)
        if (not isinstance(profile, dict) or profile.get("v") != 2
                or profile.get("mode") != "own" or not isinstance(profile.get("data"), dict)):
            raise ValueError
    except (ValueError, RecursionError) as error:
        raise HTTPException(422, "Нужна резервная копия своего бара версии 2.") from error
    return data


@app.post("/api/intake/cloud-profile", dependencies=[Depends(operator)])
async def create_cloud_profile(request: Request, store=Depends(profile_store)):
    data = await profile_body(request)
    return await asyncio.to_thread(store.create_profile, data)


@app.get("/api/intake/cloud-profile", dependencies=[Depends(operator)])
def read_cloud_profile(store=Depends(profile_store), x_dashbar_profile: str = Header(min_length=43, max_length=43)):
    return Response(json.dumps(store.read_profile(x_dashbar_profile), ensure_ascii=False),
                    media_type="application/json", headers={"Cache-Control": "no-store"})


@app.put("/api/intake/cloud-profile", dependencies=[Depends(operator)])
async def update_cloud_profile(request: Request, revision: int = Query(ge=1), store=Depends(profile_store),
                               x_dashbar_profile: str = Header(min_length=43, max_length=43)):
    data = await profile_body(request)
    return await asyncio.to_thread(store.update_profile, x_dashbar_profile, revision, data)


@app.post("/api/intake/incoming")
async def incoming(request: Request, filename: str, source: str = "external",
                   authorization: str = Header(default="")):
    authenticate(authorization, request.app.state.push)
    if source not in {"external", "edi", "docsinbox"}:
        raise HTTPException(422, "Неверный источник файла.")
    data = await bounded_body(request)
    try:
        accepted = await asyncio.to_thread(request.app.state.store.put, source, None, filename, data)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"accepted": accepted}
