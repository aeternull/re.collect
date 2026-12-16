"""Console diagnostics and opt-in persistent logging under the mutation lock."""

from contextlib import contextmanager
import logging
import os
import stat
import sys
from typing import Iterator

from .config import LogSettings, is_backup
from .filesystem import directory


class SafeFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return "".join(c if c.isprintable() else ascii(c)[1:-1]
                       for c in super().format(record))


def console(level: str = "INFO", verbose: bool = False) -> logging.Logger:
    logger = logging.Logger("re_collect", logging.DEBUG)
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel("DEBUG" if verbose else level)
    handler.setFormatter(SafeFormatter("%(levelname)s: %(message)s"))
    logger.addHandler(handler)
    return logger


class WarningLog(logging.Handler):
    """Use a pinned log directory and propagate write errors to the caller."""

    def __init__(self, settings: LogSettings, parent: int):
        super().__init__(logging.WARNING)
        self.settings = settings
        self.parent = parent
        self.name_on_disk = settings.error_file.name
        self.setFormatter(SafeFormatter("%(asctime)s %(levelname)s %(message)s"))
        os.close(self._open())

    def _open(self) -> int:
        flags = os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.name_on_disk, flags, 0o600, dir_fd=self.parent)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("Unsafe log file")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _rotate(self) -> None:
        # Validate every occupied slot before renaming, including the oldest
        # backup that would otherwise be replaced without inspection.
        slots = []
        listing = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=self.parent)
        try:
            for name in os.listdir(listing):
                if name == self.name_on_disk:
                    index = 0
                elif is_backup(self.settings.error_file.parent / name, self.settings):
                    index = int(name.rsplit(".", 1)[1])
                else:
                    continue
                info = os.stat(name, dir_fd=self.parent, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise OSError("Unsafe log backup")
                if index < self.settings.backup_count:
                    slots.append((index, name))
        finally:
            os.close(listing)
        for index, src in sorted(slots, reverse=True):
            dst = f"{self.name_on_disk}.{index + 1}"
            os.replace(src, dst, src_dir_fd=self.parent, dst_dir_fd=self.parent)

    def emit(self, record: logging.LogRecord) -> None:
        line = (self.format(record) + "\n").encode("utf-8")
        with os.fdopen(self._open(), "ab") as stream:
            size = os.fstat(stream.fileno()).st_size
            if not size or size + len(line) <= self.settings.max_bytes:
                stream.write(line)
                return
        self._rotate()
        with os.fdopen(self._open(), "ab") as stream:
            stream.write(line)


@contextmanager
def persistent(logger: logging.Logger, settings: LogSettings) -> Iterator[None]:
    """Caller must hold import.lock and have validated the storage layout."""
    with directory(settings.error_file.parent) as parent:
        handler = WarningLog(settings, parent)
        logger.addHandler(handler)
        try:
            yield
        finally:
            logger.removeHandler(handler)
            handler.close()
