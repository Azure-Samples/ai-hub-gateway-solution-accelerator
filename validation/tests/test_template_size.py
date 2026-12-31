"""The compiled hub templates must fit ARM's 4 MB request limit without being minified.

Azure CLI before 2.78.0 sends Bicep's indented output as is. Later versions still do
when a .bicepparam file is passed without --template-file.
"""

import re
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ARM_LIMIT_BYTES = 4 * 1024 * 1024
MINIMUM_BICEP = (0, 35, 1)  # First release with parseUri(), which the templates call.


def newest_bicep():
    """Look on PATH and where Azure CLI and azd keep their own copies."""
    found = []
    for directory in (None, *(str(Path.home() / tool / "bin") for tool in (".azure", ".azd"))):
        executable = shutil.which("bicep", path=directory)
        if executable:
            output = subprocess.run([executable, "--version"], capture_output=True, text=True).stdout
            version = re.search(r"(\d+)\.(\d+)\.(\d+)", output)
            if version:
                found.append((tuple(map(int, version.groups())), executable))
    return max(found, default=((), None))


class TemplateSizeTests(unittest.TestCase):
    def test_unminified_hub_templates_fit_the_arm_request_limit(self):
        version, bicep = newest_bicep()
        if version < MINIMUM_BICEP:
            self.skipTest("Bicep CLI {} or newer is required, newest found: {}".format(
                ".".join(map(str, MINIMUM_BICEP)), ".".join(map(str, version)) or "none"))
        for name in ("main.bicep", "resources.bicep"):
            with self.subTest(template=name):
                build = subprocess.run(
                    [bicep, "build", str(ROOT / "bicep" / "infra" / name), "--stdout"],
                    capture_output=True,
                )
                errors = [line for line in build.stderr.decode("utf-8", "replace").splitlines()
                          if " : Error " in line]
                self.assertEqual(build.returncode, 0, "\n".join(errors))
                self.assertLessEqual(
                    len(build.stdout), ARM_LIMIT_BYTES,
                    "ARM rejects requests over 4 MB. Check for files that are embedded but not used.",
                )


if __name__ == "__main__":
    unittest.main()
