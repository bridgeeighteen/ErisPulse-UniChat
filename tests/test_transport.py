import unittest

from UniChat.groups import Endpoint
from UniChat.transport import Delivery, Target, Transport


class FakeSendBase:
    def __init__(self, adapter, account="", target_type="", target_id=""):
        self.adapter = adapter
        self.account = account
        self.target_type = target_type
        self.target_id = target_id

    def Using(self, account):
        return self.__class__(
            self.adapter, str(account), self.target_type, self.target_id
        )

    def To(self, target_type, target_id):
        return self.__class__(
            self.adapter, self.account, target_type, target_id
        )

    async def Raw_ob12(self, segments):
        self.adapter.events.append(("raw", self.account, self.target_id, segments))
        return self.adapter.result

    async def Text(self, text):
        self.adapter.events.append(("text", self.account, self.target_id, text))
        return self.adapter.text_result


class FakeSend(FakeSendBase):
    async def Recall(self, message_id):
        self.adapter.events.append(("recall", message_id))
        return self.adapter.result

    async def Edit(self, message_id, text):
        self.adapter.events.append(("edit", message_id, text))
        return self.adapter.result


class FakeSendNoActions(FakeSendBase):
    pass


class FakeAdapter:
    def __init__(self, with_actions=True):
        self.events = []
        self.result = {"status": "ok", "retcode": 0, "message_id": "m1"}
        self.text_result = {"status": "ok", "retcode": 0, "message_id": "m2"}
        send_cls = FakeSend if with_actions else FakeSendNoActions
        self.Send = send_cls(self)


class FakeAdapters:
    def __init__(self, adapter=None):
        self.adapter = adapter

    def get(self, platform):
        return self.adapter


class FakeSdk:
    def __init__(self, adapter=None):
        self.adapter = FakeAdapters(adapter)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def test_target_from_endpoint_record(self):
        endpoint = Endpoint.from_dict(
            {
                "platform": "qq",
                "detail_type": "group",
                "target_id": "42",
                "account_id": "bot2",
            }
        )
        target = Target.from_endpoint(endpoint)
        self.assertEqual(target.platform, "qq")
        self.assertEqual(target.detail_type, "group")
        self.assertEqual(target.target_id, "42")
        self.assertEqual(target.account_id, "bot2")

    async def test_send_uses_target_account(self):
        adapter = FakeAdapter()
        transport = Transport(FakeSdk(adapter))
        target = Target("qq", "group", "42", "bot2")
        delivery = await transport.send(
            target, [{"type": "text", "data": {"text": "hi"}}], "hi"
        )
        self.assertIsNotNone(delivery)
        self.assertEqual(delivery.account_id, "bot2")
        self.assertEqual(adapter.events[0][1], "bot2")

    async def test_missing_adapter_returns_none(self):
        transport = Transport(FakeSdk(None))
        delivery = await transport.send(
            Target("missing", "group", "42"),
            [{"type": "text", "data": {"text": "hi"}}],
            "hi",
        )
        self.assertIsNone(delivery)

    async def test_raw_failure_falls_back_to_text(self):
        adapter = FakeAdapter()
        adapter.result = {"status": "failed", "retcode": 500}
        transport = Transport(FakeSdk(adapter))
        delivery = await transport.send(
            Target("qq", "group", "42"),
            [{"type": "text", "data": {"text": "hi"}}],
            "fallback",
        )
        self.assertIsNotNone(delivery)
        self.assertTrue(any(event[0] == "text" for event in adapter.events))

    async def test_recall_without_recall_sends_notice(self):
        adapter = FakeAdapter(with_actions=False)
        transport = Transport(FakeSdk(adapter))
        delivery = Delivery("qq", "group", "42", "bot1", "m1")
        result = await transport.recall(delivery)
        self.assertFalse(result.recalled)
        self.assertIsNotNone(result.notice)
        self.assertTrue(any(event[0] == "text" for event in adapter.events))

    async def test_edit_without_edit_recalls_and_resends(self):
        adapter = FakeAdapter(with_actions=False)
        transport = Transport(FakeSdk(adapter))
        delivery = Delivery("qq", "group", "42", "bot1", "m1")
        result = await transport.edit(delivery, "new text")
        self.assertFalse(result.edited)
        self.assertIsNotNone(result.resent)

    async def test_send_normalizes_media_segment_aliases(self):
        adapter = FakeAdapter()
        transport = Transport(FakeSdk(adapter))
        await transport.send(
            Target("qq", "group", "42"),
            [
                {
                    "type": "image",
                    "data": {
                        "file_id": "https://example.com/a.png",
                        "url": "https://example.com/a.png",
                        "file_name": "a.png",
                    },
                }
            ],
            "fallback",
        )
        segments = adapter.events[0][3]
        data = segments[0]["data"]
        self.assertEqual(data["file"], "https://example.com/a.png")
        self.assertEqual(data["filename"], "a.png")

    async def test_matrix_recall_uses_redact_api_with_sanitized_reason(self):
        class MatrixAdapter:
            def __init__(self):
                self.calls = []

            async def call_api(
                self, endpoint, method="POST", _account_id=None, **params
            ):
                self.calls.append((endpoint, method, _account_id, params))
                return {"status": "ok", "retcode": 0}

        adapter = MatrixAdapter()
        transport = Transport(FakeSdk(adapter))
        delivery = Delivery("matrix", "group", "!room:example.org", "bot1", "$ev1")
        result = await transport.recall(
            delivery, reason="https://secret.example/x\n撤回"
        )
        self.assertTrue(result.recalled)
        endpoint, method, account_id, params = adapter.calls[0]
        self.assertEqual(method, "PUT")
        self.assertEqual(account_id, "bot1")
        self.assertIn("/rooms/!room:example.org/redact/$ev1/", endpoint)
        self.assertEqual(params["reason"], "撤回")
        self.assertNotIn("https://", params["reason"])

    async def test_matrix_recall_falls_back_to_api_delete_message(self):
        class MatrixApi:
            def __init__(self):
                self.deleted = []

            async def delete_message(self, message_id, reason=""):
                self.deleted.append((message_id, reason))
                return {"status": "ok", "retcode": 0}

        class MatrixAdapter:
            def __init__(self):
                self.Api = MatrixApi()

        adapter = MatrixAdapter()
        transport = Transport(FakeSdk(adapter))
        delivery = Delivery("matrix", "group", "!room:example.org", "", "$ev2")
        result = await transport.recall(delivery)
        self.assertTrue(result.recalled)
        self.assertEqual(adapter.Api.deleted[0][0], "$ev2")
        self.assertTrue(adapter.Api.deleted[0][1])


if __name__ == "__main__":
    unittest.main()
