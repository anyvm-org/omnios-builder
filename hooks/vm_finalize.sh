


sed 's/^PASSREQ=YES/PASSREQ=NO/' /etc/default/login > /tmp/login.new
cat /tmp/login.new >/etc/default/login
passwd -d root
rm -f /tmp/login.new


cat /etc/resolv.conf


# --- image size ---
# ZFS leaves the old contents in the blocks it frees, and the export would
# compress and ship them (188 of the 927 MB of r151060-build). QEMU runs the
# build disk with discard=unmap, so a trimmed block becomes a hole in the
# image. `zpool trim` returns at once and has no -w here: poll, for at most
# 10 minutes.
sync
zpool trim rpool
_i=0
while [ "$_i" -lt 120 ] && zpool status -t rpool | grep "trimmed, started" >/dev/null; do
    _i=$((_i + 1))
    sleep 5
done
zpool status -t rpool
