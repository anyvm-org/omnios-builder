


sed 's/^PASSREQ=YES/PASSREQ=NO/' /etc/default/login > /tmp/login.new
cat /tmp/login.new >/etc/default/login
passwd -d root
rm -f /tmp/login.new


cat /etc/resolv.conf


# --- image size ---
# An inactive boot environment is the backup that `pkg install` made. Its
# snapshot was taken after the download, so it keeps the packed files that are
# gone from the running system (180 of the 851 MB of r151058-build).
beadm list | awk '$2 == "-" && $3 == "-" { print $1 }' | while read -r _be; do
    echo "Destroying inactive BE: $_be"
    beadm destroy -F "$_be" || echo "cannot destroy $_be (non-fatal, larger image)"
done

# ZFS leaves the old contents in the blocks it frees, and the export would
# compress and ship them (188 of the 927 MB of r151060-build). QEMU runs the
# build disk with discard=unmap, so a trimmed block becomes a hole in the
# image. `zpool trim` returns at once and has no -w here: poll, for at most
# 10 minutes. The blocks of a destroyed snapshot are free only a few
# transaction groups later, hence the sleep before it.
sync
sleep 15
zpool trim rpool
_i=0
while [ "$_i" -lt 120 ] && zpool status -t rpool | grep "trimmed, started" >/dev/null; do
    _i=$((_i + 1))
    sleep 5
done
zpool status -t rpool
