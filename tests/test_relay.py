import copy
import unittest
from contextlib import contextmanager

from UniChat.groups import GroupStore
from UniChat.identity import Identity, IdentityResolver
from UniChat.relay import EventKind, Relay
from UniChat.session import Conversation, conversation_of
from UniChat.transport import Delivery, EditResult, RecallResult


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
        snapshot = copy.deepcopy(self.data)
        try:
            yield
        except Exception:
            self.data = snapshot
            raise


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


def conversation(platform="qq", target="1", account="bot1", user_id="u1"):
    return Conversation(
        source_platform=platform,
        display_platform=platform,
        receive_type="group",
        send_type="group",
        target_id=str(target),
        account_id=account,
        source_user_id=user_id,
        display_user_id=user_id,
        nickname=user_id,
        detail_type="group",
    )


def identity(uid=""):
    return Identity(uid=uid, nickname=uid or "user")


class RelayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sdk = FakeSdk()
        self.store = GroupStore(self.sdk)
        outcome = self.store.create(
            "g", conversation("qq", "1", "bot1"), identity("qq:u1")
        )
        self.assertEqual(outcome.status, "created", outcome.detail)
        self.group = outcome.group
        joined = self.store.join(
            self.group.gid,
            conversation("qq", "2", "bot2", "u2"),
            identity("qq:u2"),
            False,
        )
        self.assertEqual(joined.status, "active", joined.detail)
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
        self.store.toggle(self.group.gid, False)
        notice = FakeEvent(
            platform="qq",
            detail_type="group_message_delete",
            group_id="1",
            message_id="src-1",
        )
        await self.relay.sync_recall(notice, self.store)
        self.assertEqual(self.transport.recalled, [])

    def test_classify_recall_and_edit_notices(self):
        recall = FakeEvent(
            platform="qq",
            detail_type="group_message_delete",
            group_id="1",
            message_id="src-1",
        )
        self.assertIs(Relay.classify(recall), EventKind.RECALL)

        edit = FakeEvent(
            platform="matrix",
            detail_type="room_message",
            group_id="room",
            message_id="src-1",
            matrix_edit=True,
        )
        self.assertIs(Relay.classify(edit), EventKind.EDIT)

        generic_edit = FakeEvent(
            platform="qq",
            detail_type="group_message_edit",
            group_id="1",
            message_id="src-1",
        )
        self.assertIs(Relay.classify(generic_edit), EventKind.EDIT)

        message = self.message()
        self.assertIs(Relay.classify(message), EventKind.MESSAGE)

    async def test_matrix_edit_notice_reaches_sync_edit(self):
        await self.relay.process(self.message(), self.store)
        notice = FakeEvent(
            platform="qq",
            detail_type="message_metadata",
            group_id="1",
            message_id="src-1",
            alt_message="edited",
            matrix_edit=True,
        )
        self.assertIs(Relay.classify(notice), EventKind.EDIT)
        result = await self.relay.process(notice, self.store)
        self.assertFalse(result)
        self.assertEqual(len(self.transport.edited), 1)
        self.assertEqual(self.transport.edited[0][1], "edited")

    async def test_msgmap_does_not_mix_source_platforms(self):
        solo = self.store.create(
            "solo", conversation("qq", "10", "bot1", "u10"), identity("qq:u10")
        )
        self.assertEqual(solo.status, "created", solo.detail)
        joined = self.store.join(
            solo.group.gid,
            conversation("telegram", "T10", "tgbot", "tg-u10"),
            identity("tg:u10"),
            False,
        )
        self.assertEqual(joined.status, "active", joined.detail)

        qq_message = self.message(group_id="10", user_id="u10", message_id="same")
        tg_message = self.message(
            platform="telegram",
            group_id="T10",
            user_id="tg-u10",
            message_id="same",
        )
        self.assertTrue(await self.relay.process(qq_message, self.store))
        self.assertTrue(await self.relay.process(tg_message, self.store))
        self.assertEqual(len(self.transport.sent), 2)

        recall = FakeEvent(
            platform="qq",
            detail_type="group_message_delete",
            group_id="10",
            message_id="same",
        )
        await self.relay.sync_recall(recall, self.store)

        self.assertEqual(len(self.transport.recalled), 1)
        self.assertEqual(self.transport.recalled[0].platform, "telegram")

    async def test_yunhu_raw_recall_syncs_to_matrix(self):
        solo = self.store.create(
            "yh", conversation("yunhu", "100", "bot-y"), identity("yunhu:u1")
        )
        self.assertEqual(solo.status, "created", solo.detail)
        joined = self.store.join(
            solo.group.gid,
            conversation("matrix", "!room:example.org", "bot-m", "u2"),
            identity("matrix:u2"),
            False,
        )
        self.assertEqual(joined.status, "active", joined.detail)

        message = self.message(
            platform="yunhu",
            group_id="100",
            user_id="u1",
            message_id="src-y",
        )
        self.assertTrue(await self.relay.process(message, self.store))

        recall = FakeEvent(
            platform="yunhu",
            detail_type="yunhu.unrecognized_event",
            yunhu_raw_type="message.delete",
            yunhu_raw={
                "header": {"eventType": "message.delete"},
                "event": {
                    "chat": {"chatId": "100", "chatType": "group"},
                    "message": {"msgId": "src-y"},
                    "sender": {"senderId": "u1"},
                },
            },
        )
        self.assertIs(Relay.classify(recall), EventKind.RECALL)
        await self.relay.sync_recall(recall, self.store)
        self.assertEqual(len(self.transport.recalled), 1)
        self.assertEqual(self.transport.recalled[0].platform, "matrix")
        self.assertEqual(self.transport.recalled[0].message_id, "m1")

    async def test_image_segment_is_normalized_and_fallback_has_no_link(self):
        event = self.message(
            message=[
                {
                    "type": "image",
                    "data": {
                        "file_id": "https://cdn.example/a.png",
                        "url": "https://cdn.example/a.png",
                        "file_name": "a.png",
                    },
                }
            ]
        )
        self.assertTrue(await self.relay.process(event, self.store))
        segments = self.transport.sent[0][1]
        image = [seg for seg in segments if seg["type"] == "image"][0]
        self.assertEqual(image["data"]["file"], "https://cdn.example/a.png")
        self.assertEqual(image["data"]["filename"], "a.png")

        fallback = Relay._fallback_text(
            [
                {
                    "type": "image",
                    "data": {
                        "url": "https://cdn.example/a.png",
                        "file_name": "a.png",
                    },
                }
            ]
        )
        self.assertNotIn("https://", fallback)
        self.assertIn("图片", fallback)

    async def test_recall_event_with_raw_group_chat_id_matches_session(self):
        recall = FakeEvent(
            platform="yunhu",
            detail_type="message_delete",
            user_id="sender-1",
            message_id="src-1",
            yunhu_raw_type="recall_msg",
            yunhu_raw={
                "data": {
                    "msg": {
                        "chat_id": "1",
                        "chat_type": "2",
                        "sender": {"chat_id": "sender-1"},
                    }
                }
            },
        )
        conv = conversation_of(recall)
        self.assertEqual(conv.target_id, "1")
        self.assertEqual(conv.stable_key, "yunhu:1")

    async def test_recall_forwarded_message_from_target_syncs_back_to_source(self):
        solo = self.store.create(
            "rev", conversation("matrix", "!room:example.org", "bot-m", "u-m"),
            identity("matrix:u-m"),
        )
        self.assertEqual(solo.status, "created", solo.detail)
        joined = self.store.join(
            solo.group.gid,
            conversation("yunhu", "200", "bot-y", "u-y"),
            identity("yunhu:u-y"),
            False,
        )
        self.assertEqual(joined.status, "active", joined.detail)
        source = self.message(
            platform="matrix",
            detail_type="group",
            group_id="!room:example.org",
            user_id="u-m",
            message_id="$src-m",
        )
        self.assertTrue(await self.relay.process(source, self.store))
        forwarded = self.transport.sent[0]
        self.assertEqual(forwarded[0].platform, "yunhu")
        # FakeTransport assigns m1; find actual delivery id from msgmap
        origin_delivery_id = "m1"
        recall = FakeEvent(
            platform="yunhu",
            detail_type="message_delete",
            group_id="200",
            message_id=origin_delivery_id,
        )
        await self.relay.sync_recall(recall, self.store)
        self.assertTrue(
            any(
                d.platform == "matrix"
                and d.target_id == "!room:example.org"
                and d.message_id == "$src-m"
                for d in self.transport.recalled
            )
        )

    async def test_yunhu_edit_text_is_extracted_from_raw_payload(self):
        await self.relay.process(self.message(), self.store)
        edit = FakeEvent(
            platform="qq",
            detail_type="message_edit",
            group_id="1",
            user_id="u1",
            message_id="src-1",
            yunhu_raw={
                "data": {
                    "msg": {
                        "msg_id": "src-1",
                        "content": {"text": "编辑后的内容"},
                    }
                }
            },
        )
        self.assertIs(Relay.classify(edit), EventKind.EDIT)
        await self.relay.process(edit, self.store)
        self.assertEqual(len(self.transport.edited), 1)
        self.assertEqual(self.transport.edited[0][1], "编辑后的内容")

    async def test_yunhu_delete_time_message_is_treated_as_recall(self):
        await self.relay.process(self.message(), self.store)
        recall = FakeEvent(
            platform="qq",
            detail_type="group",
            group_id="1",
            user_id="u1",
            message_id="src-1",
            yunhu_raw={
                "data": {
                    "msg": {
                        "msg_id": "src-1",
                        "delete_time": 1760000000000,
                    }
                }
            },
        )
        self.assertIs(Relay.classify(recall), EventKind.RECALL)
        await self.relay.process(recall, self.store)
        self.assertEqual(len(self.transport.recalled), 1)

    async def test_edit_forwarded_message_from_target_syncs_back_to_source(self):
        solo = self.store.create(
            "rev-edit", conversation("matrix", "!room:example.org", "bot-m", "u-m"),
            identity("matrix:u-m"),
        )
        self.assertEqual(solo.status, "created", solo.detail)
        joined = self.store.join(
            solo.group.gid,
            conversation("yunhu", "201", "bot-y", "u-y"),
            identity("yunhu:u-y"),
            False,
        )
        self.assertEqual(joined.status, "active", joined.detail)
        source = self.message(
            platform="matrix",
            detail_type="group",
            group_id="!room:example.org",
            user_id="u-m",
            message_id="$src-m2",
        )
        self.assertTrue(await self.relay.process(source, self.store))
        edit = FakeEvent(
            platform="yunhu",
            detail_type="message_edit",
            group_id="201",
            message_id="m1",
            yunhu_raw={"data": {"msg": {"content": {"text": "new"}}}},
        )
        await self.relay.sync_edit(edit, self.store)
        self.assertTrue(
            any(
                d.platform == "matrix"
                and d.target_id == "!room:example.org"
                and d.message_id == "$src-m2"
                for d, _text in self.transport.edited
            )
        )

    async def test_yunhu_user_push_message_recall_payload_syncs(self):
        solo = self.store.create(
            "yh-user", conversation("yunhu_user", "300", "bot-yu", "u-y"),
            identity("yunhu_user:u-y"),
        )
        self.assertEqual(solo.status, "created", solo.detail)
        joined = self.store.join(
            solo.group.gid,
            conversation("matrix", "!room:example.org", "bot-m", "u-m"),
            identity("matrix:u-m"),
            False,
        )
        self.assertEqual(joined.status, "active", joined.detail)
        message = self.message(
            platform="yunhu_user",
            group_id="300",
            user_id="u-y",
            message_id="src-yu",
        )
        self.assertTrue(await self.relay.process(message, self.store))

        recall = FakeEvent(
            platform="yunhu_user",
            detail_type="private",
            user_id="sender-yu",
            message_id="src-yu",
            yunhu_user_raw={
                "info": {"cmd": "push_message"},
                "data": {
                    "msg": {
                        "msg_id": "src-yu",
                        "chat_id": "300",
                        "sender": {"chat_id": "sender-yu"},
                        "delete_time": 1760000000000,
                    }
                },
            },
        )
        self.assertIs(Relay.classify(recall), EventKind.RECALL)
        await self.relay.sync_recall(recall, self.store)
        self.assertEqual(len(self.transport.recalled), 1)
        self.assertEqual(self.transport.recalled[0].platform, "matrix")

    async def test_yunhu_user_edit_notice_with_only_raw_content(self):
        solo = self.store.create(
            "yh-user-edit", conversation("yunhu_user", "301", "bot-yu", "u-y"),
            identity("yunhu_user:u-y"),
        )
        self.assertEqual(solo.status, "created", solo.detail)
        joined = self.store.join(
            solo.group.gid,
            conversation("matrix", "!room:example.org", "bot-m", "u-m"),
            identity("matrix:u-m"),
            False,
        )
        self.assertEqual(joined.status, "active", joined.detail)
        message = self.message(
            platform="yunhu_user",
            group_id="301",
            user_id="u-y",
            message_id="src-yue",
        )
        self.assertTrue(await self.relay.process(message, self.store))

        edit = FakeEvent(
            platform="yunhu_user",
            detail_type="message_edit",
            message_id="src-yue",
            yunhu_user_raw={
                "info": {"cmd": "edit_message"},
                "data": {
                    "msg": {
                        "msg_id": "src-yue",
                        "chat_id": "301",
                        "content_type": 1,
                        "content": {"text": "云湖编辑后的内容"},
                        "edit_time": 1760000000000,
                    }
                },
            },
        )
        self.assertIs(Relay.classify(edit), EventKind.EDIT)
        await self.relay.sync_edit(edit, self.store)
        self.assertEqual(len(self.transport.edited), 1)
        self.assertEqual(self.transport.edited[0][1], "云湖编辑后的内容")


if __name__ == "__main__":
    unittest.main()
