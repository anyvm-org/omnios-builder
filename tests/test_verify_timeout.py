"""hooks/host_verifyTimeout.py: what it types on the console and prints."""
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "hooks" / "host_verifyTimeout.py"


class VerifyTimeoutHook(unittest.TestCase):
    def test_every_command_is_typed_after_the_login_and_its_screen_printed(self):
        typed, printed, line = [], [], []

        class Clock(object):
            @staticmethod
            def sleep(seconds):
                pass

        def enter():
            typed.append("".join(line))
            line.clear()

        exec(compile(HOOK.read_text(), str(HOOK), "exec"), {
            "log": printed.append, "time": Clock, "string": line.append,
            "enter": enter, "qmon": lambda command: "reply to " + command,
            "screenTextValue": lambda: "screen of " + typed[-1]})
        self.assertIn("reply to info usernet", printed[0])
        self.assertEqual(typed[0], "root")
        for command in ("dladm show-phys", "ipadm show-addr", "netstat -rn",
                        "svcs -xv", "dladm show-link -s",
                        "ping 192.168.122.1 3"):
            self.assertIn("clear; " + command, typed)
            self.assertIn("screen of clear; " + command, "\n".join(printed))


if __name__ == "__main__":
    unittest.main()
