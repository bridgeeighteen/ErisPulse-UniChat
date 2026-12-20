import re
import unittest

import UniChat


class VersionTests(unittest.TestCase):
    def test_package_exposes_semver_version(self):
        self.assertRegex(UniChat.__version__, r"^\d+\.\d+\.\d+(?:\.post\d+)?$")


if __name__ == "__main__":
    unittest.main()
