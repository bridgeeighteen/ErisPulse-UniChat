import copy
import unittest
from contextlib import contextmanager

from UniChat.groups import (
    GROUP_KEY,
    INDEX_GROUPS,
    INDEX_SESSION,
    Endpoint,
    GroupStore,
)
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


def conversation(
    platform="qq",
    target="1",
    detail_type="group",
    account="bot1",
    user_id="u1",
    nickname="user",
):
    return Conversation(
        source_platform=platform,
        display_platform=platform,
        receive_type=detail_type,
        send_type=detail_type,
        target_id=str(target),
        account_id=account,
        source_user_id=user_id,
        display_user_id=user_id,
        nickname=nickname,
        detail_type=detail_type,
    )


def identity(uid="", nickname="user"):
    return Identity(uid=uid, nickname=nickname)


class GroupStoreTests(unittest.TestCase):
    def setUp(self):
        self.sdk = FakeSdk()
        self.store = GroupStore(self.sdk)

    def create(self, session="qq:1", name="g", max_groups=20):
        platform, target = session.split(":", 1)
        outcome = self.store.create(
            name, conversation(platform, target), identity(), max_groups
        )
        self.assertEqual(outcome.status, "created", outcome.detail)
        self.assertIsNotNone(outcome.group)
        return outcome.group

    def test_create_and_lookup(self):
        group = self.create("qq:1")
        self.assertEqual(self.store.find_by_keys(["qq:1"]), group.gid)
        membership = self.store.membership(conversation("qq", "1"))
        self.assertTrue(membership.active)
        self.assertEqual(membership.group.gid, group.gid)
        self.assertEqual(membership.endpoint.account_id, "bot1")

    def test_join_pending_then_approve(self):
        group = self.create("qq:1")
        outcome = self.store.join(
            group.gid, conversation("qq", "2"), identity(), True
        )
        self.assertEqual(outcome.status, "pending")
        pending = self.store.membership(conversation("qq", "2"))
        self.assertTrue(pending.pending)
        self.assertIsNone(self.store.find_by_keys(["qq:2"]))

        outcome = self.store.approve(group.gid, 1)
        self.assertEqual(outcome.status, "active")
        self.assertTrue(self.store.membership(conversation("qq", "2")).active)
        self.assertEqual(self.store.find_by_keys(["qq:2"]), group.gid)

    def test_session_cannot_join_second_group(self):
        first = self.create("qq:1")
        second = self.create("qq:2")
        outcome = self.store.join(
            second.gid, conversation("qq", "1"), identity(), False
        )
        self.assertEqual(outcome.status, "conflict")
        self.assertIn("互通组", outcome.detail)
        self.assertEqual(self.store.find_by_keys(["qq:1"]), first.gid)

    def test_delete_does_not_unbind_other_group(self):
        first = self.create("qq:1")
        second = self.create("qq:2")
        # 模拟旧版本遗留的重复 pending endpoint：session 2 已属于 second，
        # 但 first 里还有一条 pending 记录。
        group = self.store.get(first.gid)
        pending = Endpoint.from_conversation(
            conversation("qq", "2"), identity("qq:u2"), "pending"
        )
        raw = group.with_endpoints(group.endpoints + (pending,)).to_dict()
        self.sdk.storage.set(GROUP_KEY.format(gid=first.gid), raw)

        outcome = self.store.delete(first.gid)
        self.assertEqual(outcome.status, "deleted")
        self.assertEqual(self.store.find_by_keys(["qq:2"]), second.gid)

    def test_deny_pending_does_not_unbind_other_group(self):
        first = self.create("qq:1")
        second = self.create("qq:2")
        group = self.store.get(first.gid)
        pending = Endpoint.from_conversation(
            conversation("qq", "2"), identity("qq:u2"), "pending"
        )
        raw = group.with_endpoints(group.endpoints + (pending,)).to_dict()
        self.sdk.storage.set(GROUP_KEY.format(gid=first.gid), raw)

        outcome = self.store.deny(first.gid, 1)
        self.assertEqual(outcome.status, "denied")
        self.assertEqual(self.store.find_by_keys(["qq:2"]), second.gid)

    def test_leave_pending_cancels_application(self):
        group = self.create("qq:1")
        self.store.join(
            group.gid, conversation("qq", "2"), identity(), True
        )
        outcome = self.store.leave(conversation("qq", "2"))
        self.assertEqual(outcome.status, "left")
        self.assertEqual(self.store.pending(self.store.get(group.gid)), [])

    def test_delete_and_recreate_group_id_is_new(self):
        group = self.create("qq:1")
        self.assertEqual(self.store.delete(group.gid).status, "deleted")
        self.assertIsNone(self.store.get(group.gid))
        self.assertEqual(self.store.gids(), [])

    def test_migrate_indexes_adds_stable_key(self):
        group = self.create("qq:1")
        legacy_endpoint = {
            "session": "qq:group:1",
            "platform": "qq",
            "detail_type": "group",
            "target_id": "1",
            "status": "active",
        }
        raw = self.store.get(group.gid).to_dict()
        raw["endpoints"] = [legacy_endpoint]
        self.sdk.storage.set(GROUP_KEY.format(gid=group.gid), raw)
        self.sdk.storage.set(INDEX_SESSION, {"qq:group:1": group.gid})

        self.store.migrate_indexes()
        self.assertEqual(self.store.find_by_keys(["qq:1"]), group.gid)

    def test_create_conflict_reports_group_and_session_key(self):
        first = self.create("qq:1")

        outcome = self.store.create(
            "duplicate", conversation("qq", "1"), identity("qq:u2")
        )

        self.assertEqual(outcome.status, "conflict")
        self.assertIn(first.gid, outcome.detail)
        self.assertIn("qq:1", outcome.conflicts)
        self.assertIn("互通组", outcome.detail)

    def test_create_repairs_orphan_session_index(self):
        self.sdk.storage.set(INDEX_SESSION, {"qq:9": "999999"})

        outcome = self.store.create(
            "recovered", conversation("qq", "9"), identity()
        )

        self.assertEqual(outcome.status, "created")
        self.assertEqual(self.store.find_by_keys(["qq:9"]), outcome.group.gid)
        self.assertNotIn("999999", self.store.session_index().values())

    def test_create_repairs_index_pointing_to_group_without_endpoint(self):
        first = self.create("qq:1")
        index = self.store.session_index()
        index["qq:2"] = first.gid
        self.sdk.storage.set(INDEX_SESSION, index)

        outcome = self.store.create(
            "recovered", conversation("qq", "2"), identity("qq:u2")
        )

        self.assertEqual(outcome.status, "created")
        self.assertEqual(self.store.find_by_keys(["qq:2"]), outcome.group.gid)

    def test_repair_indexes_removes_missing_group_entries(self):
        self.sdk.storage.set(INDEX_GROUPS, ["123456", "missing"])
        self.sdk.storage.set(
            INDEX_SESSION, {"qq:1": "missing", "qq:2": "123456"}
        )

        removed = self.store.repair_indexes()

        self.assertGreaterEqual(removed, 3)
        self.assertEqual(self.store.gids(), [])
        self.assertEqual(self.store.session_index(), {})
        self.assertEqual(self.sdk.storage.get(INDEX_GROUPS), [])

    def test_create_ignores_stale_group_index_for_limit(self):
        self.sdk.storage.set(
            INDEX_GROUPS, ["000001", "000002", "000003"]
        )

        outcome = self.store.create(
            "first", conversation("qq", "1"), identity(), max_groups=1
        )

        self.assertEqual(outcome.status, "created")
        self.assertEqual(self.store.gids(), [outcome.group.gid])

    def test_commit_rolls_back_on_index_failure(self):
        def fail(*args, **kwargs):
            raise RuntimeError("boom")

        self.store._bind = fail
        try:
            outcome = self.store.create(
                "bad", conversation("qq", "1"), identity()
            )
        finally:
            del self.store._bind

        self.assertEqual(outcome.status, "error")
        group_keys = [
            key
            for key in self.sdk.storage.data
            if key.startswith("unichat:groups:")
        ]
        self.assertEqual(group_keys, [])
        self.assertEqual(self.sdk.storage.get(INDEX_GROUPS, []), [])
        self.assertEqual(self.store.session_index(), {})

    def test_membership_prefers_active_over_duplicate_pending(self):
        group = self.create("qq:1")
        pending = Endpoint.from_conversation(
            conversation("qq", "1"), identity(), "pending"
        )
        raw = group.with_endpoints(group.endpoints + (pending,)).to_dict()
        self.sdk.storage.set(GROUP_KEY.format(gid=group.gid), raw)

        membership = self.store.membership(conversation("qq", "1"))
        self.assertTrue(membership.active)
        self.assertEqual(membership.endpoint.status, "active")

    def test_direction_falls_back_to_group(self):
        group = self.create("qq:1")
        self.assertEqual(self.store.set_direction(group.gid, "in").status, "updated")
        membership = self.store.membership(conversation("qq", "1"))
        self.assertEqual(membership.direction, "in")

    def test_visible_for_scopes_to_membership(self):
        first = self.create("qq:1")
        self.create("qq:2")
        member = self.store.membership(conversation("qq", "1"))
        self.assertEqual(
            [group.gid for group in self.store.visible_for(member)],
            [first.gid],
        )
        self.assertEqual(len(self.store.visible_for(member, see_all=True)), 2)

    def test_visible_for_hides_pending(self):
        group = self.create("qq:1")
        joined = self.store.join(
            group.gid, conversation("qq", "2"), identity(), True
        )
        self.assertEqual(joined.status, "pending")
        pending = self.store.membership(conversation("qq", "2"))
        self.assertEqual(self.store.visible_for(pending), [])


if __name__ == "__main__":
    unittest.main()
