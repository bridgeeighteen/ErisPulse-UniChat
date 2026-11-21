import unittest

from EPUniChat.auth import authorize


class FakeRequest:
    def __init__(self, authorization="", query=None):
        self.headers = {"Authorization": authorization}
        self.query_params = query or {}

    async def json(self):
        return {}


class FakeDashboard:
    def __init__(self, role="admin"):
        self.role = role

    def _resolve_access(self, token):
        if token == "dashboard-token":
            return True, self.role, "primary", []
        return False, "", "", []


class FakeSdk:
    def __init__(self, dashboard=None):
        if dashboard is not None:
            self.Dashboard = dashboard


class FakeHost:
    def __init__(self, token="", dashboard=None):
        self.sdk = FakeSdk(dashboard)
        self._token = token

    def _cfg(self):
        return {"dashboard_token": self._token}


class AuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_strict_bearer(self):
        host = FakeHost()
        self.assertFalse(await authorize(host, FakeRequest("Basic abc")))
        self.assertFalse(await authorize(host, FakeRequest("Bearer")))
        self.assertTrue(await authorize(host, FakeRequest("Bearer abc")))

    async def test_configured_token(self):
        host = FakeHost("secret")
        self.assertTrue(await authorize(host, FakeRequest("Bearer secret")))
        self.assertFalse(await authorize(host, FakeRequest("Bearer wrong")))

    async def test_dashboard_admin_can_write(self):
        host = FakeHost(dashboard=FakeDashboard("admin"))
        self.assertTrue(
            await authorize(host, FakeRequest("Bearer dashboard-token"), True)
        )

    async def test_dashboard_viewer_cannot_write(self):
        host = FakeHost(dashboard=FakeDashboard("viewer"))
        request = FakeRequest("Bearer dashboard-token")
        self.assertTrue(await authorize(host, request, False))
        self.assertFalse(await authorize(host, request, True))

    async def test_missing_token_rejected(self):
        self.assertFalse(await authorize(FakeHost(), FakeRequest()))

    async def test_query_token_is_not_accepted(self):
        host = FakeHost()
        request = FakeRequest("", query={"token": "abc"})
        self.assertFalse(await authorize(host, request))

    async def test_invalid_dashboard_token_is_rejected_even_for_read(self):
        host = FakeHost(dashboard=FakeDashboard("admin"))
        self.assertFalse(await authorize(host, FakeRequest("Bearer wrong"), False))


if __name__ == "__main__":
    unittest.main()
