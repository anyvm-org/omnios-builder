# No ssh probe of the verify boot was answered: log in on the guest's console and
# print the state of its network, before build.py kills it.
# Host-side hook, exec()'d in build.py's globals.

log("verify timeout, info usernet:\n%s" % qmon("info usernet"))
string("root")
enter()
time.sleep(10)
for command in ("dladm show-phys", "ipadm show-addr", "netstat -rn",
                "dladm show-link -s", "netstat -an -f inet",
                "ping 192.168.122.1 3", "arp -an",
                "svcs -xv", "tail -20 /var/adm/messages"):
    string("clear; " + command)
    enter()
    time.sleep(5)
    log("verify timeout, %s:\n%s" % (command, screenTextValue()))
