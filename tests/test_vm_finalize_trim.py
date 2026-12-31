"""hooks/vm_finalize.sh: backup boot environments go, then the pool is trimmed and waited for."""
import os
import subprocess
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "hooks" / "vm_finalize.sh"

# Shell functions in place of the guest's commands. $_i is the hook's count of
# the waits: the trim is under way for the first $BUSY of them.
STUBS = """
beadm() {
    case "$*" in
    list) echo "$BES" ;;
    *) echo "beadm $*"; [ "$3" != stuck ] ;;
    esac
}
sync() { echo sync; }
sleep() { echo "sleep $1"; }
zpool() {
    case "$*" in
    "trim rpool") echo trim ;;
    "status -t rpool")
        if [ "$_i" -lt "$BUSY" ]; then
            echo "c4t0d0  ONLINE  0  0  0  (7% trimmed, started at Thu Dec 31 11:10:28 2026)"
        else
            echo "c4t0d0  ONLINE  0  0  0  (100% trimmed, completed at Thu Dec 31 11:10:33 2026)"
        fi ;;
    esac
}
"""

# `beadm list` of r151058-build; more rows are added to it below.
ACTIVE = """BE                      Active Mountpoint Space Policy Created
omnios-r151058          NR     /          1.23G static 2026-12-31 13:08"""
MORE = ACTIVE + """
stuck                   -      -          211K  static 2026-12-31 13:25
omnios-r151058-backup-1 -      -          211K  static 2026-12-31 13:26
next-boot               R      -          211K  static 2026-12-31 13:27
mounted                 -      /mnt       211K  static 2026-12-31 13:28"""


class FinalizeTrimTest(unittest.TestCase):
    def finalize(self, busy, bes):
        block = HOOK.read_text().split("\n# --- image size ---\n")[1]
        done = subprocess.run(["sh", "-c", STUBS + block], env=dict(os.environ, BUSY=str(busy), BES=bes),
                              stdout=subprocess.PIPE, universal_newlines=True, check=True, timeout=60)
        return done.stdout.splitlines()

    def test_destroys_only_unused_boot_environments_before_the_trim(self):
        self.assertEqual(self.finalize(0, MORE)[:-1], [
            "Destroying inactive BE: stuck", "beadm destroy -F stuck",
            "cannot destroy stuck (non-fatal, larger image)",
            "Destroying inactive BE: omnios-r151058-backup-1", "beadm destroy -F omnios-r151058-backup-1",
            "sync", "sleep 15", "trim"])

    def test_waits_for_the_trim_but_not_forever(self):
        for busy, waits, end in ((0, 0, "completed"), (3, 3, "completed"), (999, 120, "started")):
            with self.subTest(busy=busy):
                lines = self.finalize(busy, ACTIVE)
                self.assertEqual(lines[:-1], ["sync", "sleep 15", "trim"] + ["sleep 5"] * waits)
                self.assertIn(end, lines[-1])


if __name__ == "__main__":
    unittest.main()
