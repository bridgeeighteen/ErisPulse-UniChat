import unittest

from EPUniChat.compat import ensure_module_reload


class FakeManager:
    def __init__(self, has_setter=True):
        self._sdk = None
        self.calls = 0
        if not has_setter:
            self.set_sdk_ref = None

    def set_sdk_ref(self, sdk):
        self.calls += 1
        self._sdk = sdk
        return True


class FakeLogger:
    def __init__(self):
        self.messages = []

    def warning(self, message):
        self.messages.append(("warning", message))

    def debug(self, message):
        self.messages.append(("debug", message))


class FakeSdk:
    def __init__(self, manager):
        self.module = manager


class CompatTests(unittest.TestCase):
    def test_binds_missing_sdk_ref(self):
        manager = FakeManager()
        sdk = FakeSdk(manager)
        logger = FakeLogger()

        self.assertTrue(ensure_module_reload(sdk, logger))
        self.assertIs(manager._sdk, sdk)
        self.assertEqual(manager.calls, 1)
        self.assertTrue(any(level == "warning" for level, _ in logger.messages))

    def test_is_idempotent(self):
        manager = FakeManager()
        sdk = FakeSdk(manager)

        self.assertTrue(ensure_module_reload(sdk))
        self.assertFalse(ensure_module_reload(sdk))
        self.assertEqual(manager.calls, 1)

    def test_missing_manager_or_setter_is_safe(self):
        self.assertFalse(ensure_module_reload(FakeSdk(None)))
        self.assertFalse(ensure_module_reload(FakeSdk(FakeManager(has_setter=False))))

    def test_setter_failure_is_reported_as_not_repaired(self):
        class FailingManager:
            _sdk = None

            def set_sdk_ref(self, sdk):
                raise RuntimeError("boom")

        self.assertFalse(ensure_module_reload(FakeSdk(FailingManager())))


if __name__ == "__main__":
    unittest.main()
