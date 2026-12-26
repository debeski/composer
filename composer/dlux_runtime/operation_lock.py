"""The one-at-a-time lock an update, a rollback or a dry run holds on the volume, across containers."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import contextmanager

from ..app_permissions import SHARED_FILE_MODE
from ..volume_files import open_file, volume_folder
from .layout import DluxRuntimeError

# Under state/: held by `flock` for the whole of an update or rollback. The
# deployer CLI (in its sibling container) and the resident executor mount the
# same volume, so an in-process lock would not see the other one.
PACKAGE_LOCK_FILENAME = "package-operation.lock"


class PackageOperationBusy(DluxRuntimeError):
    """Another update or rollback holds the runtime volume's operation lock."""


class OperationLockMixin:
    """Holds state/package-operation.lock."""

    # -- exclusion ------------------------------------------------------

    @contextmanager
    def package_operation_lock(self):
        """Hold the update/rollback lock, or raise `PackageOperationBusy` at once.

        Never waits: a second operation started while one runs is refused
        before it touches anything. The lock goes with the file descriptor, so
        it is released on every exit, including a crash.
        """
        import fcntl

        path = self.state_dir / PACKAGE_LOCK_FILENAME
        try:
            volume_folder(self.state_dir)
            # flock needs no write access; O_NOFOLLOW refuses a symlink planted
            # by another writer of this volume, O_NONBLOCK never waits on a pipe.
            fd = open_file(path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, SHARED_FILE_MODE)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                raise OSError(errno.EINVAL, "it is not a regular file")
        except OSError as exc:
            raise DluxRuntimeError(
                f"Could not open the DjangoLux update lock {path}: "
                f"{exc.strerror or exc}; nothing was changed."
            ) from exc
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    raise PackageOperationBusy(
                        "Another DjangoLux update or rollback is already running; "
                        "nothing was changed."
                    ) from exc
                raise DluxRuntimeError(
                    f"Could not take the DjangoLux update lock {path}: "
                    f"{exc.strerror or exc}; nothing was changed."
                ) from exc
            try:
                yield path
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
