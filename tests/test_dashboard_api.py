import time
import unittest
from contextlib import contextmanager

from EPUniChat import dashboard
from EPUniChat.groups import GroupStore


class Storage:
    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value
        return True

    def delete(self, key):
        self.data.pop(key, None)
        return True

    @contextmanager
    def transaction(self):
        yield


class Logger:
    def get_child(self, name):
        return self

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass

    def debug(self, *args, **kwargs):
        pass


class Sdk:
    def __init__(self):
        self.storage = Storage()
        self.logger = Logger()


class Relay:
    def __init__(self):
        self.stats = {
            "received": 0,
            "forwarded": 0,
            "failed": 0,
            "dropped": 0,
            "recall": 0,
            "edit": 0,
        }
        self.msgmap = type("MsgMap", (), {"size": 0})()

    def forget_group(self, gid):
        pass


class Host:
    def __init__(self):
        self.sdk = Sdk()
        self.store = GroupStore(self.sdk)
        self.relay = Relay()
        self.started_at = time.time()

    def _cfg(self):
        return {"dashboard_token": "secret"}


class Request:
    def __init__(self, body=None, token="secret"):
        self.headers = {"Authorization": f"Bearer {token}"}
        self.query_params = {}
        self._body = body or {}

    async def json(self):
        return self._body


class DashboardApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_global_requires_bool(self):
        host = Host()
        result = await dashboard.api_global(host, Request({"enabled": "false"}))
        self.assertEqual(result[1], 400)

    async def test_global_accepts_bool(self):
        host = Host()
        result = await dashboard.api_global(host, Request({"enabled": False}))
        self.assertTrue(result["ok"])
        self.assertFalse(host.store.global_enabled())

    async def test_toggle_requires_bool_and_existing_group(self):
        host = Host()
        result = await dashboard.api_toggle(
            host, Request({"gid": "missing", "enabled": True})
        )
        self.assertEqual(result[1], 404)
        result = await dashboard.api_toggle(
            host, Request({"gid": "missing", "enabled": "true"})
        )
        self.assertEqual(result[1], 400)

    async def test_approve_missing_group_is_404(self):
        host = Host()
        result = await dashboard.api_approve(host, Request({"gid": "missing", "index": 1}))
        self.assertEqual(result[1], 404)


if __name__ == "__main__":
    unittest.main()
