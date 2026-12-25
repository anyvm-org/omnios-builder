"""One DHCP address per NIC: hooks/host_enableNetwork.py and S99anyvmnet.

Two DHCP address objects on one NIC ask for the same lease, and when the wrong
one gets it the guest has no default route. The commands of both hooks run here
in a shell with a fake `ipadm` that keeps its objects in a file.
"""
import os
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
HOST_HOOK = REPO_ROOT / "hooks" / "host_enableNetwork.py"
POST_BUILD = REPO_ROOT / "hooks" / "vm_postBuild.sh"

# What the installer's network menu writes to /.initialboot when it is set to
# DHCP (omniosorg/kayak, installer/config-menu, the same from r151046 on).
INSTALLER = "ipadm create-if {0}\nipadm create-addr -T dhcp {0}/dhcp\n"

IPADM = r'''#!/bin/sh
for last; do :; done
nic=${last%%/*}
have_if() { grep "^if $nic\$" "$BOX/objects" >/dev/null; }
have_addr() { grep "^addr $last\$" "$BOX/objects" >/dev/null; }
case "$1" in
  show-if) have_if ;;
  create-if) have_if && exit 1; echo "if $nic" >>"$BOX/objects" ;;
  show-addr) have_addr ;;
  create-addr) have_if || exit 1; have_addr && exit 1; echo "addr $last" >>"$BOX/objects" ;;
  *) echo "unexpected: ipadm $*" >>"$BOX/errors"; exit 1 ;;
esac
'''

DLADM = r'''#!/bin/sh
[ "$*" = "show-phys -p -o link,state" ] || { echo "unexpected: dladm $*" >>"$BOX/errors"; exit 1; }
cat "$BOX/links"
'''


class OneDhcpAddress(unittest.TestCase):
    shell = "sh"

    def setUp(self):
        self.box = tempfile.mkdtemp(prefix="omnios-net-")
        self.addCleanup(shutil.rmtree, self.box)
        self.put("objects", "")
        self.put("links", "e1000g0:up\n")
        for name, text in (("ipadm", IPADM), ("dladm", DLADM), ("dhcpinfo", "#!/bin/sh\n"),
                           ("svcadm", '#!/bin/sh\necho "$*" >>"$BOX/svcadm"\n'), ("sleep", "#!/bin/sh\n")):
            os.chmod(self.put("bin/" + name, text), 0o755)

    def put(self, name, text):
        path = Path(self.box, name)
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="ascii", newline="\n")
        return path

    def sh(self, script):
        env = dict(os.environ, BOX=self.box, PATH=self.box + "/bin:" + os.environ["PATH"])
        subprocess.run([self.shell, "-c", script], env=env, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, check=True)
        self.assertFalse(Path(self.box, "errors").exists())

    def host_hook(self):
        lines = [""]

        def string(*args):
            lines[-1] += " ".join(args)

        code = compile(HOST_HOOK.read_text(encoding="ascii"), str(HOST_HOOK), "exec")
        exec(code, {"log": lambda text: None, "string": string, "enter": lambda: lines.append(""),
                    "time": types.SimpleNamespace(sleep=lambda seconds: None)})
        self.assertEqual(lines[-1], "", "a typed line was not entered")
        self.sh("\n".join(lines))

    def boot_script(self):
        text = POST_BUILD.read_text(encoding="ascii")
        script = text.split("<<'ANYVMNET'\n", 1)[1].split("\nANYVMNET\n", 1)[0]
        path_line = "PATH=/usr/sbin:/usr/bin:/sbin; export PATH\n"
        self.assertEqual(script.count(path_line), 1)
        self.sh(script.replace(path_line, ""))
        self.assertEqual(Path(self.box, "svcadm").read_text(encoding="ascii").splitlines()[-1],
                         "restart network/service")

    def addresses(self):
        objects = Path(self.box, "objects").read_text(encoding="ascii").splitlines()
        return [line.split()[1] for line in objects if line.startswith("addr ")]

    def test_installer_has_set_up_dhcp(self):
        self.sh(INSTALLER.format("e1000g0"))
        self.host_hook()
        self.assertEqual(self.addresses(), ["e1000g0/dhcp"])
        self.boot_script()
        self.assertEqual(self.addresses(), ["e1000g0/dhcp"])

    def test_installer_has_not_set_up_the_nic(self):
        self.host_hook()
        self.assertEqual(self.addresses(), ["e1000g0/dhcp"])
        self.boot_script()
        self.assertEqual(self.addresses(), ["e1000g0/dhcp"])

    def test_nic_in_another_slot(self):
        self.sh(INSTALLER.format("e1000g0"))
        self.put("links", "e1000g1:up\n")
        self.boot_script()
        self.boot_script()
        self.assertEqual(self.addresses(), ["e1000g0/dhcp", "e1000g1/dhcp"])


@unittest.skipUnless(shutil.which("bash"), "no bash")
class OneDhcpAddressBash(OneDhcpAddress):
    shell = "bash"


if __name__ == "__main__":
    unittest.main()
