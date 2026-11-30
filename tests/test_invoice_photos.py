import io
import os
import secrets
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from PIL import Image

from app import app


def page(color):
    with io.BytesIO() as buffer:
        Image.new("RGB", (100, 80), color).save(buffer, "PNG")
        return buffer.getvalue()


class InvoicePhotosTest(unittest.TestCase):
    def test_image_group_is_one_ordered_document_and_deduplicated(self):
        first, second = page("red"), page("blue")
        with tempfile.TemporaryDirectory() as directory:
            token = secrets.token_urlsafe(32)
            settings = {"BM_DB": str(Path(directory) / "queue.db"),
                        "BM_ENCRYPTION_KEY": Fernet.generate_key().decode(),
                        "BM_OPERATOR_TOKEN": token, "BM_PUSH_TOKEN": "",
                        "BM_DRIVE_FOLDER_LOCK": "venue12345"}
            settings.update({key: "" for key in os.environ if key.lower() in {"http_proxy", "https_proxy", "all_proxy"}})
            with patch.dict(os.environ, settings), TestClient(app) as client:
                headers = {"Authorization": f"Bearer {token}"}
                url = f"/api/intake/photos?sizes={len(first)},{len(second)}"
                self.assertEqual(client.post(url, content=first + second).status_code, 401)
                self.assertEqual(client.post(url, content=first, headers=headers).status_code, 422)
                self.assertEqual(client.post(url, content=first + second, headers=headers).json(),
                                 {"accepted": True})
                self.assertEqual(client.post(url, content=first + second, headers=headers).json(),
                                 {"accepted": False})
                self.assertEqual(client.put("/api/intake/drive", headers=headers, json={
                    "link": "https://drive.google.com/drive/folders/another123",
                }).status_code, 422)
                queued = client.get("/api/intake", headers=headers).json()["documents"]
                self.assertEqual(len(queued), 1)
                self.assertEqual(queued[0]["source"], "photos")
                item_url = f"/api/intake/documents/{queued[0]['id']}"
                pdf = Path(directory) / "pages.pdf"
                pdf.write_bytes(client.get(item_url, headers=headers).content)
                prefix = Path(directory) / "rendered"
                subprocess.run(["pdftoppm", "-scale-to", "70", "-png", str(pdf), str(prefix)], check=True)
                for n, channel in [(1, 0), (2, 2)]:
                    with Image.open(Path(directory) / f"rendered-{n}.png") as image:
                        pixel = image.getpixel((30, 30))
                        self.assertGreater(pixel[channel], 230)
                        self.assertTrue(all(value < 30 for i, value in enumerate(pixel) if i != channel))
