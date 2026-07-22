import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "install.sh"


class InstallerPayloadTests(unittest.TestCase):
    def test_installer_copies_registry_helper_and_specialist_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "federate"
            env = os.environ.copy()
            env["FEDERATE_DEST"] = str(destination)
            result = subprocess.run(
                ["bash", str(INSTALLER)],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((destination / "agents" / "peers.json").is_file())
            self.assertTrue((destination / "agents" / "prompts" / "kimi-ux.md").is_file())
            self.assertTrue(
                (destination / "agents" / "knowledge" / "marketta-product-design.md").is_file()
            )
            helper = destination / "scripts" / "fed_agent.py"
            self.assertTrue(helper.is_file())
            self.assertTrue(os.access(str(helper), os.X_OK))


if __name__ == "__main__":
    unittest.main()
