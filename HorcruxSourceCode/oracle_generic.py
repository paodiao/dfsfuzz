# -*- coding: utf-8 -*-
"""Generic cross-client metadata oracle.

The comparison rules are a Python port of the project's Go checker:
``src/checker/conc-fs.go`` (``compareFileMetaWithDiag``/``xattrCmp``),
``src/prog/hmdfs_conflict.go`` and ``src/checker/getmetadata.h``.

Only the metadata comparison is ported; the ``symsc`` semantic checker is
not part of Horcrux.
"""
from __future__ import annotations

import errno
import os
import re
import stat
import time
import zlib
from dataclasses import dataclass, field
from typing import Dict, List, Tuple


class OracleError(RuntimeError):
    """A mount is unreadable; this is not an empty/inconsistent tree."""


FATAL_ORACLE_ERRNOS = frozenset(
    value for value in (
        getattr(errno, "ENOTCONN", None),
        getattr(errno, "EIO", None),
        getattr(errno, "ENODEV", None),
    ) if value is not None
)


def _fatal_oserror(exc: OSError) -> bool:
    return exc.errno in FATAL_ORACLE_ERRNOS


def _raise_if_fatal(exc: OSError, path: str) -> None:
    if _fatal_oserror(exc):
        raise OracleError(
            "mount became unreadable at %s: %s" % (path, exc)) from exc


NFS_SILLY_RE = re.compile(r"^\.nfs[0-9a-fA-F]{24}$")

# getmetadata.h should_filter() list (19 entries, duplicates included there
# deliberately kept here for parity).
GLUSTERFS_XATTR_SUBSTRINGS = [
    "trusted.gfid",
    "trusted.glusterfs",
    "trusted.cloudsync.",
    "trusted.ec.",
    "distribute.fix.layout",
    "trusted.distribute.migrate-data",
    "user.ftest",
    ".glusterfs_xattr_inode",
    "glusterfs.",
    "trusted.io-stats-dump",
    "user.glusterfs",
    "trusted.distribute.linkinfo",
    "trusted.gfid",
    "trusted.pgfid.",
    "trusted.gfid2path.",
    "trusted.afr",
    "trusted.cloudsync.uuid",
    "system.nfs4_acl",
    "security.selinux",
    "user.pvfs2.",
    "system.pvfs2.",
]

_listxattr = getattr(os, "listxattr", None)
_getxattr = getattr(os, "getxattr", None)


@dataclass
class FileMeta:
    mode: int
    nlink: int
    size: int
    mtime_sec: int
    checksum: int = 0
    symlink: str = ""
    xattr: Dict[str, str] = field(default_factory=dict)
    ino: int = 0


def is_nfs_silly_name(name: str) -> bool:
    return bool(NFS_SILLY_RE.match(name))


def should_filter_xattr(name: str) -> bool:
    for needle in GLUSTERFS_XATTR_SUBSTRINGS:
        if needle in name:
            return True
    return False


def read_xattrs(path: str) -> Dict[str, str]:
    if _listxattr is None:
        return {}
    try:
        names = _listxattr(path)
    except OSError as exc:
        _raise_if_fatal(exc, path)
        return {}
    result: Dict[str, str] = {}
    for name in names:
        if should_filter_xattr(name):
            continue
        value = b""
        try:
            value = _getxattr(path, name, follow_symlinks=False)
        except (OSError, TypeError) as exc:
            if isinstance(exc, OSError):
                _raise_if_fatal(exc, path)
            try:
                value = _getxattr(path, name)
            except OSError as inner:
                _raise_if_fatal(inner, path)
                value = b""
        if isinstance(value, (bytes, bytearray)):
            result[name] = bytes(value).hex()
        else:
            result[name] = str(value)
    return result


def file_checksum(path: str) -> int:
    crc = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(4096)
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
    return crc & 0xFFFFFFFF


def normalize_symlink(target: str, mount: str, rel: str,
                      all_mounts=None) -> str:
    """Make symlink targets comparable across different mount prefixes.

    Horcrux creates absolute targets using the client's own mount path.
    Without normalization the three clients would always disagree even
    though the logical link is identical.  Absolute targets under any
    configured mount are converted to mount-relative paths; relative
    targets are resolved against the link's directory.
    """
    if os.path.isabs(target):
        target_norm = os.path.normpath(target)
        # Longest prefix first: nested mount points must not shadow a
        # more specific one.
        candidates = {os.path.normpath(m) for m in (all_mounts or [])}
        candidates.add(os.path.normpath(mount))
        for mount_norm in sorted(candidates, key=len, reverse=True):
            if target_norm == mount_norm:
                return "."
            prefix = mount_norm + os.sep
            if target_norm.startswith(prefix):
                return os.path.relpath(
                    target_norm, mount_norm).replace(os.sep, "/")
        return target_norm.replace(os.sep, "/")
    parent = os.path.dirname(rel)
    resolved = os.path.normpath(os.path.join(parent, target)) if parent else os.path.normpath(target)
    return resolved.replace(os.sep, "/")


def _make_meta(path: str, mount: str, rel: str, all_mounts=None,
               dfs_type: str = ""):
    try:
        lst = os.lstat(path)
    except OSError as exc:
        _raise_if_fatal(exc, path)
        return None
    is_link = stat.S_ISLNK(lst.st_mode)
    try:
        st = lst if is_link else os.stat(path)
    except OSError as exc:
        _raise_if_fatal(exc, path)
        return None

    mode = st.st_mode
    size = st.st_size
    checksum = 0
    symlink = ""
    if stat.S_ISREG(mode):
        try:
            checksum = file_checksum(path)
        except OSError as exc:
            _raise_if_fatal(exc, path)
            checksum = 0
    if is_link:
        try:
            raw = os.readlink(path)
            symlink = normalize_symlink(raw, mount, rel, all_mounts)
            # st_size of a symlink is the raw target length.  Use the
            # normalized target length so NFS's size comparison does not
            # produce a false positive across different mount prefixes.
            size = len(os.fsencode(symlink))
        except OSError as exc:
            _raise_if_fatal(exc, path)
            symlink = ""

    return FileMeta(
        mode=mode,
        nlink=st.st_nlink,
        size=size,
        mtime_sec=int(st.st_mtime),
        checksum=checksum,
        symlink=symlink,
        xattr={} if dfs_type == "orangefs" else read_xattrs(path),
        ino=int(st.st_ino),
    )


def snapshot(mount: str, dfs_type: str, skip_root: bool = False,
             all_mounts=None) -> Dict[str, FileMeta]:
    mount = os.path.normpath(mount)
    result: Dict[str, FileMeta] = {}

    if not skip_root:
        meta = _make_meta(mount, mount, ".", all_mounts, dfs_type=dfs_type)
        if meta is None:
            raise OracleError("cannot stat mount root %s" % mount)
        result["."] = meta

    def walk(path: str, rel: str, is_root: bool = False) -> None:
        try:
            iterator = os.scandir(path)
        except OSError as exc:
            if is_root or _fatal_oserror(exc):
                raise OracleError(
                    "cannot scan mount directory %s: %s" % (path, exc)) from exc
            return
        with iterator:
            try:
                for entry in iterator:
                    child_rel = entry.name if not rel else rel + "/" + entry.name
                    try:
                        meta = _make_meta(
                            entry.path, mount, child_rel, all_mounts,
                            dfs_type=dfs_type)
                        if meta is not None:
                            result[child_rel] = meta
                        if entry.is_dir(follow_symlinks=False):
                            walk(entry.path, child_rel)
                    except OSError as exc:
                        _raise_if_fatal(exc, entry.path)
                        continue
            except OSError as exc:
                if is_root or _fatal_oserror(exc):
                    raise OracleError(
                        "cannot read mount directory %s: %s" %
                        (path, exc)) from exc
                return

    walk(mount, "", is_root=True)
    return result


def filter_nfs(snap: Dict[str, FileMeta]) -> Dict[str, FileMeta]:
    return {
        path: meta for path, meta in snap.items()
        if not NFS_SILLY_RE.match(os.path.basename(path))
    }


# ----------------------------------------------------------------------
# HMDFS conflict-name canonicalization (port of prog/hmdfs_conflict.go)
# ----------------------------------------------------------------------
_CONFLICT_FILE_SUFFIX = "_conflict_dev"
_CONFLICT_DIR_SUFFIX = "_remote_directory"


def _canonical_component(base: str) -> str:
    if not base:
        return base
    if base.endswith(_CONFLICT_DIR_SUFFIX):
        orig = base[: -len(_CONFLICT_DIR_SUFFIX)]
        return orig or base

    dot = base.rfind(".")
    digit_end = dot if dot >= 0 else len(base)
    i = digit_end - 1
    while i >= 0 and base[i].isdigit():
        i -= 1
    if i == digit_end - 1:
        return base
    digit_start = i + 1
    suffix_start = digit_start - len(_CONFLICT_FILE_SUFFIX)
    if suffix_start < 0 or base[suffix_start:digit_start] != _CONFLICT_FILE_SUFFIX:
        return base
    orig = base[:suffix_start]
    if not orig:
        return base
    return orig + base[digit_end:]


def canonical_hmdfs_name(path: str) -> str:
    if not path:
        return path
    parts = str(path).split("/")
    changed = False
    for i, part in enumerate(parts):
        canon = _canonical_component(part)
        if canon != part:
            parts[i] = canon
            changed = True
    return "/".join(parts) if changed else path


def conflict_dev_id(path: str) -> int:
    base = path.rsplit("/", 1)[-1]
    dot = base.rfind(".")
    if dot < 0:
        dot = len(base)
    i = dot - 1
    while i >= 0 and base[i].isdigit():
        i -= 1
    if i == dot - 1:
        return -1
    digit_start = i + 1
    suffix_start = digit_start - len(_CONFLICT_FILE_SUFFIX)
    if suffix_start < 0 or base[suffix_start:digit_start] != _CONFLICT_FILE_SUFFIX:
        return -1
    try:
        return int(base[digit_start:dot])
    except ValueError:
        return -1


def canonicalize_hmdfs(snap: Dict[str, FileMeta]) -> Dict[str, FileMeta]:
    if not snap:
        return snap
    out: Dict[str, FileMeta] = {}
    backups: Dict[str, Tuple[int, str, FileMeta]] = {}
    for name, meta in snap.items():
        canon = canonical_hmdfs_name(name)
        if canon == name:
            out[canon] = meta
            continue
        dev = conflict_dev_id(name)
        old = backups.get(canon)
        if old is None or (dev, name) < (old[0], old[1]):
            backups[canon] = (dev, name, meta)
    for canon, (_, _, meta) in backups.items():
        if canon not in out:
            out[canon] = meta
    return out


# ----------------------------------------------------------------------
# xattr policies
# ----------------------------------------------------------------------
def xattr_cmp(xattr1: Dict[str, str], xattr2: Dict[str, str]) -> bool:
    for name, value in xattr1.items():
        if xattr2.get(name) != value:
            return False
    return True


def _is_user_xattr(name: str) -> bool:
    if not name.startswith("user."):
        return False
    if name.startswith("user.pvfs2."):
        return False
    return name not in ("user.ftest", "user.glusterfs")


def xattr_cmp_user(xattr1: Dict[str, str], xattr2: Dict[str, str]) -> bool:
    for name, value in xattr1.items():
        if not _is_user_xattr(name):
            continue
        if xattr2.get(name) != value:
            return False
    for name in xattr2:
        if _is_user_xattr(name) and name not in xattr1:
            return False
    return True


# ----------------------------------------------------------------------
# field comparison
# ----------------------------------------------------------------------
def compare_meta(path: str, m1: FileMeta, m2: FileMeta,
                 dfs_type: str) -> Tuple[List[str], List[str]]:
    diffs: List[str] = []
    diags: List[str] = []

    if dfs_type == "hmdfs":
        if bool(m1.mode & stat.S_IFDIR) != bool(m2.mode & stat.S_IFDIR):
            return ([path + ": dirtype %o vs %o" % (
                m1.mode & stat.S_IFDIR, m2.mode & stat.S_IFDIR)], diags)
        if m1.checksum != m2.checksum:
            diffs.append("%s: checksum %d vs %d" % (path, m1.checksum, m2.checksum))
        if not xattr_cmp(m1.xattr, m2.xattr):
            diffs.append("%s: xattr differ" % path)
        return diffs, diags

    if stat.S_IFMT(m1.mode) != stat.S_IFMT(m2.mode):
        return ([path + ": type %o vs %o" % (
            stat.S_IFMT(m1.mode), stat.S_IFMT(m2.mode))], diags)

    if m1.checksum != m2.checksum:
        diffs.append("%s: checksum %d vs %d" % (path, m1.checksum, m2.checksum))

    if dfs_type in ("glusterfs", "orangefs"):
        if (m1.mode & 0o777) != (m2.mode & 0o777):
            diffs.append("%s: mode %o vs %o" % (
                path, m1.mode & 0o777, m2.mode & 0o777))
        if stat.S_ISREG(m1.mode) and m1.size != m2.size:
            diffs.append("%s: size %d vs %d" % (path, m1.size, m2.size))
        if m1.nlink != m2.nlink:
            diags.append("%s: nlink %d vs %d" % (path, m1.nlink, m2.nlink))
        if m1.mtime_sec != m2.mtime_sec:
            diags.append("%s: mtime %d vs %d" % (path, m1.mtime_sec, m2.mtime_sec))
    else:  # nfs
        if m1.nlink != m2.nlink:
            diffs.append("%s: nlink %d vs %d" % (path, m1.nlink, m2.nlink))
        if m1.mode != m2.mode:
            diffs.append("%s: mode %o vs %o" % (path, m1.mode, m2.mode))
        if m1.mtime_sec != m2.mtime_sec:
            diffs.append("%s: mtime %d vs %d" % (
                path, m1.mtime_sec, m2.mtime_sec))
        is_dir = bool(m1.mode & stat.S_IFDIR)
        if not is_dir and m1.size != m2.size:
            diffs.append("%s: size %d vs %d" % (path, m1.size, m2.size))

    if m1.symlink != m2.symlink:
        diffs.append("%s: symlink target %r vs %r" % (
            path, m1.symlink, m2.symlink))
    if dfs_type != "orangefs" and not xattr_cmp_user(m1.xattr, m2.xattr):
        diffs.append("%s: xattr differ" % path)

    return diffs, diags


def compare_snapshots(a: Dict[str, FileMeta], b: Dict[str, FileMeta],
                      dfs_type: str, label: str = "") -> Tuple[List[str], List[str]]:
    diffs: List[str] = []
    diags: List[str] = []
    if len(a) != len(b):
        diffs.append("%sfile count: %d vs %d" % (label, len(a), len(b)))
    for path, m1 in a.items():
        m2 = b.get(path)
        if m2 is None:
            diffs.append("%s%s: missing from client2" % (label, path))
            continue
        field_diffs, field_diags = compare_meta(path, m1, m2, dfs_type)
        diffs.extend(label + item for item in field_diffs)
        diags.extend(label + item for item in field_diags)
    for path in b:
        if path not in a:
            diffs.append("%s%s: missing from client1" % (label, path))
    return diffs, diags


def compare_all(snapshots: List[Dict[str, FileMeta]],
                dfs_type: str) -> Tuple[List[str], List[str]]:
    processed: List[Dict[str, FileMeta]] = []
    for snap in snapshots:
        if dfs_type == "hmdfs":
            processed.append(canonicalize_hmdfs(snap))
        elif dfs_type == "nfs":
            processed.append(filter_nfs(snap))
        else:
            processed.append(snap)

    diffs: List[str] = []
    diags: List[str] = []
    for i in range(len(processed) - 1):
        pair_diffs, pair_diags = compare_snapshots(
            processed[i], processed[i + 1], dfs_type,
            label="client%d-client%d: " % (i + 1, i + 2))
        diffs.extend(pair_diffs)
        diags.extend(pair_diags)
    return diffs, diags


def check_round(mounts: List[str], dfs_type: str, retries: int = 5,
                retry_sec: float = 10.0, settle_sec: float = 10.0,
                skip_root: bool = False):
    """Snapshot all mounts and compare adjacent clients.

    ``retries`` is the total number of checks, not the number of retries
    after the first check.  Returns ``(passed, snapshots, diffs,
    diagnostics)``.  The snapshots are raw (not canonicalized/filtered) so
    the driver can use them to rebuild the runtime tree.
    """
    retries = max(1, int(retries))
    last_snaps: List[Dict[str, FileMeta]] = []
    last_diffs: List[str] = []
    last_diags: List[str] = []

    for attempt in range(retries):
        if attempt == 0:
            if settle_sec > 0:
                time.sleep(settle_sec)
        elif retry_sec > 0:
            time.sleep(retry_sec)

        snaps = [snapshot(mount, dfs_type, skip_root=skip_root,
                          all_mounts=mounts) for mount in mounts]
        diffs, diags = compare_all(snaps, dfs_type)
        last_snaps, last_diffs, last_diags = snaps, diffs, diags
        if not diffs:
            return True, snaps, [], diags

    return False, last_snaps, last_diffs, last_diags
