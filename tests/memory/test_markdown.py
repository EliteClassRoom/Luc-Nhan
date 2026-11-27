"""Tests for MEMORY.md managed-region parser, deterministic render, and locking."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

from lucnhan.memory.markdown import (
    ManagedEntry,
    ManagedRegionError,
    MemoryProjector,
    parse_memory_document,
    render_memory_document,
)
from lucnhan.memory.repository import SQLiteKnowledgeRepository
from lucnhan.memory.schema import KnowledgeMemory
from lucnhan.memory.workspace import MemoryLocator, new_memory_id, new_record_id
from lucnhan.memory.workspace_store import WorkspaceStore


class TestParseMemoryDocument:
    def test_empty_document_has_no_managed_region(self) -> None:
        content = "# Memory\n\nSome user notes.\n"
        doc = parse_memory_document(content)

        assert doc.managed == ""
        assert doc.prefix == content
        assert doc.suffix == ""
        assert doc.managed_hash != ""

    def test_well_formed_managed_region(self) -> None:
        content = (
            "# Memory\n\n"
            "<!-- lucnhan:managed:start -->\n"
            "## Confirmed Facts\n\n"
            "- [protocol] Uses RC4.\n"
            "<!-- lucnhan:managed:end -->\n\n"
            "## User Notes\n\n"
            "Check key schedule.\n"
        )
        doc = parse_memory_document(content)

        assert "Uses RC4" in doc.managed
        assert "Check key schedule" in doc.suffix
        assert "lucnhan:managed:start" not in doc.managed

    def test_nested_or_reversed_markers_are_conflicts(self) -> None:
        # Reversed order
        content = "<!-- lucnhan:managed:end -->\n<!-- lucnhan:managed:start -->\n"
        with pytest.raises(ManagedRegionError):
            parse_memory_document(content)

    def test_missing_end_marker_is_conflict(self) -> None:
        content = "<!-- lucnhan:managed:start -->\nSome content\n"
        with pytest.raises(ManagedRegionError):
            parse_memory_document(content)

    def test_missing_start_marker_is_conflict(self) -> None:
        content = "Some content\n<!-- lucnhan:managed:end -->\n"
        with pytest.raises(ManagedRegionError):
            parse_memory_document(content)

    def test_double_start_is_conflict(self) -> None:
        content = "<!-- lucnhan:managed:start -->\n<!-- lucnhan:managed:start -->\n<!-- lucnhan:managed:end -->\n"
        with pytest.raises(ManagedRegionError):
            parse_memory_document(content)


class TestRenderMemoryDocument:
    def test_render_preserves_unmanaged_text(self) -> None:
        original = "# Memory\n\n## User Notes\n\nImportant note.\n"
        doc = parse_memory_document(original)
        rendered = render_memory_document(doc, managed_block="## Facts\n\n- fact1\n")

        assert "Important note." in rendered
        assert "fact1" in rendered
        assert rendered.count("<!-- lucnhan:managed:start -->") == 1
        assert rendered.count("<!-- lucnhan:managed:end -->") == 1

    def test_render_empty_managed_creates_section(self) -> None:
        doc = parse_memory_document("# Memory\n\nUser note.\n")
        rendered = render_memory_document(doc, managed_block="## Facts\n\n- A\n")

        assert "<!-- lucnhan:managed:start -->" in rendered
        assert "<!-- lucnhan:managed:end -->" in rendered

    def test_render_includes_record_markers(self) -> None:
        """Managed entries carry hidden stable record ID/revision markers."""

        doc = parse_memory_document("# Memory\n")
        entries = [
            ManagedEntry(
                fact_id="fact-aaa",
                fact_type="protocol",
                title="RC4",
                content="Uses RC4",
                revision=3,
            )
        ]
        rendered = render_memory_document(doc, managed_block="", entries=entries)

        assert "lucnhan:record" in rendered
        assert "fact-aaa" in rendered
        assert "rev=3" in rendered


class TestMemoryProjector:
    def test_project_creates_markdown_from_facts(self, tmp_path: Path) -> None:
        memory_id = new_memory_id()
        paths = MemoryLocator(tmp_path).binary(memory_id)
        store = WorkspaceStore.create(paths, owner_memory_id=memory_id)

        fid = new_record_id("fact")
        store.put_fact(fid, "algorithm", "RC4", "Uses RC4 for C2", 0.8, expected_revision=0)

        projector = MemoryProjector()
        projector.project(paths, store)

        content = paths.markdown.read_text(encoding="utf-8")
        assert "Uses RC4 for C2" in content
        assert content.count("<!-- lucnhan:managed:start -->") == 1
        assert content.count("<!-- lucnhan:managed:end -->") == 1

        state = store.projection_state()
        assert state.projection_dirty is False
        assert state.managed_hash != ""
        store.close()

    def test_project_tolerates_non_utf8_notes(self, tmp_path: Path) -> None:
        """A hand edit saved as cp1252 must not break the projection."""
        memory_id = new_memory_id()
        paths = MemoryLocator(tmp_path).binary(memory_id)
        store = WorkspaceStore.create(paths, owner_memory_id=memory_id)
        store.put_fact(new_record_id("fact"), "algorithm", "RC4", "Uses RC4", 0.8, expected_revision=0)

        paths.markdown.write_bytes("# Memory\n\n## Notes\n\nCaf\xe9 owner.\n".encode("latin-1"))

        projector = MemoryProjector()
        projector.project(paths, store)

        content = paths.markdown.read_text(encoding="utf-8")
        assert "Uses RC4" in content
        assert "Caf\xe9 owner." in content
        store.close()

    def test_project_preserves_unmanaged_edits(self, tmp_path: Path) -> None:
        memory_id = new_memory_id()
        paths = MemoryLocator(tmp_path).binary(memory_id)
        store = WorkspaceStore.create(paths, owner_memory_id=memory_id)

        fid = new_record_id("fact")
        store.put_fact(fid, "algorithm", "RC4", "Uses RC4", 0.8, expected_revision=0)

        # First projection
        projector = MemoryProjector()
        projector.project(paths, store)

        # Add user note to the unmanaged region
        content = paths.markdown.read_text(encoding="utf-8")
        content += "\n## User Notes\n\nCheck key schedule.\n"
        paths.markdown.write_text(content, encoding="utf-8")

        # Re-project
        projector.project(paths, store)

        content = paths.markdown.read_text(encoding="utf-8")
        assert "Check key schedule" in content
        assert "Uses RC4" in content
        store.close()

    def test_project_overwrites_stale_managed_region(self, tmp_path: Path) -> None:
        """Stale managed content in MEMORY.md is always overwritten from SQLite."""
        memory_id = new_memory_id()
        paths = MemoryLocator(tmp_path).binary(memory_id)
        store = WorkspaceStore.create(paths, owner_memory_id=memory_id)

        fid = new_record_id("fact")
        store.put_fact(fid, "algorithm", "RC4", "Uses RC4", 0.8, expected_revision=0)

        projector = MemoryProjector()

        # Write an initial file with stale managed content
        paths.markdown.parent.mkdir(parents=True, exist_ok=True)
        paths.markdown.write_text(
            "# Memory\n\n<!-- lucnhan:managed:start -->\n## OLD\n\n- old content\n<!-- lucnhan:managed:end -->\n",
            encoding="utf-8",
        )

        projector.project(paths, store)

        content = paths.markdown.read_text(encoding="utf-8")
        assert "old content" not in content
        assert "Uses RC4" in content

        state = store.projection_state()
        assert state.projection_dirty is False
        store.close()

    def test_project_works_when_portalocker_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A user with portalocker not installed must not see
        ``ModuleNotFoundError`` during projection. The projector
        falls back to a process-local lock and still produces the
        expected MEMORY.md contents.
        """
        # Simulate portalocker being absent.
        import builtins as _bi

        orig_import = _bi.__import__

        def _fake_import(name, *args, **kwargs):
            if name.startswith("portalocker"):
                raise ModuleNotFoundError(f"No module named '{name}'")
            return orig_import(name, *args, **kwargs)

        monkeypatch.setattr(_bi, "__import__", _fake_import)
        # Reload the module so the projector re-probes portalocker.
        import importlib

        from lucnhan.memory import markdown as _md

        importlib.reload(_md)
        try:
            memory_id = new_memory_id()
            paths = MemoryLocator(tmp_path).binary(memory_id)
            store = WorkspaceStore.create(paths, owner_memory_id=memory_id)
            fid = new_record_id("fact")
            store.put_fact(fid, "algorithm", "RC4", "Uses RC4 for C2", 0.8, expected_revision=0)

            projector = _md.MemoryProjector()
            # Sanity: fallback path was selected.
            assert projector._lock_module is None

            projector.project(paths, store)
            content = paths.markdown.read_text(encoding="utf-8")
            assert "Uses RC4 for C2" in content
            store.close()
        finally:
            importlib.reload(_md)

    def test_lock_contention_at_enter_marks_dirty_and_returns(self, tmp_path: Path) -> None:
        """portalocker raises contention from ``Lock.__enter__`` — the
        constructor always succeeds — so the projector must mark the
        projection dirty at acquire time and return gracefully instead
        of raising to the caller."""
        memory_id = new_memory_id()
        paths = MemoryLocator(tmp_path).binary(memory_id)
        store = WorkspaceStore.create(paths, owner_memory_id=memory_id)
        fid = new_record_id("fact")
        store.put_fact(fid, "algorithm", "RC4", "Uses RC4", 0.8, expected_revision=0)

        class _LockException(Exception):
            pass

        calls: list[str] = []

        class _FakePortalockerLock:
            # Constructor MUST succeed: portalocker only builds the lock
            # object here; the OS lock — and contention — happen in __enter__.
            def __init__(self, path: str, **_kwargs: object) -> None:
                calls.append(f"constructed:{Path(path).name}")

            def __enter__(self) -> _FakePortalockerLock:
                calls.append("enter")
                raise _LockException("locked by another process")

            def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
                calls.append("exit")
                return False

        class _FakePortalocker:
            Lock = _FakePortalockerLock

        projector = MemoryProjector()
        projector._lock_module = _FakePortalocker
        projector._lock_exc_type = _LockException

        # Must not raise: contention marks the projection dirty and returns.
        projector.project(paths, store)

        assert calls == [f"constructed:{paths.lock.name}", "enter"]
        assert "exit" not in calls  # never held, never released
        assert store.projection_state().projection_dirty is True
        # Projection was skipped, so no MEMORY.md was written this pass.
        assert not paths.markdown.exists()
        store.close()

    def test_real_portalocker_contention_marks_dirty_and_returns(self, tmp_path: Path) -> None:
        """With a real portalocker holder on the same lock file,
        ``project()`` must mark the projection dirty and return instead
        of raising to the caller."""
        portalocker = pytest.importorskip("portalocker")
        memory_id = new_memory_id()
        paths = MemoryLocator(tmp_path).binary(memory_id)
        store = WorkspaceStore.create(paths, owner_memory_id=memory_id)
        store.put_fact(new_record_id("fact"), "algorithm", "RC4", "Uses RC4", 0.8, expected_revision=0)

        projector = MemoryProjector(lock_timeout=0.2)
        if projector._lock_module is None:  # pragma: no cover - portalocker is a hard dep
            pytest.skip("portalocker unavailable in this environment")

        holder = portalocker.Lock(str(paths.lock), mode="a", timeout=5.0)
        try:
            holder.acquire()
        except Exception as exc:  # pragma: no cover - platform cannot hold two locks
            pytest.skip(f"portalocker cannot hold a second lock on this platform: {exc!r}")
        try:
            projector.project(paths, store)  # must return, not raise
        finally:
            holder.release()

        assert store.projection_state().projection_dirty is True
        assert not paths.markdown.exists()
        store.close()

    def test_probe_falls_back_to_exception_type_when_names_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """If portalocker is importable but exposes neither ``LockException``
        nor ``LockError``, the probe must degrade to ``Exception`` — never
        leave an ``except None`` clause waiting to raise TypeError."""
        fake = ModuleType("portalocker")
        fake_exceptions = ModuleType("portalocker.exceptions")
        fake.exceptions = fake_exceptions
        monkeypatch.setitem(sys.modules, "portalocker", fake)
        monkeypatch.setitem(sys.modules, "portalocker.exceptions", fake_exceptions)

        projector = MemoryProjector()

        assert projector._lock_module is fake
        assert projector._lock_exc_type is Exception

    def test_project_creates_markdown_for_empty_store(self, tmp_path: Path) -> None:
        memory_id = new_memory_id()
        paths = MemoryLocator(tmp_path).binary(memory_id)
        store = WorkspaceStore.create(paths, owner_memory_id=memory_id)

        projector = MemoryProjector()
        projector.project(paths, store)

        content = paths.markdown.read_text(encoding="utf-8")
        assert "# Memory" in content
        store.close()

    def test_projection_preserves_multiple_same_category_facts_in_existing_order(self, tmp_path: Path) -> None:
        """Two independent ``function_purpose`` facts both appear in the projection."""
        memory_id = new_memory_id()
        paths = MemoryLocator(tmp_path).binary(memory_id)
        store = WorkspaceStore.create(paths, owner_memory_id=memory_id)
        repo = SQLiteKnowledgeRepository(store, owner_memory_id=memory_id)

        first_id = new_record_id("fact")
        second_id = new_record_id("fact")
        first_content = "Initializes the RC4 key schedule"
        second_content = "XORs the plaintext against the keystream"
        first_title = "RC4 init"
        second_title = "RC4 crypt"
        repo.upsert_memory(
            KnowledgeMemory(
                id=first_id,
                binary_id=memory_id,
                type="function_purpose",
                title=first_title,
                content=first_content,
                confidence=0.7,
            )
        )
        repo.upsert_memory(
            KnowledgeMemory(
                id=second_id,
                binary_id=memory_id,
                type="function_purpose",
                title=second_title,
                content=second_content,
                confidence=0.7,
            )
        )

        projector = MemoryProjector()
        projector.project(paths, store)

        content = paths.markdown.read_text(encoding="utf-8")
        # Each fact ID and content must appear exactly once in the projection.
        assert content.count(first_id) == 1
        assert content.count(second_id) == 1
        assert content.count(first_content) == 1
        assert content.count(second_content) == 1

        # Parse managed entries and assert deterministic sort uses
        # (fact_type, title, fact_id). The two facts share fact_type, so
        # the sort resolves on title: "RC4 crypt" < "RC4 init".
        doc = parse_memory_document(content)
        record_re = re.compile(r"<!-- lucnhan:record id=([A-Za-z0-9._:-]+) rev=([1-9][0-9]*) -->")
        fact_ids = [match.group(1) for match in record_re.finditer(doc.managed)]
        assert len(fact_ids) == 2
        # The two facts share fact_type, so the title sort is the active key:
        # ``RC4 crypt`` < ``RC4 init`` → second_id appears before first_id.
        assert fact_ids == [second_id, first_id]
        # And the order is NOT the insertion order (which would put
        # first_id before second_id, since the IDs are random UUIDs).
        assert fact_ids != [first_id, second_id]
        store.close()
