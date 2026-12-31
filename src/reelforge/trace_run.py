"""Resolve an external trace ID without coupling telemetry to run recovery."""

import os
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4


class TraceRunStore(Protocol):
    def load(self, run_id: str) -> UUID | None:
        """Read the existing mapping without creating one."""
        ...

    def load_or_create(self, run_id: str, candidate: UUID) -> UUID:
        """Atomically persist the candidate once and return the stored winner."""
        ...


@dataclass(frozen=True)
class TraceRunFileStore:
    """Store one UUID per execution in a private, persistent data directory."""

    folder: Path
    allowed: Callable[[], bool] | None = None

    def _require_approval(self) -> None:
        if self.allowed is not None and self.allowed() is not True:
            raise PermissionError("Trace linkage is not approved")

    def _path(self, run_id: str) -> Path:
        name = sha256(run_id.encode("utf-8")).hexdigest()
        return self.folder / name

    def load(self, run_id: str) -> UUID | None:
        self._require_approval()
        if self.folder.is_symlink() or self.folder.is_junction():
            raise ValueError("Trace mapping folder must not be a link")
        path = self._path(run_id)
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("Trace mapping must be a regular file")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, path.lstat()):
                raise ValueError("Trace mapping changed while opening")
            value = os.read(fd, 33).decode("ascii")
        finally:
            os.close(fd)
        if len(value) != 32:
            raise ValueError("Invalid stored trace UUID")
        trace_id = UUID(hex=value)
        if trace_id.hex != value:
            raise ValueError("Invalid stored trace UUID")
        return trace_id

    def load_or_create(self, run_id: str, candidate: UUID) -> UUID:
        saved = self.load(run_id)
        if saved is not None:
            return saved

        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self._path(run_id)
        with tempfile.NamedTemporaryFile(mode="wb", dir=self.folder, delete_on_close=False) as temp:
            temp.write(candidate.hex.encode("ascii"))
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            try:
                self._require_approval()
                os.link(temp.name, path)
            except FileExistsError:
                # A concurrent start published its complete record first.
                winner = self.load(run_id)
                if winner is None:
                    raise FileNotFoundError("Missing concurrent trace record") from None
                return winner
        return candidate


def trace_for_run(run_id: str, *, store: TraceRunStore | None, resume: bool) -> UUID | None:
    """Return only the external ID, or disable linked recording for this invocation."""
    if store is None:
        return None

    try:
        trace_id = store.load(run_id) if resume else store.load_or_create(run_id, uuid4())
    except Exception:
        # Optional telemetry storage must never interrupt or retry the business run.
        return None

    if isinstance(trace_id, UUID) and trace_id.version == 4:
        return trace_id
    return None
