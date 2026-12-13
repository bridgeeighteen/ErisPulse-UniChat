import copy
import sys
import types
import unittest
from contextlib import contextmanager

# Minimal framework surface for importing UniChat.Core without ErisPulse.
erispulse = types.ModuleType("ErisPulse")
core = types.ModuleType("ErisPulse.Core")
bases = types.ModuleType("ErisPulse.Core.Bases")
event_module = types.ModuleType("ErisPulse.Core.Event")


class BaseModule:
    pass


class Event(dict):
    pass


def _decorator(*args, **kwargs):
    def wrap(fn):
        return fn

    return wrap


bases.BaseModule = BaseModule
bases.ModuleMeta = dict
event_module.Event = Event
event_module.command = _decorator
event_module.message = types.SimpleNamespace(on_message=_decorator)
event_module.notice = types.SimpleNamespace(on_notice=_decorator)
core.Bases = bases
core.Event = event_module
core.master = types.SimpleNamespace(is_master=lambda *args, **kwargs: False)
erispulse.Core = core
erispulse.sdk = None
sys.modules["ErisPulse"] = erispulse
sys.modules["ErisPulse.Core"] = core
sys.modules["ErisPulse.Core.Bases"] = bases
sys.modules["ErisPulse.Core.Event"] = event_module

from UniChat.Core import Main  # noqa: E402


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

    def info(self, *args, **kwargs):
        pass

    def debug(self, *args, **kwargs):
        pass


class FakeConfig:
    def getConfig(self, key, default=None):
        return default

    def setConfig(self, key, value):
        return True


class FakeSdk:
    def __init__(self):
        self.storage = FakeStorage()
        self.logger = FakeLogger()
        self.config = FakeConfig()


class FakeEvent(dict):
    def __init__(self, target="1", user_id="u1", platform="qq", **kwargs):
        super().__init__(**kwargs)
        self.platform = platform
        self.user_id = user_id
        self.target = target
        self.replies = []

    def get_platform(self):
        return self.platform

    def get_user_id(self):
        return self.user_id

    def get_detail_type(self):
        return "group"

    def get_user_nickname(self):
        return self.user_id

    def get_self_account_id(self):
        return "bot1"

    def get_self_user_id(self):
        return ""

    def get_target_id(self):
        return self.target

    def get_sender_role(self):
        return "owner"

    def get_id(self):
        return ""

    def get_raw_type(self):
        return ""

    async def reply(self, text):
        self.replies.append(text)


class CoreCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sdk = FakeSdk()
        self.main = Main(self.sdk)
        self.creator = FakeEvent(target="1", user_id="u1")
        self.member = FakeEvent(target="2", user_id="u2")

    async def test_create_join_approve_toggle_info_rm(self):
        await self.main._cmd_create(self.creator, ["room"])
        self.assertTrue(self.creator.replies)
        gid = self.main.store.all()[0].gid

        await self.main._cmd_join(self.member, [gid])
        self.assertIn("已提交申请", self.member.replies[-1])

        await self.main._cmd_approve(self.creator, [gid, "1"])
        self.assertIn("已通过审批", self.creator.replies[-1])

        await self.main._cmd_info(self.member, [gid])
        self.assertIn("成员会话", self.member.replies[-1])

        await self.main._cmd_off(self.creator, [gid])
        self.assertIn("已关闭", self.creator.replies[-1])

        await self.main._cmd_list(self.creator, [])
        self.assertIn("互通组", self.creator.replies[-1])

        await self.main._cmd_status(self.creator, [])
        self.assertIn("UniChat 运行状态", self.creator.replies[-1])

        await self.main._cmd_global(self.creator, ["off"])
        self.assertIn("权限不足", self.creator.replies[-1])

        await self.main._cmd_admin(self.creator, ["list"])
        self.assertIn("权限不足", self.creator.replies[-1])

        await self.main._cmd_rm(self.creator, [gid])
        self.assertIn("已删除", self.creator.replies[-1])
        self.assertEqual(self.main.store.all(), [])


if __name__ == "__main__":
    unittest.main()
