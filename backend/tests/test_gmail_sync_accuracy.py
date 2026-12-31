"""Exercise the actual sync endpoint against an in-memory Gmail API fake."""
import base64
import importlib
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def load_server():
    # Sync does not use MongoDB. Avoid requiring a running DB or initializing
    # a real client during module import, even in a configured environment.
    motor = types.ModuleType("motor")
    motor_asyncio = types.ModuleType("motor.motor_asyncio")
    motor_asyncio.AsyncIOMotorClient = MagicMock()
    with patch.dict(sys.modules, {"motor": motor, "motor.motor_asyncio": motor_asyncio, "mongomock": None}), patch.dict(os.environ, {"MONGO_URL": "mongodb://localhost:27017", "DB_NAME": "test_orders"}):
        return importlib.import_module("server")


def response(data, status=200):
    value = MagicMock()
    value.status_code = status
    value.json.return_value = data
    value.raise_for_status.return_value = None
    return value


def message(subject, body, sender="orders@myntra.com"):
    return {
        "internalDate": "1762603200000",
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "Subject", "value": subject}, {"name": "From", "value": sender}],
            "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()},
        },
    }


class GmailSyncAccuracyTests(unittest.IsolatedAsyncioTestCase):
    async def test_sync_filters_and_reconciles_without_ai(self):
        server = load_server()
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.get = AsyncMock(side_effect=[
            response({"messages": [{"id": "confirmation"}, {"id": "ship"}, {"id": "promo"}], "nextPageToken": "next"}),
            response({"messages": [{"id": "bad"}]}),
            response(message("Order confirmed", "Order ID: MY12345\nProduct: Shirt\nPrice: ₹799")),
            response(message("Your item has been shipped", "Order ID: MY12345\nProduct: Shirt")),
            response(message("Sale on your next order", "Save ₹200")),
            RuntimeError("temporary failure"),
        ])
        with patch.object(server.httpx, "AsyncClient", return_value=client), patch.object(server, "_gemini_parse_text", new_callable=AsyncMock) as ai, patch.object(server.asyncio, "sleep", new_callable=AsyncMock):
            result = await server.gmail_sync(server.GmailSyncRequest(access_token="test-token", max_messages=4))
        ai.assert_not_awaited()
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["price"], 799)
        self.assertEqual(result["items"][0]["status"], "Shipped")
        self.assertEqual(result["scanned_messages"], 4)
        self.assertEqual(result["skipped_messages"], 1)
        self.assertEqual(result["failed_message_ids"], ["bad"])
        self.assertFalse(result["truncated"])
        self.assertEqual(client.get.await_args_list[1].kwargs["params"]["pageToken"], "next")
        self.assertIn("from:@savana.com", client.get.await_args_list[0].kwargs["params"]["q"])

    async def test_sync_returns_continuation_not_fake_orders(self):
        server = load_server()
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.get = AsyncMock(side_effect=[
            response({"messages": [{"id": "promo"}], "nextPageToken": "page-2"}),
            response(message("Sale on your next order", "Save ₹200")),
        ])
        with patch.object(server.httpx, "AsyncClient", return_value=client), patch.object(server.asyncio, "sleep", new_callable=AsyncMock):
            result = await server.gmail_sync(server.GmailSyncRequest(access_token="test-token", max_messages=1))
        self.assertEqual(result["items"], [])
        self.assertEqual(result["next_page_token"], "page-2")
        self.assertTrue(result["truncated"])


if __name__ == "__main__":
    unittest.main()
