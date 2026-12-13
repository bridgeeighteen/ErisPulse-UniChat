import copy
import unittest
from contextlib import contextmanager

from UniChat.authority import Action, Authority
from UniChat.groups import GroupStore
from UniChat.identity import Identity
from UniChat.session import Conversation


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


class FakeMaster:
    def __init__(self, pair=False, event=False, raises=False):
        self.pair = pair
        self.event = event
        self.raises = raises
        self.calls = []

    def is_master(self, platform, user_id):
        self.calls.append(("pair", platform, user_id))
        if self.raises:
            raise RuntimeError("master unavailable")
        return self.pair

    def is_master_event(self, event):
        self.calls.append(("event",))
        if self.raises:
            raise RuntimeError("master unavailable")
        return self.event


class FakeIdentityResolver:
    def __init__(self, uids=None):
        self.uids = uids or {}

    async def resolve(
        self, sdk, platform, user_id, nickname="", use_unibind=True
    ):
        return Identity(
            uid=self.uids.get((platform, user_id), ""),
            nickname=nickname or user_id,
        )


class FakeEvent(dict):
    def __init__(self, user_id="u1", target="1", role="member", **kwargs):
        super().__init__(**kwargs)
        self.user_id = user_id
        self.target = target
        self.role = role

    def get_platform(self):
        return "qq"

    def get_user_id(self):
        return self.user_id

    def get_detail_type(self):
        return "group"

    def get_user_nickname(self):
        return self.user_id

    def get_self_account_id(self):
        return "bot1"

    def get_target_id(self):
        return self.target

    def get_sender_role(self):
        return self.role

    def get_id(self):
        return ""

    def get_raw_type(self):
        return ""


def conversation(target="1", user_id="u1"):
    return Conversation(
        source_platform="qq",
        display_platform="qq",
        receive_type="group",
        send_type="group",
        target_id=str(target),
        account_id="bot1",
        source_user_id=user_id,
        display_user_id=user_id,
        nickname=user_id,
        detail_type="group",
    )


class AuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sdk = FakeSdk()
        self.store = GroupStore(self.sdk)
        owner = self.store.create(
            "g", conversation("1", "u1"), Identity("owner-uid", "Owner")
        )
        self.assertEqual(owner.status, "created", owner.detail)
        self.group = owner.group

        joined = self.store.join(
            self.group.gid,
            conversation("2", "u2"),
            Identity("", "u2"),
            False,
        )
        self.assertEqual(joined.status, "active", joined.detail)

        pending = self.store.join(
            self.group.gid,
            conversation("3", "u3"),
            Identity("", "u3"),
            True,
        )
        self.assertEqual(pending.status, "pending", pending.detail)

        self.store.add_admin("qq:u4", "uid:admin-uid")

        self.resolver = FakeIdentityResolver(
            {
                ("qq", "u1"): "owner-uid",
                ("qq", "u4"): "admin-uid",
                ("qq", "u5"): "uid-only-uid",
            }
        )
        self.master = FakeMaster()
        self.authority = Authority(
            self.sdk,
            self.store,
            self.resolver,
            lambda: {"use_unibind": True},
            self.master,
        )

    async def decide(self, event, action):
        return await self.authority.decide(
            event, action, self.store.get(self.group.gid)
        )

    async def test_master_pair_and_event_fallbacks(self):
        self.master.pair = True
        decision = await self.decide(FakeEvent(), Action.GLOBAL)
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.actor.is_master)
        self.assertEqual(
            self.master.calls, [("pair", "qq", "u1")]
        )

        self.master.pair = False
        self.master.event = True
        self.master.calls = []
        decision = await self.decide(FakeEvent(), Action.ADMIN)
        self.assertTrue(decision.allowed)
        self.assertEqual(
            self.master.calls,
            [("pair", "qq", "u1"), ("event",)],
        )

        self.master.event = False
        decision = await self.decide(FakeEvent(), Action.GLOBAL)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "not_master")

    async def test_master_adapter_failure_denies_safely(self):
        self.master.raises = True
        decision = await self.decide(FakeEvent(), Action.GLOBAL)
        self.assertFalse(decision.allowed)
        self.assertFalse(decision.actor.is_master)

    async def test_create_and_join_need_admin_or_session_admin(self):
        member = FakeEvent(user_id="u2", target="2", role="member")
        self.assertFalse((await self.decide(member, Action.CREATE)).allowed)
        self.assertFalse((await self.decide(member, Action.JOIN)).allowed)

        session_admin = FakeEvent(user_id="u2", target="2", role="admin")
        self.assertTrue(
            (await self.decide(session_admin, Action.CREATE)).allowed
        )
        self.assertTrue(
            (await self.decide(session_admin, Action.JOIN)).allowed
        )

        module_admin = FakeEvent(user_id="u4", target="4", role="member")
        self.assertTrue(
            (await self.decide(module_admin, Action.CREATE)).allowed
        )
        self.assertTrue(
            (await self.decide(module_admin, Action.JOIN)).allowed
        )

    async def test_owner_can_approve_deny_delete_but_session_admin_cannot(self):
        owner = FakeEvent(user_id="u1", target="1", role="owner")
        for action in (Action.APPROVE, Action.DENY, Action.DELETE):
            self.assertTrue((await self.decide(owner, action)).allowed)

        member = FakeEvent(user_id="u2", target="2", role="member")
        for action in (Action.APPROVE, Action.DENY, Action.DELETE):
            self.assertFalse((await self.decide(member, action)).allowed)

        session_admin = FakeEvent(user_id="u2", target="2", role="admin")
        self.assertFalse(
            (await self.decide(session_admin, Action.APPROVE)).allowed
        )
        self.assertFalse(
            (await self.decide(session_admin, Action.DELETE)).allowed
        )

    async def test_info_and_toggle_rules(self):
        member = FakeEvent(user_id="u2", target="2", role="member")
        self.assertTrue((await self.decide(member, Action.INFO)).allowed)
        self.assertFalse((await self.decide(member, Action.TOGGLE)).allowed)

        session_admin = FakeEvent(user_id="u2", target="2", role="admin")
        self.assertTrue((await self.decide(session_admin, Action.INFO)).allowed)
        self.assertTrue(
            (await self.decide(session_admin, Action.TOGGLE)).allowed
        )

        pending = FakeEvent(user_id="u3", target="3", role="admin")
        self.assertFalse((await self.decide(pending, Action.INFO)).allowed)
        self.assertFalse((await self.decide(pending, Action.TOGGLE)).allowed)

        stranger = FakeEvent(user_id="u9", target="9", role="member")
        self.assertFalse((await self.decide(stranger, Action.INFO)).allowed)

        owner = FakeEvent(user_id="u1", target="1", role="member")
        self.assertTrue((await self.decide(owner, Action.INFO)).allowed)
        self.assertTrue((await self.decide(owner, Action.TOGGLE)).allowed)

        module_admin = FakeEvent(user_id="u4", target="4", role="member")
        self.assertTrue(
            (await self.decide(module_admin, Action.INFO)).allowed
        )
        self.assertTrue(
            (await self.decide(module_admin, Action.TOGGLE)).allowed
        )

    async def test_leave_and_status_rules(self):
        member = FakeEvent(user_id="u2", target="2", role="member")
        self.assertFalse((await self.decide(member, Action.LEAVE)).allowed)
        self.assertFalse((await self.decide(member, Action.STATUS)).allowed)

        session_admin = FakeEvent(user_id="u2", target="2", role="admin")
        self.assertTrue(
            (await self.decide(session_admin, Action.LEAVE)).allowed
        )
        self.assertTrue(
            (await self.decide(session_admin, Action.STATUS)).allowed
        )

        module_admin = FakeEvent(user_id="u4", target="4", role="member")
        self.assertTrue(
            (await self.decide(module_admin, Action.LEAVE)).allowed
        )
        self.assertTrue(
            (await self.decide(module_admin, Action.STATUS)).allowed
        )

    async def test_list_always_allowed_and_carries_membership(self):
        stranger = FakeEvent(user_id="u9", target="9")
        decision = await self.decide(stranger, Action.LIST)
        self.assertTrue(decision.allowed)
        self.assertFalse(decision.actor.membership.active)

        member = FakeEvent(user_id="u2", target="2")
        decision = await self.decide(member, Action.LIST)
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.actor.membership.active)

        module_admin = FakeEvent(user_id="u4", target="4")
        decision = await self.decide(module_admin, Action.LIST)
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.actor.is_module_admin)

    async def test_admin_uid_matching(self):
        self.store.add_admin("uid:uid-only-uid")
        event = FakeEvent(user_id="u5", target="5")
        decision = await self.decide(event, Action.STATUS)
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.actor.is_module_admin)
        self.assertNotIn("qq:u5", self.store.admins())

    async def test_owner_platform_fallback_after_uid_change(self):
        self.resolver.uids[("qq", "u1")] = ""
        event = FakeEvent(user_id="u1", target="1")
        decision = await self.decide(event, Action.DELETE)
        self.assertTrue(decision.allowed)

    async def test_denial_reason_codes(self):
        member = FakeEvent(user_id="u2", target="2")
        decision = await self.decide(member, Action.APPROVE)
        self.assertEqual(decision.reason, "not_owner_or_module_admin")

        stranger = FakeEvent(user_id="u9", target="9")
        decision = await self.decide(stranger, Action.INFO)
        self.assertEqual(decision.reason, "not_member")

        decision = await self.decide(stranger, Action.GLOBAL)
        self.assertEqual(decision.reason, "not_master")


if __name__ == "__main__":
    unittest.main()
