import unittest

from EPUniChat.identity import IdentityResolver, default_resolver


class FakeUniBind:
    def __init__(self):
        self.calls = 0

    def resolve(self, platform, user_id):
        self.calls += 1
        if (platform, user_id) == ("qq", "u1"):
            return "aid-1"
        return None

    def get_user(self, aid):
        return {"aid": aid, "name": "Alice"}


class FakeSdk:
    def __init__(self):
        self.UniBind = FakeUniBind()


class IdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sdk = FakeSdk()
        self.resolver = IdentityResolver(manage_cleanup=False)

    async def test_unibind_resolve_then_get_user(self):
        info = await self.resolver.resolve(self.sdk, "qq", "u1", "平台昵称", True)
        self.assertEqual(info.uid, "aid-1")
        self.assertEqual(info.nickname, "Alice")

    async def test_fallback_nickname_when_unbound(self):
        info = await self.resolver.resolve(self.sdk, "qq", "unknown", "平台昵称", True)
        self.assertEqual(info.uid, "")
        self.assertEqual(info.nickname, "平台昵称")

    async def test_custom_resolver_has_priority(self):
        async def resolver(platform, user_id):
            return {"uid": "custom", "nickname": "Custom"}

        self.resolver.register(resolver)
        info = await self.resolver.resolve(self.sdk, "qq", "u1", "平台昵称", True)
        self.assertEqual(info.uid, "custom")
        self.assertEqual(info.nickname, "Custom")

    async def test_cache_hits_until_cleared(self):
        await self.resolver.resolve(self.sdk, "qq", "u1", "", True)
        first_calls = self.sdk.UniBind.calls
        await self.resolver.resolve(self.sdk, "qq", "u1", "", True)
        self.assertEqual(self.sdk.UniBind.calls, first_calls)
        self.resolver.clear_cache()
        await self.resolver.resolve(self.sdk, "qq", "u1", "", True)
        self.assertGreater(self.sdk.UniBind.calls, first_calls)


class DefaultResolverCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        default_resolver.clear()

    async def test_module_level_resolver_is_shared(self):
        default_resolver.register(lambda platform, user_id: {"uid": "global"})
        info = await default_resolver.resolve(
            FakeSdk(), "qq", "u9", "nick", True
        )
        self.assertEqual(info.uid, "global")


if __name__ == "__main__":
    unittest.main()
