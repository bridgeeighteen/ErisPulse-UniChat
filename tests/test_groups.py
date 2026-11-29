import unittest
from contextlib import contextmanager

from EPUniChat.groups import GroupStore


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


def endpoint(session, platform="qq", target="1", detail_type="group", account="bot1"):
    return {
        "session": session,
        "session_keys": [session],
        "platform": platform,
        "display_platform": platform,
        "detail_type": detail_type,
        "receive_type": detail_type,
        "target_id": target,
        "account_id": account,
        "label": f"{platform}:{target}",
    }


def owner(key="qq:u1"):
    return {"platform": "qq", "user_id": "u1", "uid": "", "key": key}


class GroupStoreTests(unittest.TestCase):
    def setUp(self):
        self.sdk = FakeSdk()
        self.store = GroupStore(self.sdk)

    def create(self, session="qq:1", name="g"):
        group, error = self.store.create(
            name, endpoint(session, target=session.split(":")[-1]), owner()
        )
        self.assertEqual(error, "")
        self.assertIsNotNone(group)
        return group

    def test_create_and_lookup(self):
        group = self.create("qq:1")
        self.assertEqual(self.store.find_by_keys(["qq:1"]), group["gid"])
        self.assertTrue(self.store.is_member(group, ["qq:1"]))
        self.assertEqual(group["endpoints"][0]["account_id"], "bot1")

    def test_join_pending_then_approve(self):
        group = self.create("qq:1")
        _group, status = self.store.join(
            group["gid"], endpoint("qq:2", target="2"), owner("qq:u2"), True
        )
        self.assertEqual(status, "pending")
        self.assertFalse(self.store.is_member(_group, ["qq:2"]))
        self.assertIsNone(self.store.find_by_keys(["qq:2"]))

        group, error = self.store.approve(group["gid"], 1)
        self.assertEqual(error, "")
        self.assertTrue(self.store.is_member(group, ["qq:2"]))
        self.assertEqual(self.store.find_by_keys(["qq:2"]), group["gid"])

    def test_session_cannot_join_second_group(self):
        first = self.create("qq:1")
        second = self.create("qq:2")
        _group, error = self.store.join(
            second["gid"], endpoint("qq:1"), owner("qq:u1"), False
        )
        self.assertIsNone(_group)
        self.assertIn("互通组", error)
        self.assertEqual(self.store.find_by_keys(["qq:1"]), first["gid"])

    def test_delete_does_not_unbind_other_group(self):
        first = self.create("qq:1")
        second = self.create("qq:2")
        # 模拟旧版本遗留的重复 pending endpoint：session 2 已属于 second，
        # 但 first 里还有一条 pending 记录。
        first_group = self.store.get(first["gid"])
        first_group["endpoints"].append(
            self.store._endpoint(endpoint("qq:2", target="2"), owner("qq:u2"), "pending")
        )
        self.store.save(first_group)

        self.assertTrue(self.store.delete(first["gid"]))
        self.assertEqual(self.store.find_by_keys(["qq:2"]), second["gid"])

    def test_deny_pending_does_not_unbind_other_group(self):
        first = self.create("qq:1")
        second = self.create("qq:2")
        first_group = self.store.get(first["gid"])
        first_group["endpoints"].append(
            self.store._endpoint(endpoint("qq:2", target="2"), owner("qq:u2"), "pending")
        )
        self.store.save(first_group)

        group, error = self.store.deny(first["gid"], 1)
        self.assertEqual(error, "")
        self.assertEqual(self.store.find_by_keys(["qq:2"]), second["gid"])

    def test_leave_pending_cancels_application(self):
        group = self.create("qq:1")
        self.store.join(
            group["gid"], endpoint("qq:2", target="2"), owner("qq:u2"), True
        )
        self.assertEqual(self.store.leave(["qq:2"]), group["gid"])
        self.assertEqual(self.store.pending(self.store.get(group["gid"])), [])

    def test_delete_and_recreate_group_id_is_new(self):
        group = self.create("qq:1")
        self.assertTrue(self.store.delete(group["gid"]))
        self.assertIsNone(self.store.get(group["gid"]))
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
        group = self.store.get(group["gid"])
        group["endpoints"] = [legacy_endpoint]
        self.store.save(group)
        self.sdk.storage.set("unichat:index:session", {"qq:group:1": group["gid"]})

        self.store.migrate_indexes()
        self.assertEqual(self.store.find_by_keys(["qq:1"]), group["gid"])

    def test_create_conflict_reports_group_and_session_key(self):
        first = self.create("qq:1")

        group, error = self.store.create(
            "duplicate", endpoint("qq:1", target="1"), owner("qq:u2")
        )

        self.assertIsNone(group)
        self.assertNotIn("查看日志", error)
        self.assertIn(first["gid"], error)
        self.assertIn("qq:1", error)
        self.assertIn("互通组", error)

    def test_create_repairs_orphan_session_index(self):
        self.sdk.storage.set("unichat:index:session", {"qq:9": "999999"})

        group, error = self.store.create(
            "recovered", endpoint("qq:9", target="9"), owner()
        )

        self.assertEqual(error, "")
        self.assertIsNotNone(group)
        self.assertEqual(self.store.find_by_keys(["qq:9"]), group["gid"])
        self.assertNotIn("999999", self.store.session_index().values())

    def test_create_repairs_index_pointing_to_group_without_endpoint(self):
        first = self.create("qq:1")
        index = self.store.session_index()
        index["qq:2"] = first["gid"]
        self.sdk.storage.set("unichat:index:session", index)

        group, error = self.store.create(
            "recovered", endpoint("qq:2", target="2"), owner("qq:u2")
        )

        self.assertEqual(error, "")
        self.assertIsNotNone(group)
        self.assertEqual(self.store.find_by_keys(["qq:2"]), group["gid"])

    def test_repair_indexes_removes_missing_group_entries(self):
        self.sdk.storage.set(
            "unichat:index:groups", ["123456", "missing"]
        )
        self.sdk.storage.set(
            "unichat:index:session", {"qq:1": "missing", "qq:2": "123456"}
        )

        removed = self.store.repair_indexes()

        self.assertGreaterEqual(removed, 3)
        self.assertEqual(self.store.gids(), [])
        self.assertEqual(self.store.session_index(), {})

    def test_create_ignores_stale_group_index_for_limit(self):
        self.sdk.storage.set(
            "unichat:index:groups", ["000001", "000002", "000003"]
        )

        group, error = self.store.create(
            "first", endpoint("qq:1", target="1"), owner(), max_groups=1
        )

        self.assertEqual(error, "")
        self.assertIsNotNone(group)
        self.assertEqual(self.store.gids(), [group["gid"]])


if __name__ == "__main__":
    unittest.main()
