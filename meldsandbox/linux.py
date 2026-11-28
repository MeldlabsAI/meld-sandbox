"""Thin ctypes wrappers for Linux syscalls not exposed by the Python stdlib."""
import ctypes
import ctypes.util
import os

_libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
_libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p]
_libc.umount2.argtypes = [ctypes.c_char_p, ctypes.c_int]

MS_RDONLY = 1
MS_NOSUID = 2
MS_NODEV = 4
MS_NOEXEC = 8
MS_REMOUNT = 32
MS_BIND = 4096
MS_REC = 16384
MS_PRIVATE = 1 << 18
MNT_DETACH = 2


def _check(ret, what):
    if ret != 0:
        e = ctypes.get_errno()
        raise OSError(e, f"{what}: {os.strerror(e)}")


def mount(source, target, fstype=None, flags=0, data=None):
    enc = lambda s: s.encode() if isinstance(s, str) else s
    _check(_libc.mount(enc(source), enc(str(target)), enc(fstype), flags, enc(data)),
           f"mount {source} -> {target} ({fstype}, {data})")


def umount(target, flags=0):
    _check(_libc.umount2(str(target).encode(), flags), f"umount {target}")


def pivot_root(new_root, put_old):
    SYS_pivot_root = 155  # x86_64
    _check(_libc.syscall(SYS_pivot_root, str(new_root).encode(), str(put_old).encode()), "pivot_root")


def is_mountpoint(path) -> bool:
    path = os.path.realpath(str(path))
    with open("/proc/self/mountinfo") as f:
        for line in f:
            if line.split()[4] == path:
                return True
    return False


def mounts_under(prefix) -> list[str]:
    prefix = os.path.realpath(str(prefix))
    out = []
    with open("/proc/self/mountinfo") as f:
        for line in f:
            mp = line.split()[4]
            if mp == prefix or mp.startswith(prefix + "/"):
                out.append(mp)
    return out
