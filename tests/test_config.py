import unittest

from EPUniChat import config


class FakeConfigManager:
    def __init__(self, data):
        self.data = data
        self.written = None

    def getConfig(self, key, default=None):
        return self.data.get(key, default)

    def setConfig(self, key, value):
        self.written = (key, value)
        self.data[key] = value
        return True


class FakeSdk:
    def __init__(self, data):
        self.config = FakeConfigManager(data)


class ConfigTests(unittest.TestCase):
    def test_defaults_and_clamp(self):
        cfg = config.live(FakeSdk({}))
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.rate_limit, 30)
        self.assertEqual(cfg.msgmap_size, 200)
        self.assertEqual(cfg.forward_segments, list(config.DEFAULT_SEGMENTS))

        cfg = config.live(FakeSdk({"UniChat": {"msgmap_size": 1, "enabled": "false"}}))
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.msgmap_size, 10)

    def test_invalid_types_fall_back(self):
        cfg = config.live(
            FakeSdk(
                {
                    "UniChat": {
                        "rate_limit": "bad",
                        "forward_segments": "not-a-list",
                    }
                }
            )
        )
        self.assertEqual(cfg.rate_limit, 30)
        self.assertEqual(cfg.forward_segments, list(config.DEFAULT_SEGMENTS))

    def test_load_writes_missing_keys(self):
        sdk = FakeSdk({"UniChat": {"enabled": True}})
        config.load(sdk)
        self.assertIsNotNone(sdk.config.written)
        key, value = sdk.config.written
        self.assertEqual(key, "UniChat")
        self.assertIn("rate_limit", value)
        self.assertEqual(value["enabled"], True)


if __name__ == "__main__":
    unittest.main()
