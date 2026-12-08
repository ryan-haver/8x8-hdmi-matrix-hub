"""
Atomic JSON file I/O with in-process and cross-process writer serialization.

Eliminates the data-corruption risk from non-atomic JSON writes (PER-01):

1. Writers to the same path are serialized twice over:

   * in-process by a per-path :class:`threading.Lock` (threads, executor
     jobs and event-loop callers all share it; it is never held across an
     ``await``, so it is safe to call from coroutines), and
   * cross-process by an OS advisory lock on a *stable* sidecar file
     (``.<name>.lock`` next to the target). Locking the target itself does
     not work because ``os.replace`` swaps the inode, and locking the unique
     temp file (the old behaviour) excludes nobody.

2. Content is written to a unique temp file in the same directory, flushed
   and fsynced, then atomically renamed over the target with ``os.replace``.
   Readers therefore see either the complete old file or the complete new
   one and never need a lock of their own.

3. On Windows ``os.replace`` (and ``open``) fail with ``PermissionError``
   while another process briefly holds the target open without
   ``FILE_SHARE_DELETE`` (other readers, AV scanners, indexers), or while the
   old file is still delete-pending. Both are retried with a short backoff.

4. On POSIX the containing directory is fsynced after the rename so the new
   directory entry survives a power loss.

Used by all persistence modules (config, scene_manager, profile_manager, etc.).

Confined storage (opt-in)
=========================
:class:`ConfinedStorage` is a capability for one directory tree. Entering it
opens the root directory without following a final link and pins that open
handle, and so the root's file identity, until it is closed. Every member
argument is then a validated relative path (see :func:`member_parts`), and
every operation walks it one component at a time from the pinned handle:

* Linux: every component, the last included, is opened with ``openat2(2)``
  relative to the parent's open descriptor with ``RESOLVE_NO_SYMLINKS``,
  ``RESOLVE_NO_MAGICLINKS``, ``RESOLVE_NO_XDEV`` and ``RESOLVE_BENEATH``, so
  the kernel refuses any symbolic link (``ELOOP``) and any mount crossing,
  bind mounts of the same device included (``EXDEV``). A rename that must not
  replace is ``renameat2(RENAME_NOREPLACE)``: the kernel refuses an existing
  destination in the same atomic step. Every directory walked from the root
  stays open for the whole operation, and immediately before every create,
  rename (for both the source and the destination chain) or removal each
  held directory of the chain, the bound root included, must be on a
  supported filesystem (below), show that only the effective user can change
  it (owned by it, no group or other write; with POSIX ACLs the group bits
  are the mask), and still be the entry its held parent names. Only that
  user (or root) can change any of those directories afterwards, so the
  chain cannot be moved out from under the bound root, and the entry
  verified on a held ``O_PATH`` descriptor is the entry the name-based
  ``renameat``/``unlinkat`` changes; a removed regular file must have no
  link left afterwards. Creating a missing root (and missing directories
  above it) is done the same way, one held directory at a time from the
  nearest existing ancestor, which the caller trusts as it names it.
* Windows: ``NtCreateFile`` with ``RootDirectory`` set to the parent's open
  handle and ``FILE_OPEN_REPARSE_POINT``, so no component follows a symbolic
  link, junction or other reparse point (a mount point is one). Renames and
  deletions are made by handle (``NtSetInformationFile``), after the handle's
  identity is verified; a rename without replace is refused by the
  filesystem in the same step.

A member that is a link or reparse point, a mount crossing, of the wrong type,
or (for files) has more than one hard link raises :class:`ConfinementError`
before anything is written through it. :func:`atomic_write_json` and
:class:`_process_lock.ProcessLock` accept the capability through a keyword;
without it they behave exactly as before.

Prerequisites, enforced when the capability is opened (it refuses to bind,
before creating anything, otherwise): Windows; or Linux 5.6+ whose kernel and
seccomp policy provide ``openat2``, with a C library exporting ``renameat2``
(glibc 2.28+) and ``fstatfs``. Other POSIX systems (macOS, the BSDs) are refused: they have no
kernel-enforced refusal of same-device mount crossings. Enforced per Linux
mutation, before it: an exclusive directory chain (above) on ext4 (the
``0xEF53`` superblock magic that the kernel's ext4 driver serves, ext2/ext3
included), the one filesystem whose local ownership and mode enforcement
this proof is validated for; any other or unidentifiable filesystem
(tmpfs, btrfs, xfs, overlayfs, NFS, SMB/CIFS, FUSE, 9p/drvfs, ...) is
refused before anything is created, renamed or removed. Reads are not
restricted. A filesystem that does not support ``RENAME_NOREPLACE`` refuses
that rename before anything is renamed. Not covered on any platform: a hostile process running
as the same effective user or as root (it holds the same authority over the
directories and the process), and ACL models other than POSIX ACLs (e.g. NFSv4).
"""
from __future__ import annotations

import errno
import json
import logging
import os
import secrets
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePath
from typing import IO, Any, NamedTuple, TypeVar

_LOG = logging.getLogger("_file_io")

_T = TypeVar("_T")

# How long a writer waits for the cross-process sidecar lock before giving up.
LOCK_TIMEOUT_SECONDS = 10.0
# Retry budget for Windows sharing violations on replace/open.
_REPLACE_RETRY_SECONDS = 2.0
_RETRY_INITIAL_DELAY = 0.002
_RETRY_MAX_DELAY = 0.05
_LOCK_POLL_INTERVAL = 0.01

# ---------------------------------------------------------------------------
# Low-level, non-blocking lock primitives on an open file object.
# Both raise BlockingIOError when the lock is held elsewhere.
# ---------------------------------------------------------------------------
if sys.platform == "win32":
    import msvcrt

    # msvcrt.locking locks a byte range starting at the current file
    # position; we always lock byte 0 (locking beyond EOF is permitted).
    _LOCK_REGION_SIZE = 1

    def _locking(fd: int, mode: int) -> None:
        pos = os.lseek(fd, 0, os.SEEK_CUR)
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, mode, _LOCK_REGION_SIZE)
        finally:
            os.lseek(fd, pos, os.SEEK_SET)

    def _lock_file_exclusive(f: IO[Any] | int) -> None:
        """Acquire an exclusive lock (non-blocking)."""
        fd = f if isinstance(f, int) else f.fileno()
        try:
            _locking(fd, msvcrt.LK_NBLCK)
        except OSError as exc:
            raise BlockingIOError(f"File is locked by another writer: {exc}") from exc

    def _lock_file_shared(f: IO[Any] | int) -> None:
        """Acquire a "shared" lock (non-blocking).

        Windows byte-range locks via msvcrt have no shared mode
        (``LK_NBRLCK`` is identical to ``LK_NBLCK``), so this is exclusive.
        """
        fd = f if isinstance(f, int) else f.fileno()
        try:
            _locking(fd, msvcrt.LK_NBRLCK)
        except OSError as exc:
            raise BlockingIOError(f"File is locked by another writer: {exc}") from exc

    def _unlock_file(f: IO[Any] | int) -> None:
        """Release the lock."""
        try:
            fd = f if isinstance(f, int) else f.fileno()
            _locking(fd, msvcrt.LK_UNLCK)
        except (OSError, ValueError):
            # Already unlocked or file closed — fine
            pass

else:
    import fcntl

    def _lock_file_exclusive(f: IO[Any] | int) -> None:
        """Acquire an exclusive lock (POSIX flock, non-blocking)."""
        fd = f if isinstance(f, int) else f.fileno()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise BlockingIOError(f"File is locked by another writer: {exc}") from exc

    def _lock_file_shared(f: IO[Any] | int) -> None:
        """Acquire a shared lock (POSIX flock, non-blocking)."""
        fd = f if isinstance(f, int) else f.fileno()
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            raise BlockingIOError(f"File is locked by another writer: {exc}") from exc

    def _unlock_file(f: IO[Any] | int) -> None:
        """Release the lock (POSIX flock)."""
        try:
            fd = f if isinstance(f, int) else f.fileno()
            fcntl.flock(fd, fcntl.LOCK_UN)
        except (OSError, ValueError):
            # Already unlocked or file closed — fine
            pass


# ---------------------------------------------------------------------------
# Writer serialization
# ---------------------------------------------------------------------------
_path_locks: dict[str, threading.Lock] = {}
_path_locks_guard = threading.Lock()


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _in_process_lock(path: Path) -> threading.Lock:
    """Return the per-path in-process writer lock (created on first use)."""
    key = _path_key(path)
    with _path_locks_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = _path_locks[key] = threading.Lock()
        return lock


def lock_path_for(path: Path | str) -> Path:
    """Return the stable sidecar lock-file path used to serialize writers of ``path``."""
    path = Path(path)
    return path.with_name(f".{path.name}.lock")


@contextmanager
def _sidecar_lock(path: Path, timeout: float, *, create: bool = True) -> Generator[None]:
    """Hold the cross-process exclusive lock on ``path``'s sidecar.

    The sidecar is never deleted: removing a lock file while others may have
    it open re-introduces the very race it exists to prevent. With
    ``create=False`` (readers) a missing or unopenable sidecar means no
    writer has ever used it, and the block runs unlocked.
    """
    try:
        fd = os.open(lock_path_for(path), os.O_RDWR | (os.O_CREAT if create else 0), 0o644)
    except OSError:
        if create:
            raise
        yield
        return
    with _holding_exclusive(fd, timeout, path):
        yield


@contextmanager
def _holding_exclusive(fd: int, timeout: float, path: Path) -> Generator[None]:
    """Wait up to ``timeout`` for the exclusive lock on ``fd``, hold it, close ``fd``."""
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                _lock_file_exclusive(fd)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out after {timeout:.1f}s waiting for write lock on {path}"
                    ) from None
                time.sleep(_LOCK_POLL_INTERVAL)
        try:
            yield
        finally:
            _unlock_file(fd)
    finally:
        os.close(fd)


def _retry_on_permission_error(op: Callable[[], _T], what: str) -> _T:
    """Run ``op``, retrying Windows sharing violations with a short backoff.

    On POSIX a PermissionError is a real permission problem and is raised
    immediately.
    """
    if sys.platform != "win32":
        return op()
    deadline = time.monotonic() + _REPLACE_RETRY_SECONDS
    delay = _RETRY_INITIAL_DELAY
    while True:
        try:
            return op()
        except PermissionError:
            if time.monotonic() >= deadline:
                _LOG.warning("Giving up on %s after %.1fs of sharing violations", what, _REPLACE_RETRY_SECONDS)
                raise
            time.sleep(delay)
            delay = min(delay * 2, _RETRY_MAX_DELAY)


def _fsync_directory(directory: Path) -> None:
    """fsync a directory so a rename inside it is durable (POSIX only)."""
    if sys.platform == "win32":
        return
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        # Some filesystems (e.g. certain network/overlay mounts) refuse this.
        pass
    finally:
        os.close(dir_fd)


def atomic_write_json(
    path: Path | str,
    data: Any,
    *,
    indent: int = 2,
    ensure_ascii: bool = False,
    lock_timeout: float = LOCK_TIMEOUT_SECONDS,
    confinement: ConfinedStorage | None = None,
) -> bool:
    """
    Atomically write JSON to a file, serialized against other writers.

    The write is atomic at the filesystem level: the file either contains the
    complete new content, or the original content. A crash mid-write cannot
    leave a partial/corrupt JSON file. Concurrent writers (threads in this
    process or other processes) are serialized; the last one to acquire the
    lock wins.

    :param path: Target file path; with ``confinement``, a member path relative
        to that capability's bound root.
    :param data: Any JSON-serializable Python object.
    :param indent: JSON indentation level (default 2).
    :param ensure_ascii: Pass-through to json.dump (default False for unicode support).
    :param lock_timeout: Seconds to wait for another process's write to finish.
    :param confinement: Optional open :class:`ConfinedStorage`. When given, the
        parent directories, the sidecar lock, the temporary file, the replace
        and the cleanup all go through it, so nothing is resolved through a
        link or outside its bound root (:class:`ConfinementError` otherwise).
    :returns: True on success.
    :raises TimeoutError: if another process holds the write lock for too long.
    :raises OSError: on filesystem errors.
    """
    if confinement is not None:
        _confined_write_json(confinement, path, data, indent, ensure_ascii, lock_timeout)
        return True
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with _in_process_lock(path), _sidecar_lock(path, lock_timeout):
        # Temp file lives in the target's directory so os.replace is a
        # same-filesystem (atomic) rename.
        fd, tmp_path_str = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_path_str)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=indent, ensure_ascii=ensure_ascii)
                f.flush()
                os.fsync(f.fileno())
            _retry_on_permission_error(lambda: os.replace(tmp_path, path), f"replace of {path}")
        except BaseException:
            # Clean up the temp file on any failure
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        _fsync_directory(path.parent)
    return True


def atomic_read_json(path: Path | str, default: Any = None) -> Any:
    """
    Read JSON written by :func:`atomic_write_json`.

    Writers only ever swap in a complete file with an atomic rename, so a
    reader sees either the old or the new content and needs no lock for
    consistency. On Windows, however, an open read handle makes the writer's
    ``os.replace`` fail, so readers there queue behind writers (same
    in-process and sidecar locks) to avoid starving them; a transient
    sharing violation (e.g. a third-party handle) is retried.

    :param path: Source file path.
    :param default: Value to return if the file doesn't exist.
    :returns: Parsed JSON content, or default if file is missing.
    :raises: json.JSONDecodeError if the file is corrupt.
    :raises: OSError on filesystem errors.
    """
    path = Path(path)

    def _read() -> Any:
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    try:
        if sys.platform == "win32":
            with _in_process_lock(path), _sidecar_lock(path, LOCK_TIMEOUT_SECONDS, create=False):
                return _retry_on_permission_error(_read, f"read of {path}")
        return _read()
    except FileNotFoundError:
        return default


# ---------------------------------------------------------------------------
# Confined storage (see the module docstring)
# ---------------------------------------------------------------------------
#: A member path: "a/b" (forward slashes only), a relative PurePath, or parts.
Member = str | PurePath | tuple[str, ...]
#: (st_dev, st_ino) of an open handle or a no-follow inspection.
Identity = tuple[int, int]

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_RESERVED_MEMBER_NAMES = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$", "clock$"}
    | {f"com{i}" for i in range(10)}
    | {f"lpt{i}" for i in range(10)}
)
_FORBIDDEN_MEMBER_CHARS = frozenset('/\\:*?"<>|')
_MAX_MEMBER_NAME = 255
_PURPOSES = ("read", "create", "lock")


class ConfinementError(OSError):
    """A member is not a plain, contained entry, or containment cannot be proven.

    Raised before anything is written through the offending entry.
    """

    def __init__(self, where: object, reason: str) -> None:
        super().__init__(f"{where}: {reason}")
        self.where = str(where)
        self.reason = reason


def file_identity(st: os.stat_result) -> Identity:
    """The identity :class:`ConfinedStorage` compares: (st_dev, st_ino)."""
    return (st.st_dev, st.st_ino)


def is_link_stat(st: os.stat_result) -> bool:
    """A symbolic link or any Windows reparse point (junction, mount point, placeholder)."""
    return stat.S_ISLNK(st.st_mode) or bool((getattr(st, "st_file_attributes", 0) or 0) & _REPARSE_POINT)


def member_parts(member: Member, *, allow_root: bool = False) -> tuple[str, ...]:
    """Validate a member path and return its components.

    A member is strictly relative and contained: every component is a plain
    name, not ``.``/``..``, with no separator, drive, stream (``:``), wildcard,
    control character or trailing dot/space, and not a Windows device name
    (checked on every platform). The root itself (no components) is allowed
    only where ``allow_root`` says so.
    """
    if isinstance(member, tuple):
        parts = member
    elif isinstance(member, PurePath):
        if member.anchor:
            raise ConfinementError(member, "is not a relative member path")
        parts = member.parts
    elif isinstance(member, str):
        if "\\" in member:
            raise ConfinementError(member, "member paths use forward slashes only")
        parts = tuple(member.split("/")) if member else ()
    else:
        raise TypeError(f"member must be str, PurePath or tuple, not {type(member).__name__}")
    if not parts and not allow_root:
        raise ConfinementError(member, "names no member")
    for part in parts:
        if (
            not isinstance(part, str)
            or not part
            or part in (".", "..")
            or len(part) > _MAX_MEMBER_NAME
            or part[-1] in ". "
            or any(ch in _FORBIDDEN_MEMBER_CHARS or ord(ch) < 0x20 for ch in part)
            or part.split(".", 1)[0].rstrip(" ").lower() in _RESERVED_MEMBER_NAMES
        ):
            raise ConfinementError(member, f"component {part!r} is not a plain contained name")
    return parts


def _member_problem(st: os.stat_result, kind: str) -> str | None:
    """Why an opened or inspected member is not a plain ``kind`` (None when it is)."""
    if is_link_stat(st):
        return "is a link or reparse point"
    if kind == "dir":
        return None if stat.S_ISDIR(st.st_mode) else "is not a directory"
    if not stat.S_ISREG(st.st_mode):
        return "is not a regular file"
    if st.st_nlink != 1:
        return "has other hard links"
    return None


class _Held(NamedTuple):
    """Open handles on a walked directory chain, all held for one operation.

    ``fds[0]`` is where the walk started (the bound root), ``fds[-1]`` the
    directory being operated in, and ``names[i]`` the entry of ``fds[i + 1]``
    in ``fds[i]``.
    """

    fds: tuple[int, ...]
    names: tuple[str, ...]

    @property
    def fd(self) -> int:
        return self.fds[-1]


if sys.platform == "win32":
    import ctypes
    import msvcrt
    import struct
    from ctypes import wintypes

    _ntdll = ctypes.WinDLL("ntdll")
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _UnicodeString(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    class _ObjectAttributes(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.ULONG),
            ("RootDirectory", wintypes.HANDLE),
            ("ObjectName", ctypes.POINTER(_UnicodeString)),
            ("Attributes", wintypes.ULONG),
            ("SecurityDescriptor", ctypes.c_void_p),
            ("SecurityQualityOfService", ctypes.c_void_p),
        ]

    class _IoStatusBlock(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

    _NtCreateFile = _ntdll.NtCreateFile
    _NtCreateFile.restype = ctypes.c_long
    _NtCreateFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.ULONG,
        ctypes.POINTER(_ObjectAttributes),
        ctypes.POINTER(_IoStatusBlock),
        ctypes.c_void_p,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
    ]
    _NtSetInformationFile = _ntdll.NtSetInformationFile
    _NtSetInformationFile.restype = ctypes.c_long
    _NtSetInformationFile.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_IoStatusBlock),
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.c_int,
    ]
    _RtlNtStatusToDosError = _ntdll.RtlNtStatusToDosError
    _RtlNtStatusToDosError.restype = wintypes.ULONG
    _RtlNtStatusToDosError.argtypes = [ctypes.c_long]
    _CreateFileW = _kernel32.CreateFileW
    _CreateFileW.restype = wintypes.HANDLE
    _CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _GetFileInformationByHandleEx = _kernel32.GetFileInformationByHandleEx
    _GetFileInformationByHandleEx.restype = wintypes.BOOL
    _GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.restype = wintypes.BOOL
    _CloseHandle.argtypes = [wintypes.HANDLE]

    _INVALID_HANDLE = wintypes.HANDLE(-1).value
    _DELETE = 0x00010000
    _SYNCHRONIZE = 0x00100000
    _FILE_LIST_DIRECTORY = 0x0001
    _FILE_TRAVERSE = 0x0020
    _FILE_READ_ATTRIBUTES = 0x0080
    _FILE_GENERIC_READ = 0x00120089
    _FILE_GENERIC_WRITE = 0x00120116
    _SHARE_RW = 0x1 | 0x2
    _SHARE_ALL = _SHARE_RW | 0x4
    _FILE_OPEN, _FILE_CREATE, _FILE_OPEN_IF = 1, 2, 3
    _FILE_DIRECTORY_FILE = 0x0001
    _FILE_SYNCHRONOUS_IO_NONALERT = 0x0020
    _FILE_NON_DIRECTORY_FILE = 0x0040
    _FILE_OPEN_REPARSE_POINT = 0x00200000
    _OBJ_CASE_INSENSITIVE = 0x40
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_RENAME_INFORMATION = 10
    _FILE_DISPOSITION_INFORMATION = 13
    _FILE_FULL_DIRECTORY_INFO = 14
    _FILE_FULL_DIRECTORY_RESTART_INFO = 15
    _ERROR_NO_MORE_FILES = 18
    _DIR_ACCESS = _FILE_LIST_DIRECTORY | _FILE_TRAVERSE | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE

    def _confinement_unavailable() -> str | None:
        return None

    def _nt_error(status: int, name: str) -> OSError:
        code = _RtlNtStatusToDosError(status)
        return OSError(0, ctypes.FormatError(code).strip(), name, code)

    def _handle_fd(handle: int) -> int:
        try:
            return msvcrt.open_osfhandle(handle, 0)
        except BaseException:
            _CloseHandle(handle)
            raise

    def _nt_open(parent_fd: int, name: str, access: int, share: int, disposition: int, options: int) -> int:
        """``NtCreateFile`` of one component relative to an open directory handle; never follows a reparse point."""
        encoded = name.encode("utf-16-le", "surrogatepass")
        buffer = ctypes.create_string_buffer(encoded, len(encoded) + 2)
        object_name = _UnicodeString(len(encoded), len(encoded) + 2, ctypes.addressof(buffer))
        attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes),
            msvcrt.get_osfhandle(parent_fd),
            ctypes.pointer(object_name),
            _OBJ_CASE_INSENSITIVE,
            None,
            None,
        )
        handle = wintypes.HANDLE()
        status = _NtCreateFile(
            ctypes.byref(handle),
            access | _SYNCHRONIZE | _FILE_READ_ATTRIBUTES,
            ctypes.byref(attributes),
            ctypes.byref(_IoStatusBlock()),
            None,
            _FILE_ATTRIBUTE_NORMAL,
            share,
            disposition,
            options | _FILE_SYNCHRONOUS_IO_NONALERT | _FILE_OPEN_REPARSE_POINT,
            None,
            0,
        )
        if status < 0:
            raise _nt_error(status, name)
        return _handle_fd(handle.value)

    def _nt_set_information(fd: int, info: ctypes.Structure | ctypes.c_ubyte, info_class: int, name: str) -> None:
        status = _NtSetInformationFile(
            msvcrt.get_osfhandle(fd),
            ctypes.byref(_IoStatusBlock()),
            ctypes.byref(info),
            ctypes.sizeof(info),
            info_class,
        )
        if status < 0:
            raise _nt_error(status, name)

    def _os_open_root(path: str) -> int:
        handle = _CreateFileW(
            path,
            _DIR_ACCESS,
            _SHARE_ALL,
            None,
            3,  # OPEN_EXISTING
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle in (None, _INVALID_HANDLE):
            code = ctypes.get_last_error()
            raise OSError(0, ctypes.FormatError(code).strip(), path, code)
        return _handle_fd(handle)

    def _os_open_dir(parent_fd: int, name: str) -> int:
        return _nt_open(parent_fd, name, _DIR_ACCESS, _SHARE_ALL, _FILE_OPEN, _FILE_DIRECTORY_FILE)

    def _os_lstat(parent_fd: int, name: str) -> os.stat_result:
        fd = _nt_open(parent_fd, name, _FILE_READ_ATTRIBUTES, _SHARE_ALL, _FILE_OPEN, 0)
        try:
            return os.fstat(fd)
        finally:
            os.close(fd)

    def _os_open_file(held: _Held, name: str, purpose: str, mode: int) -> int:
        parent_fd = held.fd
        if purpose == "read":
            return _nt_open(parent_fd, name, _FILE_GENERIC_READ, _SHARE_ALL, _FILE_OPEN, 0)
        if purpose == "create":
            access = _FILE_GENERIC_READ | _FILE_GENERIC_WRITE
            return _nt_open(parent_fd, name, access, _SHARE_ALL, _FILE_CREATE, _FILE_NON_DIRECTORY_FILE)
        # "lock": like os.open(O_RDWR | O_CREAT): no FILE_SHARE_DELETE, so the
        # name cannot be deleted or replaced while the lock handle is open.
        access = _FILE_GENERIC_READ | _FILE_GENERIC_WRITE
        return _nt_open(parent_fd, name, access, _SHARE_RW, _FILE_OPEN_IF, 0)

    def _os_mkdir(held: _Held, name: str, mode: int) -> None:
        os.close(_nt_open(held.fd, name, _DIR_ACCESS, _SHARE_ALL, _FILE_CREATE, _FILE_DIRECTORY_FILE))

    def _os_create_root(root: Path, mode: int) -> int | None:
        """Create a missing root (and missing parents, the caller's trust boundary) by path; bind nothing."""
        try:
            os.mkdir(root, mode)
        except FileExistsError:
            return None  # whatever is there is checked, never followed, by the open
        except FileNotFoundError:
            root.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.mkdir(root, mode)
            except FileExistsError:
                pass
        return None

    def _os_listdir(fd: int) -> list[str]:
        handle = msvcrt.get_osfhandle(fd)
        buffer = ctypes.create_string_buffer(64 * 1024)
        base = ctypes.addressof(buffer)
        names: list[str] = []
        info_class = _FILE_FULL_DIRECTORY_RESTART_INFO
        while True:
            if not _GetFileInformationByHandleEx(handle, info_class, buffer, len(buffer)):
                code = ctypes.get_last_error()
                if code == _ERROR_NO_MORE_FILES:
                    return names
                raise OSError(0, ctypes.FormatError(code).strip(), None, code)
            info_class = _FILE_FULL_DIRECTORY_INFO
            offset = 0
            while True:
                # FILE_FULL_DIR_INFO: NextEntryOffset @0, FileNameLength @60, FileName @68.
                (next_offset,) = struct.unpack_from("<I", buffer, offset)
                (name_length,) = struct.unpack_from("<I", buffer, offset + 60)
                name = ctypes.string_at(base + offset + 68, name_length).decode("utf-16-le", "surrogatepass")
                if name not in (".", ".."):
                    names.append(name)
                if not next_offset:
                    break
                offset += next_offset

    def _open_for_change(parent_fd: int, name: str) -> int:
        # No directory/non-directory option: the caller's check decides the type,
        # so a link of either kind is reported as a link, not as an access error.
        return _nt_open(parent_fd, name, _DELETE, _SHARE_ALL, _FILE_OPEN, 0)

    def _os_rename(
        src_held: _Held, src: str, dst_held: _Held, dst: str, replace: bool, check: Callable[[os.stat_result], None]
    ) -> None:
        dst_parent = dst_held.fd
        fd = _open_for_change(src_held.fd, src)
        try:
            check(os.fstat(fd))  # the handle being renamed is the verified entry
            encoded = dst.encode("utf-16-le", "surrogatepass")

            class _RenameInformation(ctypes.Structure):
                _fields_ = [
                    ("ReplaceIfExists", wintypes.ULONG),
                    ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.ULONG),
                    ("FileName", ctypes.c_ubyte * (len(encoded) + 2)),
                ]

            info = _RenameInformation(1 if replace else 0, msvcrt.get_osfhandle(dst_parent), len(encoded))
            ctypes.memmove(info.FileName, encoded, len(encoded))  # UTF-16 contains NUL bytes
            _nt_set_information(fd, info, _FILE_RENAME_INFORMATION, dst)
        finally:
            os.close(fd)

    def _os_remove(held: _Held, name: str, kind: str, check: Callable[[os.stat_result], None]) -> None:
        fd = _open_for_change(held.fd, name)
        try:
            check(os.fstat(fd))  # the handle being deleted is the verified entry
            _nt_set_information(fd, ctypes.c_ubyte(1), _FILE_DISPOSITION_INFORMATION, name)
        finally:
            os.close(fd)  # the entry is removed when the last handle closes

    def _os_fsync_dir(fd: int) -> None:
        return  # Windows has no directory sync

    def _refused_walk(exc: OSError) -> bool:
        return isinstance(exc, NotADirectoryError)

else:
    # POSIX confinement is Linux-only (see the module docstring): every member
    # open goes through openat2(2), renames that must not replace go through
    # renameat2(2), and every mutation first proves on the held parent
    # descriptor that only the effective user can change that directory.
    import ctypes

    _NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
    _DIRECTORY = getattr(os, "O_DIRECTORY", 0)
    _CLOEXEC = getattr(os, "O_CLOEXEC", 0)
    _O_PATH = getattr(os, "O_PATH", 0)
    _NONBLOCK = getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
    _LINK_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK, errno.ENOTDIR})
    _SYS_OPENAT2 = 437  # one number on every Linux architecture except alpha
    # RESOLVE_NO_XDEV | RESOLVE_NO_MAGICLINKS | RESOLVE_NO_SYMLINKS | RESOLVE_BENEATH:
    # the kernel refuses any mount crossing (bind mounts on the same device
    # included) with EXDEV and any symbolic link with ELOOP, for every
    # component including the last.
    _RESOLVE = 0x01 | 0x02 | 0x04 | 0x08
    _RENAME_NOREPLACE = 1
    _GROUP_OTHER_WRITE = stat.S_IWGRP | stat.S_IWOTH
    # The only filesystem whose ownership/mode enforcement the exclusive-chain
    # proof is validated on: the superblock magic of the kernel's ext4 driver
    # (which also serves ext2/ext3). Anything else, or anything unidentified,
    # is refused before a mutation.
    _SUPPORTED_FILESYSTEMS = {0xEF53: "ext4"}
    # Larger than any architecture's struct statfs; f_type is its first word.
    _STATFS_BUFFER_SIZE = 512

    class _OpenHow(ctypes.Structure):
        _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64)]

    def _libc_calls() -> tuple[Any, Any, Any]:
        """``syscall``, ``renameat2`` and ``fstatfs`` from the running C library (None where absent)."""
        if not sys.platform.startswith("linux") or os.uname().machine.startswith("alpha"):
            return None, None, None
        try:
            libc = ctypes.CDLL(None, use_errno=True)
        except OSError:
            return None, None, None
        syscall = getattr(libc, "syscall", None)
        renameat2 = getattr(libc, "renameat2", None)  # glibc 2.28+
        fstatfs = getattr(libc, "fstatfs", None)
        if syscall is not None:
            syscall.restype = ctypes.c_long
        if renameat2 is not None:
            renameat2.restype = ctypes.c_int
            renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        if fstatfs is not None:
            fstatfs.restype = ctypes.c_int
            fstatfs.argtypes = [ctypes.c_int, ctypes.c_void_p]
        return syscall, renameat2, fstatfs

    _syscall, _renameat2, _fstatfs = _libc_calls()

    def _call_openat2(dir_fd: int, name: bytes, how: _OpenHow, size: int) -> int:
        return int(
            _syscall(
                ctypes.c_long(_SYS_OPENAT2),
                ctypes.c_long(dir_fd),
                ctypes.c_char_p(name),
                ctypes.byref(how),
                ctypes.c_size_t(size),
            )
        )

    def _openat2_available() -> bool:
        """Probe without touching any file: a too-small ``open_how`` is EINVAL only where openat2 exists."""
        if _syscall is None:
            return False
        if _call_openat2(-100, b".", _OpenHow(0, 0, 0), 0) >= 0:
            return False  # unreachable on a real kernel; never trust it
        return ctypes.get_errno() == errno.EINVAL  # ENOSYS: old kernel; EPERM/ENOSYS: seccomp

    def _confinement_unavailable() -> str | None:
        if not sys.platform.startswith("linux"):
            return f"{sys.platform} has no openat2(RESOLVE_NO_XDEV), so a mount crossing cannot be refused"
        if not (_NOFOLLOW and _DIRECTORY and _O_PATH):
            return "this platform has no O_NOFOLLOW/O_DIRECTORY/O_PATH"
        needed = (os.mkdir, os.rename, os.unlink, os.rmdir)
        if not all(f in os.supports_dir_fd for f in needed) or os.listdir not in os.supports_fd:
            return "this platform has no dir_fd-relative operations"
        if not _openat2_available():
            return "the kernel (or its seccomp policy) provides no openat2; Linux 5.6+ is required"
        if _renameat2 is None:
            return "the C library has no renameat2 (glibc 2.28+), so a no-replace rename cannot be atomic"
        if _fstatfs is None:
            return "the C library has no fstatfs, so a directory's filesystem cannot be identified"
        return None

    def _filesystem_type(fd: int) -> int | None:
        """The superblock magic (``f_type``) of the filesystem holding ``fd``; None when unidentifiable."""
        if _fstatfs is None:
            return None
        buffer = ctypes.create_string_buffer(_STATFS_BUFFER_SIZE)
        if _fstatfs(fd, buffer) != 0:
            return None
        # f_type is the first member (a C long on glibc and musl for the common
        # architectures). A layout where it is narrower reads as another value
        # and is refused, never accepted.
        return int(ctypes.c_long.from_buffer(buffer).value)

    def _require_supported_filesystem(fd: int, name: str) -> None:
        magic = _filesystem_type(fd)
        if magic not in _SUPPORTED_FILESYSTEMS:
            found = "an unidentifiable filesystem" if magic is None else f"filesystem type {magic & 0xFFFFFFFF:#x}"
            raise ConfinementError(
                name,
                f"its directory is on {found}; ownership and permission semantics are proven only on "
                f"{', '.join(sorted(_SUPPORTED_FILESYSTEMS.values()))}",
            )

    def _openat2(parent_fd: int, name: str, flags: int, mode: int = 0) -> int:
        """Open one component of an open directory; never through a link, never across a mount."""
        how = _OpenHow(flags | _CLOEXEC, mode if flags & os.O_CREAT else 0, _RESOLVE)
        fd = _call_openat2(parent_fd, os.fsencode(name), how, ctypes.sizeof(how))
        if fd < 0:
            code = ctypes.get_errno()
            if code == errno.EXDEV:
                raise ConfinementError(name, "is a mount point; crossing it would leave the bound filesystem")
            raise OSError(code, os.strerror(code), name)
        return fd

    def _require_authority(held: _Held, name: str) -> None:
        """Refuse unless only the effective user can change any directory of the held chain.

        Checked on the held descriptors themselves, immediately before the
        mutation of ``name`` in ``held.fd``, for every directory from where
        the walk started (the bound root) down to the one being changed:

        1. each is on a supported filesystem, where the kernel enforces the
           local owner and mode that step 2 reads;
        2. each is owned by the effective user and has no group or other
           write. The kernel checks write permission on a directory at the
           time of every create, rename and unlink, and only its owner (here
           the effective user) or root can change its mode or owner, so no
           other account can change its entries from now on. With POSIX ACLs
           the group bits are the ACL mask, so clear group write also denies
           every named ACL entry;
        3. each held directory is still the entry its held parent names
           (inspected without following a link or crossing a mount). After
           step 2 no other account can move it, so the directory being
           changed stays beneath the bound root for the mutation.
        """
        euid = os.geteuid()
        stats = []
        for fd in held.fds:
            _require_supported_filesystem(fd, name)
            st = os.fstat(fd)
            if st.st_uid != euid or st.st_mode & _GROUP_OTHER_WRITE:
                raise ConfinementError(
                    name, "its directory is not owned by the effective user or is writable by group or others"
                )
            stats.append(st)
        for parent_fd, child, held_st in zip(held.fds[:-1], held.names, stats[1:], strict=True):
            try:
                entry: os.stat_result | None = _os_lstat(parent_fd, child)
            except ConfinementError:
                raise
            except OSError as exc:
                if not isinstance(exc, FileNotFoundError) and exc.errno not in _LINK_ERRNOS:
                    raise
                entry = None
            if entry is None or file_identity(entry) != file_identity(held_st):
                raise ConfinementError(name, f"its directory chain changed: {child!r} is no longer the held directory")

    def _os_open_root(path: str) -> int:
        return os.open(path, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC)

    def _os_open_dir(parent_fd: int, name: str) -> int:
        return _openat2(parent_fd, name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW)

    def _os_lstat(parent_fd: int, name: str) -> os.stat_result:
        fd = _openat2(parent_fd, name, _O_PATH | _NOFOLLOW)  # a link yields the link itself
        try:
            return os.fstat(fd)
        finally:
            os.close(fd)

    def _os_open_file(held: _Held, name: str, purpose: str, mode: int) -> int:
        if purpose == "read":
            flags = os.O_RDONLY | _NONBLOCK
        else:
            _require_authority(held, name)
            if purpose == "create":
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            else:
                flags = os.O_RDWR | os.O_CREAT | _NONBLOCK
        return _openat2(held.fd, name, flags | _NOFOLLOW, mode)

    def _os_mkdir(held: _Held, name: str, mode: int) -> None:
        parent_fd = held.fd
        try:
            _require_authority(held, name)
        except ConfinementError as refusal:
            try:
                _os_lstat(parent_fd, name)
            except FileNotFoundError:
                raise refusal from None
            # Nothing to create: report the existing entry as plain mkdir does.
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), name) from None
        os.mkdir(name, mode, dir_fd=parent_fd)
        st = _os_lstat(parent_fd, name)
        if stat.S_ISDIR(st.st_mode) and st.st_mode & _GROUP_OTHER_WRITE:
            # Created by this call in a directory only this user can change:
            # take it back rather than leave a directory that later refuses.
            os.rmdir(name, dir_fd=parent_fd)
            raise ConfinementError(name, "would be writable by group or others (check mode and umask)")

    def _os_create_root(root: Path, mode: int) -> int | None:
        """Create a missing root through held directories and return its open handle.

        The nearest existing ancestor of ``root`` is opened as the caller
        names it (the caller's trust boundary). Each missing directory below
        it, the root last, is then created relative to the held chain only
        after :func:`_require_authority` proves that chain, and is opened
        without following a link or crossing a mount before the next step.
        Returns None, having created nothing, when the root already exists:
        the regular open checks it without following it.
        """
        try:
            os.lstat(root)
            return None  # nothing to create (a link or mount point included): never followed or crossed here
        except FileNotFoundError:
            pass
        missing: list[str] = []
        path = root
        while True:
            parent = path.parent
            if parent == path:
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), os.fspath(root))
            missing.append(path.name)
            try:
                start = os.open(parent, _O_PATH | _DIRECTORY | _CLOEXEC)
                break
            except FileNotFoundError:
                path = parent
        missing.reverse()
        fds: list[int] = [start]
        names: list[str] = []
        try:
            for index, name in enumerate(missing):
                held = _Held(tuple(fds), tuple(names))
                last = index == len(missing) - 1
                try:
                    _os_mkdir(held, name, mode)
                except FileExistsError:
                    if last:
                        return None
                try:
                    child = _openat2(held.fd, name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW)
                except OSError as exc:
                    if exc.errno in _LINK_ERRNOS:
                        raise ConfinementError(
                            parent.joinpath(*missing[: index + 1]), "is not a plain directory"
                        ) from exc
                    raise
                fds.append(child)
                names.append(name)
                problem = _member_problem(os.fstat(child), "dir")
                if problem is not None:
                    raise ConfinementError(parent.joinpath(*missing[: index + 1]), problem)
            return fds.pop()
        finally:
            for fd in fds:
                os.close(fd)

    def _os_listdir(fd: int) -> list[str]:
        return os.listdir(fd)

    def _rename_noreplace(src_parent: int, src: str, dst_parent: int, dst: str) -> None:
        result = _renameat2(src_parent, os.fsencode(src), dst_parent, os.fsencode(dst), _RENAME_NOREPLACE)
        if result == 0:
            return
        code = ctypes.get_errno()
        if code in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            # Nothing was renamed: this filesystem cannot refuse a destination atomically.
            raise ConfinementError(dst, "this filesystem does not support an atomic no-replace rename")
        raise OSError(code, os.strerror(code), dst)

    def _os_rename(
        src_held: _Held, src: str, dst_held: _Held, dst: str, replace: bool, check: Callable[[os.stat_result], None]
    ) -> None:
        # Both chains, source and destination, are proven first. The entry is
        # identified on a held O_PATH descriptor (no link, no mount crossing).
        # Without replace, renameat2(RENAME_NOREPLACE) makes the kernel refuse
        # any existing destination in the same atomic step.
        src_parent, dst_parent = src_held.fd, dst_held.fd
        _require_authority(src_held, src)
        _require_authority(dst_held, dst)
        fd = _openat2(src_parent, src, _O_PATH | _NOFOLLOW)
        try:
            check(os.fstat(fd))
            if replace:
                os.replace(src, dst, src_dir_fd=src_parent, dst_dir_fd=dst_parent)
            else:
                _rename_noreplace(src_parent, src, dst_parent, dst)
        finally:
            os.close(fd)

    def _os_remove(held: _Held, name: str, kind: str, check: Callable[[os.stat_result], None]) -> None:
        # Exclusive authority: only the effective user can change the held
        # chain, so the name verified on the held descriptor is the name
        # removed. A regular file (exactly one link when verified) must then
        # have no link left; anything else means another name was removed.
        parent_fd = held.fd
        _require_authority(held, name)
        fd = _openat2(parent_fd, name, _O_PATH | _NOFOLLOW)
        try:
            check(os.fstat(fd))
            (os.rmdir if kind == "dir" else os.unlink)(name, dir_fd=parent_fd)
            if kind != "dir" and os.fstat(fd).st_nlink != 0:
                raise ConfinementError(name, "the removed name was not the verified entry")
        finally:
            os.close(fd)

    def _os_fsync_dir(fd: int) -> None:
        try:
            os.fsync(fd)
        except OSError:
            pass  # some network/overlay filesystems refuse a directory fsync

    def _refused_walk(exc: OSError) -> bool:
        return exc.errno in _LINK_ERRNOS


class ConfinedStorage:
    """A capability for the directory tree under one bound root.

    Use as a context manager (or :meth:`open`/:meth:`close`). While open it
    holds a no-follow handle on the root, so every member operation resolves
    inside the directory whose identity was verified on entry, even if the
    root's path is renamed or replaced afterwards. See the module docstring
    for the per-platform mechanism. ``create`` creates the root (and missing
    parents above it, which are the caller's trust boundary) when absent; an
    existing root is never created through or followed if it is a link. On
    Linux that creation starts from the nearest existing ancestor, is made
    through held directories under the same proof as every member mutation
    (refused, creating nothing, where that ancestor is not exclusive to the
    effective user or not on ext4), and binds the very directory it created.
    """

    def __init__(self, root: Path | str, *, create: bool = False, mode: int = 0o777) -> None:
        self.root = Path(root)
        self._create = create
        self._mode = mode
        self._fd: int | None = None
        self.identity: Identity | None = None

    # -- lifetime ----------------------------------------------------------------

    def open(self) -> ConfinedStorage:
        if self._fd is not None:
            raise RuntimeError("ConfinedStorage is already open")
        reason = _confinement_unavailable()
        if reason is not None:
            raise ConfinementError(self.root, f"containment cannot be proven: {reason}")
        fd = self._create_root() if self._create else None
        if fd is None:
            try:
                fd = _os_open_root(os.fspath(self.root))
            except OSError as exc:
                if _refused_walk(exc):
                    raise ConfinementError(self.root, "root is not a plain directory") from exc
                raise
        try:
            st = os.fstat(fd)
            problem = _member_problem(st, "dir")
            if problem is not None:
                raise ConfinementError(self.root, f"root {problem}")
        except BaseException:
            os.close(fd)
            raise
        self._fd, self.identity = fd, file_identity(st)
        return self

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def __enter__(self) -> ConfinedStorage:
        return self.open()

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _create_root(self) -> int | None:
        """Create a missing root; return its open handle when that creation bound it (Linux), else None."""
        return _os_create_root(self.root, self._mode)

    # -- walking -------------------------------------------------------------------

    def _root_fd(self) -> int:
        if self._fd is None:
            raise ConfinementError(self.root, "is not bound (use ConfinedStorage as a context manager)")
        return self._fd

    def display(self, member: Member) -> Path:
        """The member's path for messages only; never used for an operation."""
        return self.root.joinpath(*member_parts(member, allow_root=True))

    @contextmanager
    def _parent(self, parts: tuple[str, ...]) -> Iterator[_Held]:
        """Yield the held chain from the root to the directory holding ``parts[-1]``, walked without following links.

        Every directory of the chain stays open until the block ends, so a
        mutation can prove authority over all of them (Linux).
        """
        fds = [self._root_fd()]
        owned: list[int] = []
        try:
            for index, part in enumerate(parts[:-1]):
                try:
                    child = _os_open_dir(fds[-1], part)
                except OSError as exc:
                    if _refused_walk(exc):
                        raise ConfinementError(self.display(parts[: index + 1]), "is not a plain directory") from exc
                    raise
                owned.append(child)
                fds.append(child)
                problem = _member_problem(os.fstat(child), "dir")
                if problem is not None:
                    raise ConfinementError(self.display(parts[: index + 1]), problem)
            yield _Held(tuple(fds), parts[:-1])
        finally:
            for fd in owned:
                os.close(fd)

    @contextmanager
    def _directory(self, member: Member) -> Iterator[int]:
        """Yield an open handle on a contained directory (the root when ``member`` is empty)."""
        parts = member_parts(member, allow_root=True)
        if not parts:
            yield self._root_fd()
            return
        with self._parent(parts) as held:
            try:
                fd = _os_open_dir(held.fd, parts[-1])
            except OSError as exc:
                if _refused_walk(exc):
                    raise ConfinementError(self.display(parts), "is not a plain directory") from exc
                raise
            try:
                problem = _member_problem(os.fstat(fd), "dir")
                if problem is not None:
                    raise ConfinementError(self.display(parts), problem)
                yield fd
            finally:
                os.close(fd)

    def _checker(self, parts: tuple[str, ...], kind: str, expect: Identity | None) -> Callable[[os.stat_result], None]:
        def check(st: os.stat_result) -> None:
            problem = _member_problem(st, kind)
            if problem is None and expect is not None and file_identity(st) != expect:
                problem = "is not the entry this operation verified"
            if problem is not None:
                raise ConfinementError(self.display(parts), problem)

        return check

    # -- operations ----------------------------------------------------------------

    def lstat(self, member: Member = ()) -> os.stat_result | None:
        """Inspect a member without following it; None when it (or a parent) is absent."""
        parts = member_parts(member, allow_root=True)
        if not parts:
            return os.fstat(self._root_fd())
        try:
            with self._parent(parts) as held:
                return _os_lstat(held.fd, parts[-1])
        except FileNotFoundError:
            return None

    def open_file(self, member: Member, purpose: str, *, mode: int = 0o644) -> int:
        """Open a contained regular file and return a descriptor the caller closes.

        ``purpose`` is ``"read"`` (must exist), ``"create"`` (exclusive: never
        opens an existing entry, link or not) or ``"lock"`` (open or create for
        reading and writing, without truncating). The opened handle must be a
        regular file with exactly one link, otherwise it is closed and
        :class:`ConfinementError` is raised before any byte is written.
        """
        if purpose not in _PURPOSES:
            raise ValueError(f"purpose must be one of {_PURPOSES}")
        parts = member_parts(member)
        with self._parent(parts) as held:
            try:
                fd = _os_open_file(held, parts[-1], purpose, mode)
            except OSError as exc:
                if sys.platform != "win32" and exc.errno in (errno.ELOOP, errno.EMLINK):
                    raise ConfinementError(self.display(parts), "is a link or reparse point") from exc
                raise
        try:
            problem = _member_problem(os.fstat(fd), "file")
            if problem is not None:
                raise ConfinementError(self.display(parts), problem)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def mkdir(self, member: Member, mode: int = 0o777) -> None:
        """Create one contained directory; FileExistsError if anything (even a link) has the name."""
        parts = member_parts(member)
        with self._parent(parts) as held:
            _os_mkdir(held, parts[-1], mode)

    def makedirs(self, member: Member, mode: int = 0o777) -> None:
        """Create every missing directory of ``member``; existing ones must be plain directories."""
        parts = member_parts(member, allow_root=True)
        for index in range(1, len(parts) + 1):
            try:
                self.mkdir(parts[:index], mode)
            except FileExistsError:
                with self._directory(parts[:index]):
                    pass  # refuses a link or non-directory

    def listdir(self, member: Member = ()) -> list[str]:
        """Names in a contained directory (without ``.`` and ``..``)."""
        with self._directory(member) as fd:
            return _os_listdir(fd)

    def rename(self, src: Member, dst: Member, *, replace: bool = False, expect: Identity | None = None) -> Identity:
        """Move a contained entry to another contained name and return its identity.

        Neither final component is followed. ``expect`` is the identity the
        caller verified (e.g. of a file it created); a different entry under
        ``src`` is refused. The moved entry is verified under ``dst``
        afterwards. Without ``replace`` an existing ``dst`` raises
        FileExistsError.
        """
        src_parts, dst_parts = member_parts(src), member_parts(dst)
        seen: list[Identity] = []

        def check(st: os.stat_result) -> None:
            if is_link_stat(st):
                raise ConfinementError(self.display(src_parts), "is a link or reparse point")
            if expect is not None and file_identity(st) != expect:
                raise ConfinementError(self.display(src_parts), "is not the entry this operation verified")
            seen.append(file_identity(st))

        with self._parent(src_parts) as src_held, self._parent(dst_parts) as dst_held:
            _os_rename(src_held, src_parts[-1], dst_held, dst_parts[-1], replace, check)
        moved = self.lstat(dst_parts)
        if moved is None or file_identity(moved) != seen[-1] or is_link_stat(moved):
            raise ConfinementError(self.display(dst_parts), "is not the entry that was moved")
        return seen[-1]

    def unlink(self, member: Member, *, expect: Identity | None = None) -> None:
        """Remove a contained regular file, verified (and matching ``expect``) first."""
        parts = member_parts(member)
        with self._parent(parts) as held:
            _os_remove(held, parts[-1], "file", self._checker(parts, "file", expect))

    def rmdir(self, member: Member, *, expect: Identity | None = None) -> None:
        """Remove an empty contained directory, verified (and matching ``expect``) first."""
        parts = member_parts(member)
        with self._parent(parts) as held:
            _os_remove(held, parts[-1], "dir", self._checker(parts, "dir", expect))

    def fsync_dir(self, member: Member = ()) -> None:
        """Best-effort durability of a contained directory's entries (POSIX; no-op on Windows)."""
        with self._directory(member) as fd:
            _os_fsync_dir(fd)


def _confined_write_json(
    storage: ConfinedStorage, path: Member, data: Any, indent: int, ensure_ascii: bool, lock_timeout: float
) -> None:
    """:func:`atomic_write_json` through a :class:`ConfinedStorage` (same bytes, same locking)."""
    parts = member_parts(path)
    directory, name = parts[:-1], parts[-1]
    # Serialize before touching storage; text mode would translate newlines.
    payload = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii).replace("\n", os.linesep).encode("utf-8")
    storage.makedirs(directory)
    display = storage.display(parts)
    with _in_process_lock(display):
        lock_fd = storage.open_file((*directory, f".{name}.lock"), "lock")
        with _holding_exclusive(lock_fd, lock_timeout, display):
            while True:
                temp = (*directory, f".{name}.{secrets.token_hex(8)}.tmp")
                try:
                    fd = storage.open_file(temp, "create", mode=0o600)
                except FileExistsError:
                    continue
                break
            created: Identity | None = None
            try:
                try:
                    created = file_identity(os.fstat(fd))
                    view = memoryview(payload)
                    while view:
                        view = view[os.write(fd, view) :]
                    os.fsync(fd)
                finally:
                    os.close(fd)
                _retry_on_permission_error(
                    lambda: storage.rename(temp, parts, replace=True, expect=created), f"replace of {display}"
                )
            except BaseException:
                try:
                    storage.unlink(temp, expect=created)
                except OSError:
                    pass  # already renamed, or not ours to remove
                raise
            storage.fsync_dir(directory)
