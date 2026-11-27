"""MEMORY.md managed-region parser, deterministic renderer, and locked projector.

The managed region is the projection of current structured facts from SQLite.
Content outside the managed region is user-authored free-form Markdown that
is preserved byte-for-byte by projection.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

from ..constants import MEMORY_LOCK_TIMEOUT_SECONDS, MEMORY_MARKDOWN_MAX_BYTES
from ..core.atomic_io import atomic_replace
from ..core.logging import log_debug
from .workspace import WorkspacePaths
from .workspace_store import WorkspaceStore

if TYPE_CHECKING:
    pass


MANAGED_START = "<!-- lucnhan:managed:start -->"
MANAGED_END = "<!-- lucnhan:managed:end -->"

_RECORD_RE = re.compile(r"<!-- lucnhan:record id=([A-Za-z0-9._:-]+) rev=([1-9][0-9]*) -->")


class ManagedRegionError(RuntimeError):
    """Raised when managed-region delimiters are invalid."""


class ProjectionConflictError(RuntimeError):
    """Raised when MEMORY.md changed between projection read and write."""


@dataclass(frozen=True)
class ManagedEntry:
    """One fact entry in the managed region."""

    fact_id: str
    fact_type: str
    title: str
    content: str
    revision: int


@dataclass(frozen=True)
class MemoryDocument:
    """Parsed MEMORY.md with separated managed and unmanaged regions."""

    prefix: str
    managed: str
    suffix: str
    managed_hash: str
    unmanaged_hash: str


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_memory_document(content: str) -> MemoryDocument:
    """Parse a MEMORY.md document into managed and unmanaged regions.

    Raises ``ManagedRegionError`` if the managed delimiters are missing,
    duplicated, or reversed.
    """
    starts = [m.start() for m in re.finditer(re.escape(MANAGED_START), content)]
    ends = [m.start() for m in re.finditer(re.escape(MANAGED_END), content)]

    if not starts and not ends:
        digest = _sha256(content)
        return MemoryDocument(
            prefix=content,
            managed="",
            suffix="",
            managed_hash=_sha256(""),
            unmanaged_hash=digest,
        )

    if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
        raise ManagedRegionError("invalid managed-region delimiters")

    start_body = starts[0] + len(MANAGED_START)
    prefix = content[: starts[0]]
    managed = content[start_body : ends[0]]
    suffix = content[ends[0] + len(MANAGED_END) :]

    return MemoryDocument(
        prefix=prefix,
        managed=managed,
        suffix=suffix,
        managed_hash=_sha256(managed),
        unmanaged_hash=_sha256(prefix + suffix),
    )


def render_memory_document(
    doc: MemoryDocument,
    managed_block: str = "",
    entries: list[ManagedEntry] | None = None,
) -> str:
    """Render a complete MEMORY.md from a parsed document and managed entries.

    Sorts entries by ``(fact_type, title, fact_id)`` for deterministic output.
    No timestamps, no provider/IDA/MCP calls. Preserves ``prefix + suffix``
    byte-for-byte.
    """
    if entries is None:
        entries = []

    lines: list[str] = []
    for entry in sorted(entries, key=lambda e: (e.fact_type, e.title, e.fact_id)):
        escaped_title = _escape_marker_text(entry.title)
        escaped_content = _escape_marker_text(entry.content)
        lines.append(f"<!-- lucnhan:record id={entry.fact_id} rev={entry.revision} -->")
        lines.append(f"- [{entry.fact_type}] {escaped_title}: {escaped_content}")

    managed_body = managed_block
    if lines:
        if managed_body and not managed_body.endswith("\n"):
            managed_body += "\n"
        managed_body += "\n".join(lines) + "\n"

    # If no managed region existed before but we have entries, create one.
    # If one existed, replace its body.
    if doc.managed == "" and not managed_body:
        # No managed region and nothing to add
        return doc.prefix + doc.suffix

    result = doc.prefix + MANAGED_START + "\n" + managed_body + MANAGED_END + doc.suffix
    return result


def _escape_marker_text(text: str) -> str:
    """Escape hidden marker syntax so user content can't inject record markers."""
    # Collapse the marker prefix so injected markers are inert.
    text = text.replace("<!-- lucnhan:", "<!-- lucnhan_")
    # Collapse to single line for clean list rendering
    text = text.replace("\n", " ").replace("\r", " ")
    return text


def extract_unmanaged_markdown(content: str) -> str:
    """Return ``prefix + suffix`` from a MEMORY.md, never the managed block.

    Strips all managed-region delimiters and hidden record markers so the
    returned text is safe to include as ``manual_notes`` in a prompt.
    """
    try:
        doc = parse_memory_document(content)
    except ManagedRegionError:
        # If markers are malformed, return the whole content minus markers
        cleaned = content.replace(MANAGED_START, "").replace(MANAGED_END, "")
        return _strip_record_markers(cleaned)
    unmanaged = doc.prefix + doc.suffix
    return _strip_record_markers(unmanaged)


def _strip_record_markers(text: str) -> str:
    """Remove hidden ``<!-- lucnhan:record ... -->`` markers from text."""
    return _RECORD_RE.sub("", text)


#: Fallback only — used when ``portalocker`` is unavailable, but still
#: shared by every projector instance in this process.
_FALLBACK_PROJECTION_LOCK = threading.RLock()


def _read_bounded_regular_utf8(path: Path, *, default: str = "# Memory\n") -> str:
    """Read a regular file with bounded size, rejecting symlinks/reparse points."""
    if not path.exists():
        return default
    if path.is_symlink():
        raise ManagedRegionError(f"refusing to follow symlink: {path}")
    stat = path.stat()
    if stat.st_size > MEMORY_MARKDOWN_MAX_BYTES:
        raise ManagedRegionError(f"MEMORY.md exceeds {MEMORY_MARKDOWN_MAX_BYTES} bytes: {stat.st_size}")
    # MEMORY.md is hand-edited too, and a legacy Windows editor writes
    # cp1252. Decode it as such rather than with U+FFFD: the projector writes
    # the text back, so a lossy decode would destroy the user's notes.
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError:
            return raw.decode("latin-1")


def _atomic_replace_regular_file(path: Path, content: str) -> None:
    """Write content to a temp file in the same directory, then atomically replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp", prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        atomic_replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class MemoryProjector:
    """Deterministic locked projector that regenerates the managed region.

    Uses a portable cross-process lock (``portalocker``) when the
    dependency is available to coordinate concurrent projectors
    across processes. When ``portalocker`` cannot be imported (the
    dependency is not installed in this environment) the projector
    falls back to a process-local threading lock and emits a debug
    log. Either way the projection logic is identical; the lock
    only prevents two processes from racing on MEMORY.md.
    """

    def __init__(self, *, lock_timeout: float = MEMORY_LOCK_TIMEOUT_SECONDS) -> None:
        self._lock_timeout = lock_timeout
        # Module-level: a projector is constructed per wire-up, and the
        # fallback has to hold across instances too.
        self._fallback_lock = _FALLBACK_PROJECTION_LOCK
        self._lock_module: ModuleType | None = None
        # Concrete portalocker exception class once the probe succeeds;
        # stays ``Exception`` until then so ``except`` clauses never see
        # ``None`` (which raises TypeError when an exception is matched).
        self._lock_exc_type: type[BaseException] = Exception
        self._probe_portalocker()

    def _probe_portalocker(self) -> None:
        try:
            import portalocker  # type: ignore[import-not-found]
            import portalocker.exceptions  # type: ignore[import-not-found]
        except Exception as exc:  # pragma: no cover - environment-specific
            log_debug(
                f"portalocker unavailable ({type(exc).__name__}: {exc!r}); "
                "MEMORY.md projection uses an in-process lock only."
            )
            self._lock_module = None
            return
        self._lock_module = portalocker
        # portalocker 3.x renamed ``LockError`` to ``LockException``;
        # prefer whichever class actually exists so either major version
        # works. If neither exists (module layout changed), degrade to
        # ``Exception`` rather than keeping ``None``: portalocker raises
        # its lock errors from ``Lock.__enter__`` (acquire time) — the
        # ``Lock(...)`` constructor never contends — and an ``except
        # None`` clause would raise TypeError when matched.
        exc_mod = portalocker.exceptions
        self._lock_exc_type = (
            getattr(exc_mod, "LockException", None) or getattr(exc_mod, "LockError", None) or Exception
        )

    def _acquire_lock(
        self,
        lock_path: os.PathLike[str] | str,
        *,
        on_contention: Callable[[], None] | None = None,
    ) -> _ProjectionLock:
        """Acquire the projection lock and return an entered handle.

        Tries ``portalocker`` first. If the dependency cannot be
        imported, falls back to a process-local RLock so a missing
        optional dependency never breaks ``/report`` or ``save_memory``.

        portalocker takes the OS lock in ``Lock.__enter__`` — the
        ``Lock(...)`` constructor never contends — so acquisition happens
        here, at the site where contention actually raises. On
        contention, ``on_contention`` runs and the returned handle has
        ``acquired == False``; callers must skip the projection body
        rather than write unprotected.
        """
        if self._lock_module is not None:
            lock = self._lock_module.Lock(str(lock_path), mode="a", timeout=self._lock_timeout)
            try:
                lock.__enter__()
            except self._lock_exc_type:  # raised at acquire time, never at construction
                log_debug("portalocker lock contention; aborting projection")
                if on_contention is not None:
                    on_contention()
                return _ProjectionLock(acquired=False)
            return _ProjectionLock(acquired=True, _release=lock.__exit__)
        fallback = _InProcessLock(self._fallback_lock)
        fallback.__enter__()
        return _ProjectionLock(acquired=True, _release=fallback.__exit__)

    def project(self, paths: WorkspacePaths, store: WorkspaceStore) -> None:
        """Regenerate the managed region of ``paths.markdown`` from SQLite facts.

        If the unmanaged region changed between read and write
        (detected by hash), marks ``projection_conflict`` and raises
        :class:`ProjectionConflictError`. If another process holds the
        projection lock, marks the projection dirty and returns without
        writing.
        """
        latest_facts = store.list_facts()
        entries = [
            ManagedEntry(
                fact_id=f.fact_id,
                fact_type=f.fact_type,
                title=f.title,
                content=f.content,
                revision=f.revision,
            )
            for f in latest_facts
        ]

        with self._acquire_lock(paths.lock, on_contention=store.mark_projection_dirty) as held:
            if not held.acquired:
                # Another process holds the projection lock; on_contention
                # already marked it dirty so a later pass regenerates.
                return
            before = _read_bounded_regular_utf8(paths.markdown)
            document = parse_memory_document(before)
            rendered = render_memory_document(document, entries=entries)

            current = _read_bounded_regular_utf8(paths.markdown)
            if _sha256(current) != _sha256(before):
                store.mark_projection_conflict()
                raise ProjectionConflictError("MEMORY.md changed during projection")

            _atomic_replace_regular_file(paths.markdown, rendered)

            new_doc = parse_memory_document(rendered)
            store.mark_projection_clean(
                managed_hash=new_doc.managed_hash,
                unmanaged_hash=new_doc.unmanaged_hash,
                projected_revision=max((e.revision for e in entries), default=0),
            )


@dataclass
class _InProcessLock:
    """Tiny RAII wrapper around a threading.RLock.

    Mirrors the ``with`` interface of ``portalocker.Lock`` so the
    projector can swap implementations transparently.
    """

    _lock: threading.RLock

    def __enter__(self) -> _InProcessLock:
        self._lock.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool | None:
        self._lock.__exit__(exc_type, exc, tb)
        # ``threading.RLock.__exit__`` never returns a value; mirror that
        # contract explicitly so context managers propagate exceptions.
        return None


@dataclass
class _ProjectionLock:
    """Handle for an entered projection lock.

    ``acquired`` is False when another process held the lock and this
    projection pass was skipped; callers must not run the projection
    body unless it is True. ``_release`` releases the underlying lock.
    """

    acquired: bool
    _release: Callable[..., object] | None = None

    def __enter__(self) -> _ProjectionLock:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._release is not None:
            self._release(exc_type, exc, tb)
