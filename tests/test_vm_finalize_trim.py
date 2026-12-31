"""hooks/vm_finalize.sh: the pool is trimmed before the shutdown, and waited for."""
import os
import subprocess
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "hooks" / "vm_finalize.sh"

# Shell functions in place of the guest's commands. $_i is the hook's count of
# the waits: the trim is under way for the first $BUSY of them.
STUBS = """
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


class FinalizeTrimTest(unittest.TestCase):
    def test_waits_for_the_trim_but_not_forever(self):
        block = HOOK.read_text().split("\n# --- image size ---\n")[1]
        for busy, waits, end in ((0, 0, "completed"), (3, 3, "completed"), (999, 120, "started")):
            with self.subTest(busy=busy):
                done = subprocess.run(["sh", "-c", STUBS + block], env=dict(os.environ, BUSY=str(busy)),
                                      stdout=subprocess.PIPE, universal_newlines=True, check=True, timeout=60)
                lines = done.stdout.splitlines()
                self.assertEqual(lines[:-1], ["sync", "trim"] + ["sleep 5"] * waits)
                self.assertIn(end, lines[-1])


if __name__ == "__main__":
    unittest.main()
