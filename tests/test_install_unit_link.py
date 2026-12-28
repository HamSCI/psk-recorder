"""install.sh removes the unit link smd made before it installs the unit.

uutils install (Ubuntu 26.04) refuses to replace a symlink to the source
file ("are the same file"), which ended the install on K9TRV, 2026-12-28.
GNU install replaces it, so only the order of the two commands is checked."""
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "install.sh"
UNIT = "/etc/systemd/system/psk-recorder@.service"


class UnitLinkTests(unittest.TestCase):

    def test_the_link_is_removed_before_the_unit_is_installed(self):
        text = SCRIPT.read_text()
        remove = text.find(f"\nrm -f {UNIT}\n")
        install = text.find(f"\n    {UNIT}\n")
        self.assertNotEqual(remove, -1)
        self.assertNotEqual(install, -1)
        self.assertLess(remove, install)


if __name__ == "__main__":
    unittest.main()
