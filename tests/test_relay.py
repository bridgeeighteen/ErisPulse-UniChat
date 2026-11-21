import unittest
from contextlib import contextmanager

from EPUniChat.groups import GroupStore
from EPUniChat.identity import IdentityResolver
from EPUniChat.relay import Relay
from EPUniChat.transport import Delivery, EditResult, RecallResult


class FakeStorage:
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


class FakeLogger:
    def get_child(self, name):
        return self

    def error(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def debug(self, *args, **kwargs):
        pass


class FakeSdk:
    def __init__(self):
        self.storage = FakeStorage()
        self.logger = FakeLogger()


class FakeEvent(dict):
    def get_platform(self):
        return self.get("platform", "")

    def get_user_id(self):
        return self.get("user_id", "")

    def get_detail_type(self):
        return self.get("detail_type", "")

    def get_user_nickname(self):
        return self.get("user_nickname", "")

    def get_self_account_id(self):
        return self.get("self_account_id", "")

    def get_self_user_id(self):
        return self.get("self_user_id", "")

    def get_target_id(self):
        for key in ("group_id", "channel_id", "guild_id", "thread_id", "user_id"):
            if self.get(key):
                return str(self[key])
        return ""

    def get_message(self):
        return self.get("message", [])

    def get_alt_message(self):
        return self.get("alt_message", "")

    def get_text(self):
        return self.get("alt_message", "")

    def get_id(self):
        return self.get("id", "")

    def get_raw_type(self):
        return self.get("raw_type", "")


class FakeTransport:
    def __init__(self):
        self.sent = []
        self.recalled = []
        self.edited = []
        self.counter = 0

    async def send(self, target, segments, fallback):
        self.counter += 1
        self.sent.append((target, segments, fallback))
        return Delivery(
            target.platform,
            target.detail_type,
            target.target_id,
            target.account_id,
            f"m{self.counter}",
        )

    async def recall(self, delivery):
        self.recalled.append(delivery)
        return RecallResult(True)

    async def edit(self, delivery, text):
        self.edited.append((delivery, text))
        return EditResult(False, None)


def endpoint(session, target, account="bot1"):
    return {
        "session": session,
        "session_keys": [session],
        "platform": "qq",
        "display_platform": "qq",
        "detail_type": "group",
        "receive_type": "group",
        "target_id": target,
        "account_id": account,
        "label": f"qq:{target}",
    }


class RelayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sdk = FakeSdk()
        self.store = GroupStore(self.sdk)
        self.group, _ = self.store.create(
            "g", endpoint("qq:1", "1", "bot1"), {"key": "qq:u1"}
        )
        self.store.join(
            self.group["gid"], endpoint("qq:2", "2", "bot2"), {"key": "qq:u2"}, False
        )
        self.cfg = {
            "enabled": True,
            "rate_limit": 30,
            "prefix_template": "",
            "forward_segments": ["text", "image"],
            "drop_mentions": True,
            "max_text_len": 2000,
            "use_unibind": False,
        }
        self.transport = FakeTransport()
        self.relay = Relay(
            self.sdk,
            FakeLogger(),
            lambda: self.cfg,
            IdentityResolver(manage_cleanup=False),
            self.transport,
        )

    def message(self, **overrides):
        data = {
            "platform": "qq",
            "detail_type": "group",
            "group_id": "1",
            "user_id": "u1",
            "message_id": "src-1",
            "message": [{"type": "text", "data": {"text": "hello"}}],
            "alt_message": "hello",
        }
        data.update(overrides)
        return FakeEvent(**data)

    async def test_text_message_is_forwarded(self):
        result = await self.relay.process(self.message(), self.store)
        self.assertTrue(result)
        self.assertEqual(len(self.transport.sent), 1)
        target, _segments, _fallback = self.transport.sent[0]
        self.assertEqual(target.target_id, "2")
        self.assertEqual(target.account_id, "bot2")

    async def test_whitelist_does_not_fall_back_to_alt_text(self):
        self.cfg["forward_segments"] = ["image"]
        result = await self.relay.process(self.message(), self.store)
        self.assertFalse(result)
        self.assertEqual(self.transport.sent, [])

    async def test_mention_only_does_not_fall_back_to_alt_text(self):
        event = self.message(
            message=[{"type": "mention", "data": {"user_id": "bot"}}],
            alt_message="@bot",
        )
        result = await self.relay.process(event, self.store)
        self.assertFalse(result)
        self.assertEqual(self.transport.sent, [])

    async def test_recall_notice_matches_stable_session_key(self):
        await self.relay.process(self.message(), self.store)
        notice = FakeEvent(
            platform="qq",
            detail_type="group_message_delete",
            group_id="1",
            message_id="src-1",
        )
        await self.relay.sync_recall(notice, self.store)
        self.assertEqual(len(self.transport.recalled), 1)
        self.assertEqual(self.transport.recalled[0].target_id, "2")

    async def test_disabled_group_skips_recall(self):
        await self.relay.process(self.message(), self.store)
        self.store.toggle(self.group["gid"], False)
        notice = FakeEvent(
            platform="qq",
            detail_type="group_message_delete",
            group_id="1",
            message_id="src-1",
        )
        await self.relay.sync_recall(notice, self.store)
        self.assertEqual(self.transport.recalled, [])


if __name__ == "__main__":
    unittest.main()
