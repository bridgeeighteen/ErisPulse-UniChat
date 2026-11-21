import unittest

from EPUniChat.session import conversation_of, endpoint_keys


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

    def get_target_id(self):
        for key in ("group_id", "channel_id", "guild_id", "thread_id", "user_id"):
            if self.get(key):
                return str(self[key])
        return ""


class ConversationTests(unittest.TestCase):
    def test_message_and_delete_notice_share_stable_key(self):
        message = FakeEvent(
            platform="discord",
            detail_type="channel",
            group_id="123",
            user_id="u1",
            self_account_id="bot1",
        )
        notice = FakeEvent(
            platform="discord",
            detail_type="group_message_delete",
            group_id="123",
            user_id="u1",
        )

        a = conversation_of(message)
        b = conversation_of(notice)

        self.assertEqual(a.stable_key, "discord:123")
        self.assertEqual(b.stable_key, "discord:123")
        self.assertIn(a.stable_key, b.session_keys)
        self.assertEqual(a.account_id, "bot1")

    def test_thread_prefers_thread_id(self):
        event = FakeEvent(
            platform="matrix",
            detail_type="thread",
            group_id="room",
            thread_id="thread-9",
            user_id="u1",
        )
        conv = conversation_of(event)
        self.assertEqual(conv.target_id, "thread-9")
        self.assertEqual(conv.send_type, "thread")

    def test_unibind_original_platform_is_used_for_routing(self):
        event = FakeEvent(
            platform="yunhu",
            detail_type="group",
            group_id="g1",
            user_id="display-user",
            user_nickname="统一昵称",
            unibind_original={"platform": "telegram", "user_id": "tg-user"},
        )
        conv = conversation_of(event)
        self.assertEqual(conv.source_platform, "telegram")
        self.assertEqual(conv.display_platform, "yunhu")
        self.assertEqual(conv.source_user_id, "tg-user")
        self.assertEqual(conv.stable_key, "telegram:g1")

    def test_endpoint_keys_legacy_fallback(self):
        endpoint = {
            "platform": "qq",
            "detail_type": "group",
            "target_id": "42",
            "session": "qq:group:42",
        }
        self.assertIn("qq:42", endpoint_keys(endpoint))
        self.assertIn("qq:group:42", endpoint_keys(endpoint))


if __name__ == "__main__":
    unittest.main()
