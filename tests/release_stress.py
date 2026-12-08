"""Run concurrent intake and OCR over loopback HTTP using synthetic documents."""

import asyncio
import io
import os
import socket
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import httpx
import psycopg
import uvicorn
from cryptography.fernet import Fernet, InvalidToken
from PIL import ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import Store, app
from test_ocr_russian import RussianInvoiceTest
from tools.migrate_intake_queue import migrate


def auth(name):
    return {"Authorization": "Bearer " + os.environ[name]}


def verify_migration(tmp, target):
    source = Store(Path(tmp) / "legacy.sqlite3", target.cipher)
    assert source.put("external", "legacy-1", "migrated.csv", b"legacy stock fixture")
    assert source.put("external", "legacy-2", "reviewed.csv", b"legacy reviewed fixture")
    source.reviewed(2)
    with closing(source.connect()) as db, db:
        db.execute("UPDATE documents SET id=id+10000")
        original = db.execute("SELECT data FROM documents WHERE id=10002").fetchone()[0]
        db.execute("UPDATE documents SET data=? WHERE id=10002", (b"broken",))
    try:
        migrate(source.path, target)
    except InvalidToken:
        pass
    else:
        raise AssertionError("Corrupt migration was accepted")
    with target.connect() as db:
        assert db.execute("SELECT 1 FROM documents WHERE id >= 10001").fetchone() is None
    with closing(source.connect()) as db, db:
        db.execute("UPDATE documents SET data=? WHERE id=10002", (original,))
    assert migrate(source.path, target) == (2, 2, 2)
    assert migrate(source.path, target) == (2, 0, 0)
    assert target.download(10001) == ("migrated.csv", b"legacy stock fixture")
    assert target.download(10002) == ("reviewed.csv", b"legacy reviewed fixture")
    assert target.has_seen("external", "legacy-1")
    assert target.put("external", None, "after.csv", b"created after migration")
    assert [row["id"] for row in target.list(10000)[0]] == [10001, 10003]
    print("PASS SQLite → PostgreSQL: corrupt copy rolled back, originals and review states "
          "preserved, retry kept both rows, new inserts continued from the imported IDs.")


async def upload_csv(client, number, slot):
    async with slot:
        body = ("Позиция;Количество;Цена\n" +
                "".join(f"Позиция {i};1;100;{number}\n" for i in range(50))).encode()
        response = await client.post("/api/intake/incoming", params={"filename": f"load-{number}.csv"},
                                     headers=auth("BM_PUSH_TOKEN"), content=body)
        return response.raise_for_status().json()["accepted"]


async def verify_snapshots(client, operator):
    snapshot = {"v": 2, "mode": "own", "data": {"invoices": []}}
    created = (await client.post("/api/intake/cloud-profile", headers=operator, json=snapshot))
    created = created.raise_for_status().json()
    headers = {**operator, "X-DashBar-Profile": created["key"]}
    updates = await asyncio.gather(*(
        client.put("/api/intake/cloud-profile?revision=1", headers=headers, json=snapshot)
        for _ in range(8)
    ))
    assert sorted(response.status_code for response in updates) == [200] + [409] * 7
    response = await client.get("/api/intake/cloud-profile", headers=headers)
    assert response.raise_for_status().json() == {"snapshot": snapshot, "revision": 2}
    assert response.headers["cache-control"] == "no-store"
    assert (await client.get("/api/intake/cloud-profile", headers={
        **headers, "X-DashBar-Profile": "0" * 43,
    })).status_code == 404


async def exercise(client, fixture, postgres):
    operator = auth("BM_OPERATOR_TOKEN")
    queue_url = "/api/intake"
    assert (await client.get("/healthz")).raise_for_status().json() == {"status": "ok"}
    uploaded = await client.post(queue_url + "/exports", headers=operator, content=fixture,
                                 params={"filename": "synthetic.pdf", "source": "upload"})
    assert uploaded.raise_for_status().json() == {"accepted": True}
    initial = (await client.get(queue_url, headers=operator)).raise_for_status().json()
    original = initial["documents"][-1]
    original_url = f"{queue_url}/documents/{original['id']}"
    assert (await client.get(original_url, headers=auth("BM_PUSH_TOKEN"))).status_code == 401
    assert (await client.get(original_url, headers=operator)).raise_for_status().content == fixture

    start = perf_counter()
    ocr = asyncio.create_task(client.post(original_url + "/recognize", headers=operator))
    for _ in range(500):
        if app.state.ocr_lock.locked():
            break
        if ocr.done():
            raise AssertionError(f"OCR completed before contention check: {ocr.result().status_code}")
        await asyncio.sleep(.01)
    assert app.state.ocr_lock.locked()
    slot = asyncio.Semaphore(12)
    loads = asyncio.gather(*(upload_csv(client, i % 260, slot) for i in range(300)))
    busy = await client.post(original_url + "/recognize", headers=operator)
    assert busy.status_code == 409, busy.text
    assert (await client.get("/healthz")).raise_for_status().json() == {"status": "ok"}
    assert sum(await loads) == 260
    upload_time = perf_counter() - start
    result = (await ocr).raise_for_status().json()
    assert result["total"] == "648", result
    assert [(row["pos"], row["qty"], row["gross"]) for row in result["rows"]] == [
        ("Сироп", "2", "288"), ("Тоник", "3", "360"),
    ], result
    ocr_time = perf_counter() - start

    first = (await client.get(queue_url, headers=operator)).raise_for_status().json()
    second = (await client.get(queue_url, headers=operator, params={
        "after_id": first["next_cursor"],
    })).raise_for_status().json()
    files = first["documents"] + second["documents"]
    assert len(first["documents"]) == 250 and second["next_cursor"] is None
    assert len(files) == len({row["id"] for row in files}) == 261
    completed = await asyncio.gather(*(
        client.post(original_url + "/reviewed", headers=operator) for _ in range(8)
    ))
    assert all(response.is_success for response in completed)
    assert (await client.get(original_url, headers=operator)).raise_for_status().content == fixture
    with closing(app.state.store.connect()) as db:
        rows = db.execute("SELECT action, count(*) AS amount FROM audit GROUP BY action").fetchall()
        counts = {row["action"]: row["amount"] for row in rows}
        assert counts == {"received": 261, "reviewed": 1}, counts
    if postgres:
        await verify_snapshots(client, operator)
    broken = b"synthetic unreadable image"
    uploaded = await client.post(queue_url + "/exports", headers=operator, content=broken,
                                 params={"filename": "broken.png", "source": "upload"})
    assert uploaded.raise_for_status().json() == {"accepted": True}
    remaining = (await client.get(queue_url, headers=operator, params={
        "after_id": files[-1]["id"],
    })).raise_for_status().json()["documents"]
    assert len(remaining) == 1
    broken_url = f"{queue_url}/documents/{remaining[0]['id']}"
    assert (await client.post(broken_url + "/recognize", headers=operator)).status_code == 422
    assert (await client.get(broken_url, headers=operator)).raise_for_status().content == broken
    print(f"PASS {postgres or 'SQLite'}: 300 uploads, 40 duplicates, 12 concurrent requests, "
          f"261 originals across two queue pages, audit, two-page PDF OCR (2 rows, 648 RUB), "
          f"busy OCR response, unreadable image preserved. "
          f"Upload phase {upload_time:.2f}s, OCR {ocr_time:.2f}s.")


async def run():
    postgres = os.environ.get("DASHBAR_QA_POSTGRES_DSN")
    if postgres:
        with psycopg.connect(postgres) as db:
            if db.execute("SELECT to_regclass('documents')").fetchone()[0] is not None:
                raise RuntimeError("The stress test requires an empty PostgreSQL database")
    fixture = io.BytesIO()
    with RussianInvoiceTest().sample() as first, first.copy() as second:
        # The second source page contains the second row and the printed document total.
        ImageDraw.Draw(first).rectangle((0, 600, 1600, 800), fill="white")
        ImageDraw.Draw(second).rectangle((0, 480, 1600, 550), fill="white")
        first.save(fixture, format="PDF", resolution=150, save_all=True, append_images=[second])
    with tempfile.TemporaryDirectory() as tmp:
        key = Fernet.generate_key().decode()
        config = {**os.environ, "BM_ENCRYPTION_KEY": key, "BM_DB": str(Path(tmp) / "queue.sqlite3"),
                  "BM_OPERATOR_TOKEN": Fernet.generate_key().decode(),
                  "BM_PUSH_TOKEN": Fernet.generate_key().decode(), "BM_POSTGRES_DSN": postgres or ""}
        config = {name: value for name, value in config.items()
                  if not name.startswith(("BM_AI_", "BM_INVOICE_", "BM_DRIVE_", "BM_TELEGRAM_"))
                  and "proxy" not in name.lower()}
        with patch.dict(os.environ, config, clear=True), socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        if serving.done():
                            await serving
                            raise RuntimeError("Test server did not start")
                        await asyncio.sleep(.02)
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=135,
                                             trust_env=False) as client:
                    await exercise(client, fixture.getvalue(), "PostgreSQL" if postgres else None)
            finally:
                server.should_exit = True
                await serving
            if postgres:
                verify_migration(tmp, app.state.store)


if __name__ == "__main__":
    asyncio.run(run())
