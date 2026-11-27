"""Tool registry: discovers, stores, and dispatches tool calls."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any

from lucnhan.tools.execution import ToolExecutionContext, tool_execution_context

from ..constants import EXECUTE_PYTHON_TOOL_NAME, TOOL_RESULT_TRUNCATE_LEN
from ..core.errors import ToolError, ToolNotFoundError, ToolValidationError
from ..core.logging import log_debug
from .base import ToolDefinition
from .cache import ToolResultCache
from .coercion import coerce_bool

# Default timeout for tool execution (seconds).  Per-tool overrides via ToolDefinition.timeout.
_DEFAULT_TOOL_TIMEOUT = 30.0

# Shared executor — single thread is sufficient since IDA tools run on main thread via idasync
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tool-timeout")
#: Per-thread nesting depth of mutating handlers, so a nested call runs inline.
_mutation_depth = threading.local()
#: A mutating call may first wait this many timeouts for the mutation lock and
#: only then starts its own clock, so the caller waits ``timeout * factor``.
MUTATION_LOCK_WAIT_FACTOR = 2


def _bind_context(
    handler: Callable,
    *,
    dispatch_wrapper: Callable | None,
    cancel_event: threading.Event | None,
    deadline: float | None,
) -> Callable:
    """Wrap *handler* so it runs under a freshly installed context.

    The context is installed *inside* the executing thread: a
    ``ContextVar`` set on the submitting thread is invisible in a pool
    worker, and pool threads are reused, so the token is reset in the
    ``finally`` to keep one invocation's cancel event from leaking into
    the next task.
    """

    def _wrapped(**kwargs: Any) -> Any:
        with tool_execution_context(
            ToolExecutionContext(
                dispatch_wrapper=dispatch_wrapper,
                cancel_event=cancel_event,
                deadline=deadline,
            )
        ):
            return handler(**kwargs)

    return _wrapped


class ToolRegistry:
    """Central registry of all available tools.

    Parameters
    ----------
    dispatch_wrapper : callable, optional
        A wrapper applied around every tool handler at execution time to
        marshal calls onto the correct thread.  Host-specific registries
        pass ``idasync`` here; standalone/test environments omit it.
    """

    def __init__(self, dispatch_wrapper: Callable | None = None) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        self._schema_cache: list[dict[str, Any]] | None = None
        # Cached markdown-formatted tools catalog (the same string that
        # ``format_tools_catalog`` returns).  Invalidated together with
        # ``_schema_cache`` — any registration / capability change must
        # rebuild both, since the catalog depends on the same available
        # tool set.  See Phase 2.1 of the performance plan.
        self._catalog_cache: str | None = None
        self._result_cache = ToolResultCache()
        self._capabilities: dict[str, bool] = {}
        self._dispatch_wrapper = dispatch_wrapper
        self._lock = threading.RLock()  # protects against MCP thread concurrent registration
        # ponytail: global lock serializing mutating tools so concurrent agents
        # don't interleave IDB writes (keeps the undo stack coherent). Upgrade to
        # per-tool locks if mutation throughput ever matters. Reentrant because a
        # handler may call back into the registry (bulk_renamer does) on its own
        # thread; a plain Lock would deadlock there.
        self._mutate_lock = threading.RLock()

    @staticmethod
    def _coerce_arguments(defn: ToolDefinition, arguments: dict[str, Any]) -> dict[str, Any]:
        """Coerce mistyped tool arguments to match the schema.

        LLMs sometimes send integers as strings (e.g. "30" instead of 30).
        Walk the parameter schema and cast values to their declared types.
        """
        coerced = dict(arguments)
        if not defn.parameters or not coerced:
            return coerced

        param_types = {p.name: p.type for p in defn.parameters}

        for key, value in coerced.items():
            expected = param_types.get(key)
            if expected is None:
                continue

            try:
                if expected == "integer":
                    # bool is a subclass of int — check bool FIRST
                    if isinstance(value, bool):
                        coerced[key] = int(value)
                    elif not isinstance(value, int):
                        try:
                            coerced[key] = int(value, 0)
                        except (TypeError, ValueError):
                            coerced[key] = int(float(value))
                elif expected == "number" and not isinstance(value, (int, float)):
                    coerced[key] = float(value)
                elif expected == "boolean" and not isinstance(value, bool):
                    coerced[key] = coerce_bool(value)
                elif expected == "string" and not isinstance(value, str):
                    coerced[key] = str(value)
            except (ValueError, TypeError) as e:
                log_debug(f"_coerce_arguments: coercion failed for {key!r}: {e}")  # handler will raise validation error

        return coerced

    def coerce_arguments_for(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Return *arguments* coerced to match the schema registered for *name*.

        This is the public entry point for callers that need a single
        normalized argument dict for pre-state capture, execution,
        reverse-record building, and post-state verification.

        Raises :class:`ToolNotFoundError` when *name* is not registered.
        """
        with self._lock:
            defn = self._tools.get(name)
        if defn is None:
            raise ToolNotFoundError(f"Tool not found: {name}", tool_name=name)
        return self._coerce_arguments(defn, arguments)

    def register(self, defn: ToolDefinition) -> None:
        with self._lock:
            self._tools[defn.name] = defn
            self._schema_cache = None  # invalidate
            self._catalog_cache = None
        log_debug(f"Registered tool: {defn.name}")

    def register_function(self, func: Callable[..., Any]) -> None:
        defn = getattr(func, "_tool_definition", None)
        if defn is None:
            raise ValueError(f"{func.__name__} is not decorated with @tool")
        self.register(defn)

    def register_module(self, module: Any) -> None:
        """Register all @tool-decorated functions in a module.

        Collects tool definitions first, then registers them under a single
        lock acquisition (instead of locking/unlocking for each tool).
        """
        defs: list[ToolDefinition] = []
        for name in dir(module):
            obj = getattr(module, name)
            defn = getattr(obj, "_tool_definition", None)
            if callable(obj) and isinstance(defn, ToolDefinition):
                defs.append(defn)
        if defs:
            with self._lock:
                for d in defs:
                    self._tools[d.name] = d
                self._schema_cache = None
                self._catalog_cache = None
            for d in defs:
                log_debug(f"Registered tool: {d.name}")

    def unregister_by_prefix(self, prefix: str) -> int:
        """Remove all tools whose name starts with *prefix*. Returns count removed."""
        with self._lock:
            to_remove = [name for name in self._tools if name.startswith(prefix)]
            for name in to_remove:
                del self._tools[name]
            if to_remove:
                self._schema_cache = None
                self._catalog_cache = None
        if to_remove:
            log_debug(f"Unregistered {len(to_remove)} tools with prefix {prefix!r}")
        return len(to_remove)

    def set_capabilities(self, capabilities: dict[str, bool]) -> None:
        """Declare which host capabilities are available (e.g. hexrays, ida_struct)."""
        with self._lock:
            self._capabilities.update(capabilities)
            self._schema_cache = None  # invalidate — available tools may have changed
            self._catalog_cache = None

    def _available(self, defn: ToolDefinition) -> bool:
        """Check if all requirements of a tool definition are met.

        Requirements default to False when not explicitly declared —
        tools must opt-in via ``set_capabilities()``.
        """
        for req in defn.requires:
            if not self._capabilities.get(req, False):
                return False
        return True

    def get(self, name: str) -> ToolDefinition | None:
        with self._lock:
            return self._tools.get(name)

    def list_tools(self) -> list[ToolDefinition]:
        with self._lock:
            return list(self._tools.values())

    def read_only_view(self) -> ToolRegistry:
        """Return a new registry that exposes only the non-mutating tools.

        The returned registry shares the underlying dispatch_wrapper
        and capability state with the original but is fully isolated
        in terms of registered tools. Useful for spawning subagents
        that must not mutate the analyzed database (e.g. the
        hypothesis verifier in ``/verify``): even if the subagent's
        prompt is ignored, it can only call read-only tools, so the
        ``mutating`` flag on :class:`ToolDefinition` is a hard
        contract rather than a polite request.
        """
        view = ToolRegistry(dispatch_wrapper=self._dispatch_wrapper)
        with self._lock:
            for name, defn in self._tools.items():
                if defn.mutating:
                    continue
                view._tools[name] = defn
            view._capabilities.update(self._capabilities)
        return view

    def allowlist(self, names: list[str]) -> ToolRegistry:
        """Return a new registry exposing only the requested tool names.

        Mirrors :meth:`read_only_view` for the per-subagent tool filter
        driven by ``SubAgentSpec.tools``. The returned registry shares the
        source registry's ``_dispatch_wrapper`` and ``_capabilities`` but
        is fully isolated in terms of registered tools: mutating the view
        (registration / unregistration) cannot leak back into the parent.
        Unknown names are silently dropped after a ``log_debug`` so a
        stale or LLM-generated delegation name does not abort the child.
        Duplicate requested names are de-duplicated by membership but
        registration order is preserved.
        """
        view = ToolRegistry(dispatch_wrapper=self._dispatch_wrapper)
        wanted = set(names)
        with self._lock:
            for name, defn in self._tools.items():
                if name not in wanted:
                    continue
                view._tools[name] = defn
            view._capabilities.update(self._capabilities)
        if names:
            registered = set(view._tools.keys())
            missing = [n for n in names if n not in registered]
            for name in missing:
                log_debug(f"ToolRegistry.allowlist: requested tool {name!r} not registered")
        return view

    def without_approval_gated_tools(self) -> ToolRegistry:
        """Return a new registry excluding tools that need interactive approval.

        Unattended subagents (bulk-renamer deep workers, SubagentManager
        background threads) have nobody answering their approval queues: an
        approval-gated call would block the child in
        ``AgentLoop._wait_for_queue`` forever. This view drops
        ``execute_python`` and every tool whose :class:`ToolDefinition` sets
        ``requires_approval`` so the gate can never be reached. Mirrors
        :meth:`read_only_view` / :meth:`allowlist`: shares the dispatch
        wrapper and capabilities, isolated tool table.
        """
        view = ToolRegistry(dispatch_wrapper=self._dispatch_wrapper)
        with self._lock:
            for name, defn in self._tools.items():
                if name == EXECUTE_PYTHON_TOOL_NAME or defn.requires_approval:
                    continue
                view._tools[name] = defn
            view._capabilities.update(self._capabilities)
        return view

    def list_available_tools(self) -> list[ToolDefinition]:
        """Return only tools whose capability requirements are satisfied.

        Filters with ``_available()`` so callers (e.g. headless ``/tools``
        endpoint) see exactly the same subset the provider schema exposes.
        """
        with self._lock:
            return [t for t in self._tools.values() if self._available(t)]

    def list_names(self) -> list[str]:
        with self._lock:
            return list(self._tools.keys())

    def to_provider_format(self) -> list[dict[str, Any]]:
        """Return tool schemas in provider-compatible format.

        Returns a shallow copy of the cached list. The schema dicts are
        shared by reference — callers MUST treat them as read-only and must
        not mutate nested ``properties``/``required`` data in place. Build a
        new dict instead. (Called once per turn from the agent loop; the deep
        copy it used to do duplicated 60+ nested schemas every turn for no
        benefit, since every call site only filters the list and appends.)
        """
        with self._lock:
            if self._schema_cache is None:
                self._schema_cache = [t.to_provider_format() for t in self._tools.values() if self._available(t)]
            return list(self._schema_cache)

    def tools_catalog(self) -> str:
        """Return the rendered markdown tools catalog for the system prompt.

        The catalog is built once per registration / capability change and
        cached.  Each system-prompt build can now skip the rebuild cost
        (sorting the same 100+ tools into categories, truncating each
        description, joining into a markdown table) — the only rebuilds
        happen when a tool is registered, unregistered, or its capability
        gate toggles.  ``format_tools_catalog`` is imported lazily so this
        module does not depend on ``lucnhan.tools`` from the top of
        ``lucnhan.tools.registry`` (avoids any future re-export cycle).
        """
        with self._lock:
            cached = self._catalog_cache
        if cached is not None:
            return cached
        with self._lock:
            # Re-check after re-acquiring: another thread may have built
            # the catalog while we were unlocked.
            if self._catalog_cache is not None:
                return self._catalog_cache
            available = [t for t in self._tools.values() if self._available(t)]
            # Lazy import — keeps this method's module dependency graph
            # shallow and avoids any chance of an import cycle.
            from .catalog import format_tools_catalog

            self._catalog_cache = format_tools_catalog(available)
            return self._catalog_cache

    def _serialized_mutation(
        self,
        handler: Callable[..., Any],
        *,
        tool_name: str,
        dispatch_wrapper: Callable | None,
        cancel_event: threading.Event | None,
        timeout: float,
    ) -> Callable[..., Any]:
        """Wrap *handler* so it runs under the mutation lock, tracking nesting.

        The lock has to be held by the thread that runs the handler; the depth
        counter lets a nested mutating call (a handler re-entering the registry)
        run inline instead of queueing behind itself.

        The lock wait gets its own :data:`MUTATION_LOCK_WAIT_FACTOR` share of the
        timeout, so a call queued behind a long mutation is not reported as a
        tool timeout before it ever starts.  The execution context is bound
        *after* the lock — that is when the handler's clock should start.
        """

        def serialized(**kwargs: Any) -> Any:
            lock_wait = timeout * MUTATION_LOCK_WAIT_FACTOR
            if not self._mutate_lock.acquire(timeout=lock_wait):
                raise ToolError(
                    f"Tool {tool_name} timed out after {lock_wait}s waiting for the mutation lock",
                    tool_name=tool_name,
                )
            if cancel_event is not None and cancel_event.is_set():
                # Cancelled while queued: the user no longer wants this write.
                self._mutate_lock.release()
                raise ToolError(f"Tool {tool_name} cancelled before it started", tool_name=tool_name)
            depth = getattr(_mutation_depth, "depth", 0)
            _mutation_depth.depth = depth + 1
            try:
                return _bind_context(
                    handler,
                    dispatch_wrapper=dispatch_wrapper,
                    cancel_event=cancel_event,
                    deadline=time.monotonic() + timeout,
                )(**kwargs)
            finally:
                _mutation_depth.depth = depth
                self._mutate_lock.release()

        return serialized

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
        max_result_chars: int | None = None,
    ) -> str:
        """Execute a tool by name.

        ``max_result_chars`` overrides the result truncation limit for this
        call. Callers that consume the full body (pre-write capture for undo)
        pass a larger budget than ``TOOL_RESULT_TRUNCATE_LEN``; only
        non-cacheable tools should rely on it, since cached results are stored
        under the default cap.
        """
        with self._lock:
            defn = self._tools.get(name)
            if defn is None:
                raise ToolNotFoundError(f"Unknown tool: {name}", tool_name=name)
            if defn.handler is None:
                raise ToolError(f"Tool {name} has no handler", tool_name=name)
            if not self._available(defn):
                missing = [r for r in defn.requires if not self._capabilities.get(r, False)]
                raise ToolError(
                    f"Tool {name} unavailable — requires: {', '.join(missing)}",
                    tool_name=name,
                )
            handler = defn.handler
            timeout = defn.timeout if defn.timeout is not None else _DEFAULT_TOOL_TIMEOUT
            is_mutating = defn.mutating
            dispatch_wrapper = self._dispatch_wrapper
            needs_host_dispatch = defn.main_thread

        arguments = self._coerce_arguments(defn, arguments)

        # Check cache for read-only tools. A capped call must not read — or
        # write — the cache: entries are stored under the default cap, so a
        # clipped body would masquerade as the whole file.
        use_cache = max_result_chars is None
        if use_cache:
            cached = self._result_cache.get(name, arguments)
            if cached is not None:
                return cached

        if dispatch_wrapper is not None and needs_host_dispatch:
            handler = dispatch_wrapper(handler)

        future = None
        try:
            # Mutating tools serialize so concurrent agents don't interleave IDB
            # writes — this keeps capture_pre_state / undo records coherent.
            # The lock is taken inside the worker, not around ``submit``: a
            # handler that calls back into the registry runs on that worker, and
            # a lock held by the calling thread would deadlock it.
            if is_mutating:
                handler = self._serialized_mutation(
                    handler,
                    tool_name=name,
                    dispatch_wrapper=dispatch_wrapper,
                    cancel_event=cancel_event,
                    timeout=timeout,
                )
                if getattr(_mutation_depth, "depth", 0) > 0:
                    result = handler(**arguments)
                else:
                    future = _executor.submit(handler, **arguments)
                    result = future.result(timeout=timeout * MUTATION_LOCK_WAIT_FACTOR)
            else:
                # Deadline covers the host dispatch + handler, so handlers
                # that split host and CPU phases can clamp their own budget
                # against the same clock the registry timeout uses.
                handler = _bind_context(
                    handler,
                    dispatch_wrapper=dispatch_wrapper,
                    cancel_event=cancel_event,
                    deadline=time.monotonic() + timeout,
                )
                future = _executor.submit(handler, **arguments)
                wait = timeout * MUTATION_LOCK_WAIT_FACTOR if is_mutating else timeout
                result = future.result(timeout=wait)
        except FuturesTimeoutError:
            if future is not None:
                future.cancel()
            # ``cancel()`` is a no-op once the worker started, so a mutating
            # handler keeps writing after we give up on it: the cached reads
            # from before the timeout are no longer trustworthy.
            if is_mutating:
                self._result_cache.invalidate()
                self._notify_ida_cache_invalidation()
            raise ToolError(
                f"Tool {name} timed out after {timeout}s",
                tool_name=name,
            ) from None
        except (ToolError, ToolValidationError):
            raise
        except TypeError as e:
            raise ToolValidationError(f"Invalid arguments for {name}: {e}", tool_name=name) from e
        except Exception as e:
            raise ToolError(f"Tool {name} failed: {e}", tool_name=name) from e

        result_str = self._format_result(result)
        limit = TOOL_RESULT_TRUNCATE_LEN if max_result_chars is None else max_result_chars
        if len(result_str) > limit:
            result_str = result_str[:limit] + "\n... (truncated)"

        # Cache result for read-only tools; invalidate on mutating tools
        if use_cache:
            self._result_cache.put(name, arguments, result_str)
        if is_mutating:
            self._result_cache.invalidate()
            # Phase 5: notify host-specific caches (e.g. the IDA function
            # index) that a mutating tool changed the underlying state.
            # Imported lazily to keep this module host-agnostic.
            self._notify_ida_cache_invalidation()

        return result_str

    def invalidate_result_cache(self) -> None:
        """Drop every cached tool result.

        The cache is keyed by tool name and arguments only, so it outlives
        an IDB switch: a ``decompile_function`` result from binary A would
        be served for binary B. Callers that swap the database call this.
        """
        self._result_cache.invalidate()

    def execute_coerced(
        self, name: str, arguments: dict[str, Any], *, cancel_event: threading.Event | None = None
    ) -> str:
        """Like :meth:`execute` but assumes *arguments* are already coerced.

        The agent loop calls :meth:`coerce_arguments_for` once for
        mutating tools (so the same coerced dict is used for
        pre-state capture, the actual handler call, and the reverse
        record).  Re-running :meth:`_coerce_arguments` on the already-
        coerced dict is wasted work — coercing ``"30" -> 30`` is a no-op
        on the second pass but still walks every parameter and casts.

        Validation, caching, timeout, mutating invalidation, exception
        wrapping, and truncation behavior are preserved exactly.  The
        cache key is the *coerced* arguments dict, which matches what
        :meth:`execute` would have stored — so a follow-up
        :meth:`execute` call with the same coerced args is still a hit.

        Non-mutating tools should keep using :meth:`execute` so coercion
        is applied exactly once before the cache key is computed.
        """
        with self._lock:
            defn = self._tools.get(name)
            if defn is None:
                raise ToolNotFoundError(f"Unknown tool: {name}", tool_name=name)
            if defn.handler is None:
                raise ToolError(f"Tool {name} has no handler", tool_name=name)
            if not self._available(defn):
                missing = [r for r in defn.requires if not self._capabilities.get(r, False)]
                raise ToolError(
                    f"Tool {name} unavailable — requires: {', '.join(missing)}",
                    tool_name=name,
                )
            handler = defn.handler
            timeout = defn.timeout if defn.timeout is not None else _DEFAULT_TOOL_TIMEOUT
            is_mutating = defn.mutating
            dispatch_wrapper = self._dispatch_wrapper
            needs_host_dispatch = defn.main_thread

        # Cache check uses coerced args as key — matches :meth:`execute`
        # behavior for repeat calls.
        cached = self._result_cache.get(name, arguments)
        if cached is not None:
            return cached

        if dispatch_wrapper is not None and needs_host_dispatch:
            handler = dispatch_wrapper(handler)

        # Serialized like :meth:`execute` — but the lock is taken *inside* the
        # worker, not around ``submit``/``result``: a handler that calls back
        # into the registry (bulk_renamer) runs on that worker, and a lock held
        # by the calling thread would deadlock it. This is the path the agent
        # loop uses for every tool call, so without it the "don't interleave
        # IDB writes" invariant only held for the rare direct ``execute``
        # callers while parallel subagents raced. The context is bound inside
        # the wrapper for the same reason: it starts once the lock is held.
        if is_mutating:
            handler = self._serialized_mutation(
                handler,
                tool_name=name,
                dispatch_wrapper=dispatch_wrapper,
                cancel_event=cancel_event,
                timeout=timeout,
            )
        else:
            handler = _bind_context(
                handler,
                dispatch_wrapper=dispatch_wrapper,
                cancel_event=cancel_event,
                deadline=time.monotonic() + timeout,
            )

        # A mutating handler running on a worker already holds the lock; a
        # nested call that went back to the pool would wait on a second worker
        # for a lock its own caller holds. Run it inline on that thread instead
        # — the reentrant lock admits it, and no timeout is enforceable inline.
        nested_mutation = is_mutating and getattr(_mutation_depth, "depth", 0) > 0

        future = None
        try:
            if nested_mutation:
                result = handler(**arguments)
            else:
                future = _executor.submit(handler, **arguments)
                wait = timeout * MUTATION_LOCK_WAIT_FACTOR if is_mutating else timeout
                result = future.result(timeout=wait)
        except FuturesTimeoutError:
            if future is not None:
                future.cancel()
            # ``cancel()`` is a no-op once the worker started, so a mutating
            # handler keeps writing after we give up on it: the cached reads
            # from before the timeout are no longer trustworthy.
            if is_mutating:
                self._result_cache.invalidate()
                self._notify_ida_cache_invalidation()
            raise ToolError(
                f"Tool {name} timed out after {timeout}s",
                tool_name=name,
            ) from None
        except (ToolError, ToolValidationError):
            raise
        except TypeError as e:
            raise ToolValidationError(f"Invalid arguments for {name}: {e}", tool_name=name) from e
        except Exception as e:
            raise ToolError(f"Tool {name} failed: {e}", tool_name=name) from e

        result_str = self._format_result(result)
        if len(result_str) > TOOL_RESULT_TRUNCATE_LEN:
            result_str = result_str[:TOOL_RESULT_TRUNCATE_LEN] + "\n... (truncated)"

        self._result_cache.put(name, arguments, result_str)
        if is_mutating:
            self._result_cache.invalidate()
            self._notify_ida_cache_invalidation()

        return result_str

    def execute_current_thread(
        self, name: str, arguments: dict[str, Any], *, cancel_event: threading.Event | None = None
    ) -> str:
        """Execute a tool directly on the current thread (no thread-pool dispatch).

        Use this when you are already running on a designated work thread
        (e.g. the IDA main thread) and submitting to the thread pool would
        cause a deadlock — the pool worker would wait for
        ``ida_kernwin.execute_sync`` while the caller blocks on the future.

        Validates, coerces, caches, and truncates like ``execute()``, but
        does **not** enforce the thread-pool timeout (``tool_timeout``) —
        the caller is responsible for any deadline.  A ``ToolExecutionContext``
        is still installed (with ``deadline=None``, since nothing enforces
        one here) so handlers can read ``cancel_event`` and dispatch their
        own host sections exactly as they would under :meth:`execute`.
        """
        with self._lock:
            defn = self._tools.get(name)
            if defn is None:
                raise ToolNotFoundError(f"Unknown tool: {name}", tool_name=name)
            if defn.handler is None:
                raise ToolError(f"Tool {name} has no handler", tool_name=name)
            if not self._available(defn):
                missing = [r for r in defn.requires if not self._capabilities.get(r, False)]
                raise ToolError(
                    f"Tool {name} unavailable — requires: {', '.join(missing)}",
                    tool_name=name,
                )
            handler = defn.handler
            is_mutating = defn.mutating
            dispatch_wrapper = self._dispatch_wrapper
            needs_host_dispatch = defn.main_thread

        arguments = self._coerce_arguments(defn, arguments)

        cached = self._result_cache.get(name, arguments)
        if cached is not None:
            return cached

        if dispatch_wrapper is not None and needs_host_dispatch:
            handler = dispatch_wrapper(handler)

        # Inline (not via the pool) so no worker is ever left waiting on a
        # host thread the caller is itself blocking.
        handler = _bind_context(
            handler,
            dispatch_wrapper=dispatch_wrapper,
            cancel_event=cancel_event,
            deadline=None,
        )

        try:
            result = handler(**arguments)
        except (ToolError, ToolValidationError):
            raise
        except TypeError as e:
            raise ToolValidationError(f"Invalid arguments for {name}: {e}", tool_name=name) from e
        except Exception as e:
            raise ToolError(f"Tool {name} failed: {e}", tool_name=name) from e

        result_str = self._format_result(result)
        if len(result_str) > TOOL_RESULT_TRUNCATE_LEN:
            result_str = result_str[:TOOL_RESULT_TRUNCATE_LEN] + "\n... (truncated)"

        self._result_cache.put(name, arguments, result_str)
        if is_mutating:
            self._result_cache.invalidate()
            self._notify_ida_cache_invalidation()

        return result_str

    @staticmethod
    def _format_result(result: Any) -> str:
        if result is None:
            return "OK"
        if isinstance(result, str):
            return result
        if isinstance(result, (dict, list)):
            # Compact separators cut roughly 25-30% off the serialized size
            # for typical tool results (lists of function dicts, struct
            # members, etc.). Tools that need human-readable output already
            # return a formatted string explicitly, so this only affects
            # the implicit dict/list path.
            return json.dumps(result, separators=(",", ":"), default=str)
        return str(result)

    @staticmethod
    def _notify_ida_cache_invalidation() -> None:
        """Best-effort hook for IDA host caches after a mutating tool.

        Phase 5 of the performance plan: the IDA function index is a
        per-binary cache keyed on the underlying IDB state.  When a
        mutating tool (``rename_function``, ``set_type``, ...) changes
        that state, the index must be invalidated or subsequent
        ``list_functions`` / ``search_functions`` / xref tool calls
        return stale results.

        Imported lazily because ``lucnhan.tools.registry`` is
        host-agnostic.  In non-IDA environments the import fails and
        this is a no-op.
        """
        try:
            from lucnhan.ida.tools import function_index

            function_index.invalidate_function_index()
        except ImportError:
            pass
