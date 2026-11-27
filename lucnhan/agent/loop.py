"""Agent loop: generator-based turn cycle with tool orchestration."""

from __future__ import annotations

import dataclasses
import json
import math
import os
import queue
import random
import sqlite3
import threading
import time
import traceback
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from dataclasses import replace as dataclass_replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..memory.authority import MemoryWriteAuthority
    from ..memory.service import BinaryMemoryService

from .. import constants
from ..core.config import LucNhanConfig
from ..core.errors import (
    CancellationError,
    ProviderError,
    RateLimitError,
    StreamStallError,
    ToolError,
    ToolNotFoundError,
)
from ..core.logging import log_debug, log_error, log_info, log_warning
from ..core.sanitize import (
    MEMORY_MAX_CHARS,
    sanitize_skill_body,
    sanitize_tool_result,
    strip_injection_markers,
    strip_iocs,
    strip_lone_surrogates,
)
from ..core.types import (
    AttemptUsage,
    LLMRequestContext,
    Message,
    Role,
    TokenUsage,
    ToolCall,
    ToolResult,
    TurnDisposition,
    TurnOutcome,
    coerce_token_count,
)
from ..providers.base import LLMProvider
from ..skills.registry import SkillRegistry
from ..state.session import SessionState
from ..tools.coercion import coerce_bool
from ..tools.registry import ToolRegistry
from ..tools.traceback_classifier import TracebackClassification
from ..tools.validate_idapython import validate_idapython
from .context_window import ContextWindowManager
from .exploration_mode import (
    ExplorationPhase,
    ExplorationState,
    Finding,
    FunctionInfo,
    KnowledgeBase,
    PatchRecord,
)
from .loop_commands import (
    ACTIVE_GOAL_METADATA_KEY,
    _handle_doctor_command,
    _handle_goal_command,
    _handle_knowledge_command,
    _handle_mcp_command,
    _handle_memory_command,
    _handle_report_command,
    _handle_undo_command,
    _handle_verify_command,
    normalize_goal,
)
from .loop_guard import (
    DEFAULT_CEILING_TOKENS,
    LoopGuardSnapshot,
    StreamLoopGuard,
    resolve_loop_guard_profile,
)
from .minify import minify_messages, minify_text
from .modes.a2a import run_a2a_mode
from .modes.exploration import run_exploration_mode
from .modes.normal import run_normal_loop
from .modes.orchestra import run_orchestra_mode
from .modes.plan import run_plan_mode
from .modes.research import run_research_mode
from .mutation import (
    UNDO_CAPTURE_RESULT_CAP,
    MutationRecord,
    build_reverse_record,
    capture_pre_state,
)
from .progress import ProgressTracker, RepeatKind
from .pseudo_tool_schemas import (
    ASK_USER_SCHEMA,
    DELEGATE_EXTERNAL_TASK_SCHEMA,
    EXPLORATION_REPORT_SCHEMA,
    PHASE_TRANSITION_SCHEMA,
    RESEARCH_NOTE_SCHEMA,
    SAVE_MEMORY_SCHEMA,
    SPAWN_SUBAGENT_SCHEMA,
)
from .reminders import (
    NO_PROGRESS_REMINDER,
    TOOL_REPEAT_REMINDER,
    ReminderKind,
    ReminderScheduler,
)
from .subagent import SubagentRunner
from .subagent_manager import SubagentStatus
from .system_prompt import build_system_prompt
from .turn import TurnEvent, TurnEventType

_MIN_CONTEXT_WINDOW_TOKENS = 8_000

# Backward-compat alias — the canonical key now lives in loop_commands
# so the parser, the state-only handler, and the prompt builder all
# share one source of truth.
_GOAL_METADATA_KEY = ACTIVE_GOAL_METADATA_KEY

# Default concurrency ceiling for parallel subagents, and an absolute hard
# ceiling applied regardless of what ``subagent_max_concurrent`` is configured
# to, so a misconfiguration can never launch an unbounded fan-out.
_DEFAULT_SUBAGENT_MAX_CONCURRENT = 4
_HARD_SUBAGENT_MAX_CONCURRENT = 16

# How long the parent loop blocks between cancellation re-checks while waiting
# for a subagent slot or for spawned children to reach a terminal state. Real
# blocking wait (not busy spin): workers signal ``SubagentManager._done_event``
# so pending waits wake promptly on completion.
_SUBAGENT_WAIT_POLL_SECONDS = 0.5

# Fallback provider retry count when ``config.max_retries`` is unset/zero,
# and the sleep granularity for retries.  The backoff *base* and *ceiling*
# are configurable (``retry_base_delay_ms`` / ``retry_max_delay_ms``) and
# jittered per attempt so concurrent clients do not resynchronise.
_DEFAULT_MAX_RETRIES = 3
_RETRY_POLL_SECONDS = 0.5

# How many times an empty provider response (no text, no tool calls) is
# retried before the turn is failed.  An empty response carries no
# committed state, so retrying it can never replay side effects.
_EMPTY_RESPONSE_RETRIES = 2

# Request-local suffix appended to the system prompt when retrying after
# an empty response — it tells the model to actually produce something.
_EMPTY_RESPONSE_SUFFIX = (
    "Your previous response was empty. Produce the next concrete step now: either a tool call or a short answer."
)

# High-confidence mutating tools for which post-state verification runs.
_VERIFY_MUTATION_TOOLS: frozenset[str] = frozenset(
    {
        "rename_function",
        "rename_address",
        "set_comment",
        "set_function_comment",
        "set_pseudocode_comment",
    }
)


@dataclass
class _StreamToolState:
    """Ordered per-tool-call state during streaming.

    Tracks the lifecycle of each tool call by **start order** (the order
    in which ``is_tool_call_start`` arrived).  At stream finalisation
    time we walk this list to find the contiguous safe prefix: every
    state before the first incomplete/errored state is safe; the broken
    state and all states after it are discarded.

    For GLM providers, malformed JSON does NOT fall back to ``{}`` --
    ``parse_error`` is set and the call is discarded.  For non-GLM
    providers the existing ``{}`` + warning fallback is preserved.
    """

    id: str
    name: str = ""
    raw_args: list[str] = field(default_factory=list)
    started: bool = False
    ended: bool = False
    parsed_arguments: dict[str, Any] | None = None
    parse_error: str = ""


_FAILURE_PREFIXES = (
    "failed",
    "error:",
    "error ",
    "decompilation failed",
    "decompilation returned none",
    "no function",
    "no segment",
    "no decompilation",
    "hex-rays not available",
    "hex-rays decompiler not available",
    "ida_typeinf not available",
    "idc module not available",
)

_FAILURE_SUBSTRINGS = (
    " not found",
    " not available",
    "outside function",
    "outside segment",
)


# Orchestra temporary safety gate. The Orchestra execution path is
# disabled pending its shared execution-policy and context-isolation
# hardening (see docs/superpowers/specs/2026-07-22-memory-durability-and-
# orchestra-gate-design.md §10). The command remains recognized so users
# receive a precise disabled message instead of an unknown-command error;
# the early gate below returns one ``TEXT_DONE`` event and exits before
# skill resolution, session append, prompt/schema construction, retrieval,
# provider call, or tool execution.
#
# Focused legacy tests may monkeypatch this constant to ``True`` only
# inside the test process; production defaults remain disabled.
_ORCHESTRA_ENABLED = False

#: Ceiling for an LLM-chosen ``spawn_subagent`` turn budget. Each turn is a
#: full provider call, so 100 is already a very long autonomous run.
_MAX_SUBAGENT_TURNS = 100

#: Tool calls executed from a single assistant turn; the rest are refused.
_MAX_TOOL_CALLS_PER_TURN = 40

#: Longest tool name echoed into the audit trail / undo log.
_MAX_AUDIT_TOOL_NAME = 64


def _audit_tool_name(tool_name: str) -> str:
    """Collapse an attacker-chosen tool name into one short printable run.

    A tool name is written by the provider (or by an MCP server we do not
    control) and is echoed into the mutation log, the undo stack and every
    ``/undo`` listing; a name carrying newlines or thousands of characters
    would wreck those one-line surfaces.
    """
    printable = "".join(ch if ch.isprintable() else " " for ch in tool_name)
    collapsed = " ".join(printable.split()) or "(unnamed tool)"
    return collapsed[:_MAX_AUDIT_TOOL_NAME]


_ORCHESTRA_DISABLED_MESSAGE = (
    "Orchestra is temporarily disabled while its execution and context isolation contracts are being hardened."
)


def _result_indicates_failure(result: str) -> bool:
    """Heuristic check: does the tool result string indicate a clear failure?"""
    if not isinstance(result, str):
        return False
    lower = result.strip().lower()
    if lower.startswith(_FAILURE_PREFIXES):
        return True
    return any(needle in lower for needle in _FAILURE_SUBSTRINGS)


@dataclasses.dataclass(frozen=True)
class _MutationVerification:
    """Result of post-state mutation verification.

    *ok* is ``True`` when the mutating tool is confirmed to have
    succeeded.  *reason* carries a human-readable explanation when
    ``ok`` is ``False``.
    """

    ok: bool
    reason: str = ""


@dataclasses.dataclass
class _ParsedCommand:
    """Result of parsing a user message for slash-command prefixes."""

    message: str
    use_plan_mode: bool = False
    use_exploration_mode: bool = False
    explore_only: bool = False
    use_research_mode: bool = False
    use_orchestra_mode: bool = False
    use_a2a_mode: bool = False  # /a2a <agent> <message...> direct delegation
    direct_command: str = ""
    direct_arg: str = ""  # remainder after the direct command token
    # When set, the run loop should store this goal in
    # ``session.metadata[ACTIVE_GOAL_METADATA_KEY]`` BEFORE building
    # the system prompt so the freshly constructed prompt includes the
    # `## Active Goal` section. Used by ``/goal <objective>``.
    goal_to_set: str = ""


def _parse_user_command(user_message: str) -> _ParsedCommand:
    """Strip slash-command prefixes and return a _ParsedCommand descriptor.

    Direct commands (/goal, /memory, /undo, /mcp, /doctor) set `direct_command`.
    Mode prefixes (/plan, /modify, /explore) set the corresponding flag and
    strip the prefix from `message`.  Plain messages are returned unchanged.
    """
    stripped = user_message.strip()
    lower = stripped.lower()
    if lower.startswith("/plan "):
        return _ParsedCommand(message=stripped[6:].strip(), use_plan_mode=True)
    if lower.startswith("/modify "):
        return _ParsedCommand(message=stripped[8:].strip(), use_exploration_mode=True)
    if lower.startswith("/explore "):
        return _ParsedCommand(
            message=stripped[9:].strip(),
            use_exploration_mode=True,
            explore_only=True,
        )
    if lower.startswith("/research "):
        return _ParsedCommand(message=stripped[10:].strip(), use_research_mode=True)
    if lower == "/goal" or lower.startswith("/goal "):
        arg = stripped[5:].strip()
        # `/goal <objective>` (anything that is not the state-only
        # clear/reset/unset commands) becomes a normal run for the
        # objective text, with the parsed goal recorded so the loop
        # updates ``session.metadata`` before the system prompt is
        # built. State-only forms keep the direct-command path so they
        # stay as immediate UI acknowledgements.
        if arg and arg.lower() not in {"clear", "reset", "unset"}:
            goal = normalize_goal(arg)
            if goal:
                return _ParsedCommand(message=goal, goal_to_set=goal)
        return _ParsedCommand(
            message=stripped,
            direct_command="/goal",
            direct_arg=arg,
        )
    if lower == "/memory":
        return _ParsedCommand(message=stripped, direct_command="/memory")
    if lower.startswith("/undo"):
        return _ParsedCommand(
            message=stripped,
            direct_command="/undo",
            direct_arg=stripped,
        )
    if lower == "/mcp":
        return _ParsedCommand(message=stripped, direct_command="/mcp")
    if lower == "/doctor":
        return _ParsedCommand(message=stripped, direct_command="/doctor")
    if lower == "/knowledge" or lower.startswith("/knowledge "):
        return _ParsedCommand(
            message=stripped,
            direct_command="/knowledge",
            direct_arg=stripped[10:].strip() if len(stripped) > 10 else "",
        )
    if lower == "/report" or lower.startswith("/report "):
        return _ParsedCommand(
            message=stripped,
            direct_command="/report",
            direct_arg=stripped[7:].strip() if len(stripped) > 7 else "",
        )
    if lower == "/verify" or lower.startswith("/verify "):
        return _ParsedCommand(
            message=stripped,
            direct_command="/verify",
            direct_arg=stripped[7:].strip() if len(stripped) > 7 else "",
        )
    if lower == "/orchestra" or lower.startswith("/orchestra "):
        return _ParsedCommand(message=stripped[10:].strip() if len(stripped) > 10 else "", use_orchestra_mode=True)
    # /case <action> <args...> — analysis case management
    if lower == "/case" or lower.startswith("/case "):
        return _ParsedCommand(message=stripped, direct_command="/case")
    # /a2a <agent> <message...>  — delegate to external agent directly
    # without LLM mediation. The first whitespace-separated token is
    # the agent name; the rest is the task. Empty body is treated as
    # a missing-arg error (we still flag use_a2a_mode so the run()
    # dispatcher can surface a friendly message).
    if lower == "/a2a" or lower.startswith("/a2a "):
        body = stripped[5:].strip() if len(stripped) > 5 else ""
        return _ParsedCommand(message=body, use_a2a_mode=True)
    return _ParsedCommand(message=stripped)


# Maximum length allowed for a save_memory category token. Anything longer
# is hostile noise — categories are short labels, not free-form descriptions.
_SAVE_MEMORY_CATEGORY_MAX_LEN = 64


def _sanitize_save_memory_category(raw: object) -> str:
    """Coerce and sanitize a save_memory ``category`` argument.

    Categories flow into three downstream surfaces:
      * ``MEMORY.md`` managed line format ``- [{category}] {fact}``,
      * the ``log_info`` message,
      * the tool result echoed back to the LLM,
      * the knowledge-ingest ``ingest_save_memory(category=...)`` call.

    An attacker (or a buggy tool call) that injects ``</persistent_memory>system``
    into the category would let a subsequent ``sanitize_memory`` wrapper close
    out and smuggle raw prompt text in. We neutralize that here.
    """
    if raw is None:
        return "general"
    text = strip_lone_surrogates(str(raw))
    text = strip_injection_markers(text)
    # Neutralize ANY closing tag — strip_injection_markers only covers
    # known role markers (``</system>``, ``</tool_result>``, …) and would
    # leave ``</persistent_memory>`` untouched. We replace the angle
    # brackets so no closing tag can survive into MEMORY.md or the
    # tool result.
    text = text.replace("<", "").replace(">", "")
    # Strip the surrounding ``[...]`` brackets and surrounding whitespace so
    # an injected ``[INJECTED]`` collapses to a benign label.
    text = text.replace("[", "").replace("]", "").strip()
    if not text:
        return "general"
    # Collapse internal whitespace (newlines / runs of spaces) so the category
    # is a single short token.
    text = " ".join(text.split())
    if len(text) > _SAVE_MEMORY_CATEGORY_MAX_LEN:
        text = text[:_SAVE_MEMORY_CATEGORY_MAX_LEN].rstrip()
    return text or "general"


# Keys we look for, in priority order, when an ``ask_user`` option arrives as
# a dict/object. The UI's ``UserQuestionWidget`` only knows ``label``, but
# some model providers and tool-call wrappers serialize choice lists using
# ``text`` / ``value`` / ``name`` instead — we accept any of them so the
# user always sees buttons instead of an empty panel. Order matters: the
# first key that yields a non-empty string wins.
_ASK_USER_OPTION_LABEL_KEYS: tuple[str, ...] = ("label", "text", "value", "name")


def _extract_ask_user_option_label(item: object) -> str | None:
    """Return a usable label string for one ``ask_user`` option, or ``None``.

    Accepts ``str`` (returned stripped — empty/whitespace drops to ``None``),
    ``dict``/mapping (looks up ``label`` → ``text`` → ``value`` → ``name``
    in order), and arbitrary objects with a ``label``/``text``/``value``/
    ``name`` attribute (for dataclass-style payloads some tool-call adapters
    produce). Anything else is dropped: callers MUST render a real button
    label, never a raw Python ``repr`` like ``{'label': 'Yes'}``.

    The function never raises — malformed inputs are treated as ``None``
    and dropped by the caller.
    """
    try:
        if isinstance(item, str):
            stripped = item.strip()
            return stripped or None
        if isinstance(item, (dict,)):
            for key in _ASK_USER_OPTION_LABEL_KEYS:
                if key in item:
                    value = item[key]
                    if isinstance(value, str):
                        stripped = value.strip()
                        if stripped:
                            return stripped
                    elif value is not None and not isinstance(value, (list, tuple, dict, set)):
                        # Primitive scalar (int / float / bool) — stringify so
                        # ``{"value": 1}`` still surfaces as "1". Nested
                        # containers are deliberately rejected: a label whose
                        # value is itself a dict/list would otherwise render
                        # as a raw Python ``repr`` (e.g. ``{'nested': 'deep'}``),
                        # which is never useful as a button label.
                        text = str(value).strip()
                        if text:
                            return text
            return None
        # Object with attributes (dataclass, pydantic, SimpleNamespace, …).
        # We probe attribute access so adapters that produce typed objects
        # rather than dicts still work.
        for key in _ASK_USER_OPTION_LABEL_KEYS:
            value = getattr(item, key, None)
            if isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    return stripped
            elif value is not None and not isinstance(value, (list, tuple, dict, set)):
                text = str(value).strip()
                if text:
                    return text
    except (AttributeError, TypeError, ValueError):  # See docstring — this must never raise.
        return None
    return None


#: The question card renders one button per option, so a runaway list must
#: be cut. The schema advertises the same ceiling.
MAX_QUESTION_OPTIONS = 6
MAX_QUESTION_LABEL_CHARS = 120


def _normalize_ask_user_options(raw: object) -> list[str]:
    """Coerce an ``ask_user`` ``options`` argument into a clean ``list[str]``.

    LLM tool-call arguments are untrusted input: a model can (and routinely
    does) emit shapes the JSON schema never asked for. The historical
    handler accepted only ``list[str]`` and silently truncated everything
    else, which produced two user-visible defects:

      * a bare ``options="Yes"`` was iterated character-by-character and
        surfaced as three buttons labelled ``Y`` / ``e`` / ``s``;
      * an ``options=[{"label": "Yes"}, …]`` payload was dropped entirely
        because dicts failed the ``isinstance(o, str)`` filter, leaving
        the user with zero buttons and an input field that the panel had
        not locked.

    This helper normalises every shape the brief calls out into a
    ``list[str]`` of button labels, never raises, and preserves first-
    occurrence order while de-duplicating case-insensitively (so a model
    that emits ``["Yes", "yes", "YES"]`` still renders one button).

    Returned contract:

      * ``[]`` for missing, ``None``, empty, or whitespace-only input —
        the panel uses ``bool(options)`` to decide whether to lock the
        text input, so an open-ended question must yield ``[]``.
      * Exactly one element for a bare scalar ``str`` / ``int`` / ``float``
        (the LLM passed a single choice, not a list).
      * One element per usable label for list/tuple input — entries that
        can't be labelled are dropped silently.
      * Nested list/tuple input is flattened one level so a stray
        ``[["Yes", "No"]]`` still surfaces two buttons.
      * Top-level ``dict`` with no matching key is dropped entirely (never
        rendered as a Python ``repr``).
    """
    if raw is None:
        return []
    try:
        # Bare string: the common LLM bug. Treat as a single option label,
        # not as an iterable of characters.
        if isinstance(raw, str):
            stripped = raw.strip()
            return [stripped] if stripped else []

        # Bare dict: probe the label key set. No match → drop entirely.
        # We intentionally do NOT fall back to ``str(raw)`` here — a raw
        # Python ``repr`` would render as a useless button label.
        if isinstance(raw, dict):
            label = _extract_ask_user_option_label(raw)
            return [label] if label else []

        # Bare scalar (int / float / bool): stringify as a single option so
        # ``options=123`` still produces a button the user can click. Booleans
        # stringify to ``True``/``False`` which is at least actionable.
        if isinstance(raw, (int, float, bool)):
            text = str(raw).strip()
            return [text] if text else []

        # List / tuple / set: iterate. We flatten one level of nesting so
        # a stray ``[["A", "B"]]`` (some tool-call serializers emit this)
        # still surfaces its labels; deeper nesting is left alone so we
        # don't surprise callers with magical recursion.
        if isinstance(raw, (list, tuple)):
            candidates: list[str] = []
            for item in raw:
                if isinstance(item, (list, tuple)):
                    for nested in item:
                        label = _extract_ask_user_option_label(nested)
                        if label:
                            candidates.append(label)
                else:
                    label = _extract_ask_user_option_label(item)
                    if label:
                        candidates.append(label)
        else:
            # Unknown scalar type (e.g. a custom object that isn't a list,
            # dict, or string). Last-resort probe for a label attribute.
            label = _extract_ask_user_option_label(raw)
            candidates = [label] if label else []
    except (AttributeError, TypeError, ValueError):  # Never let a malformed payload raise.
        return []

    # De-duplicate case-insensitively while preserving first-occurrence
    # order. A model that emits ``["Yes", "yes", "YES"]`` should render
    # exactly one button labelled ``Yes``.
    seen: set[str] = set()
    deduped: list[str] = []
    for label in candidates:
        key = label.casefold()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(label[:MAX_QUESTION_LABEL_CHARS])
        if len(deduped) >= MAX_QUESTION_OPTIONS:
            break
    return deduped


class AgentLoop:
    """The core agentic loop: stream LLM -> execute tools -> repeat.

    Uses a generator pattern to yield TurnEvents to the UI layer.
    Runs in a background thread; IDA API calls are marshalled via @idasync.
    """

    def __init__(
        self,
        provider: LLMProvider,
        tool_registry: ToolRegistry,
        config: LucNhanConfig,
        session: SessionState,
        skill_registry: SkillRegistry | None = None,
        host_name: str = "IDA Pro",
        parent_loop: AgentLoop | None = None,
        cancel_event: threading.Event | None = None,
        unattended: bool = False,
        max_turns: int | None = None,
        mutation_log: list[MutationRecord] | None = None,
        mutation_lock: threading.Lock | None = None,
        subagent_manager: Any | None = None,
    ) -> None:
        self.provider = provider
        self.tools = tool_registry
        self.config = config
        self.session = session
        self.skills = skill_registry
        self.host_name = host_name
        # Explicit cancel_event wins over parent_loop inheritance so the
        # SubagentManager-owned event remains authoritative for orchestra
        # children. ``is not None`` (not truthiness) so the exact caller
        # object is retained.
        if cancel_event is not None:
            self._cancelled: threading.Event = cancel_event
        elif parent_loop is not None:
            self._cancelled = parent_loop._cancelled
        else:
            self._cancelled = threading.Event()
        # Only a loop that created its own event may clear it in run().
        # An event supplied via cancel_event or inherited from
        # parent_loop belongs to the caller — clearing it would silently
        # discard a user cancellation that arrived between runs.
        self._owns_cancel_event: bool = cancel_event is None and parent_loop is None
        self._running: bool = False
        self._consecutive_errors: int = 0
        self._tools_disabled_for_turn: bool = False
        # Anti-loop state: tools the agent kept re-issuing, the repeat
        # tracker that spots them, and the reminder scheduler that keeps
        # the corrective nudges rate-limited.
        self._blocked_tools: set[str] = set()
        self._progress = ProgressTracker(
            warn_at=config.tool_repeat_warn_at,
            block_at=config.tool_repeat_block_at,
            stop_at=config.tool_repeat_stop_at,
        )
        self._reminders = ReminderScheduler()
        # Subagents share the parent's queues so UI signals reach them.
        self._user_answer_queue: queue.Queue[str] = (
            parent_loop._user_answer_queue if parent_loop else queue.Queue(maxsize=1)
        )
        self._tool_approval_queue: queue.Queue[str] = (
            parent_loop._tool_approval_queue if parent_loop else queue.Queue(maxsize=1)
        )
        # One decision at a time: the queue holds a single item and the
        # decision is not tagged with a tool-call id, so two concurrent
        # requests (parallel subagents) would otherwise let the wrong thread
        # consume the answer — and "allow for this chat" would then flip the
        # script flag instead of the plain-tool flag.
        self._tool_approval_lock: threading.Lock = parent_loop._tool_approval_lock if parent_loop else threading.Lock()
        #: Id of the tool call currently waiting for a decision. A click that
        #: lands after the request is gone must not approve the NEXT call.
        self._pending_approval_id: str | None = None
        #: Same guard for ``ask_user``: an answer typed after the prompt is
        #: gone must not answer the next question.
        self._pending_question_id: str | None = None
        self._approval_queue: queue.Queue[str] = parent_loop._approval_queue if parent_loop else queue.Queue(maxsize=1)
        self._always_allow_scripts: bool = parent_loop._always_allow_scripts if parent_loop else False
        # "Always allow" for non-script tools. Kept apart from the script
        # flag so allowing one never silently allows the other.
        self._always_allow_tools: bool = parent_loop._always_allow_tools if parent_loop else False
        # True while a prompt for the current call was really shown
        # (always-allow and unattended paths never show one), so a tool
        # gated twice in one call is not asked twice.
        self._approval_prompted_id: str | None = None
        # Unattended loops run without an attached UI: nobody answers
        # approval/question queues, so interactive gates must be removed from
        # the tool surface and rejected at dispatch (see _build_tools_schema
        # and the _unattended guards in the tool handlers).
        self._unattended: bool = unattended
        # Hard turn ceiling for the normal-mode loop. ``None`` means fall
        # back to the legacy 100-turn default in ``run_normal_loop`` so
        # top-level callers (and existing tests) are unchanged. Subagents
        # set this from SubagentRunner._build_loop to enforce their
        # per-run budget as a hard ceiling rather than just an advisory
        # prompt-text instruction.
        self._max_turns: int | None = max_turns
        self.plan_mode = False

        # Post-error docs-review: max 1 reviewer call per user message.
        # Reset at the start of run() so each user task gets a fresh budget.
        self._docs_reviewer_invoked: bool = False

        # Context window manager — compacts history when approaching limits
        ctx_window = getattr(config.provider, "context_window", 0) or 128000
        self._context_manager = ContextWindowManager(
            max_tokens=ctx_window,
            compaction_threshold=0.8,
        )
        # Compaction no-progress guard: compaction that does not shrink the
        # conversation is pure waste, so it is suspended after two futile
        # passes and resumed only once the history grew enough to make a
        # new attempt worthwhile.
        self._compaction_no_progress = 0
        self._compaction_suspended = False
        self._compaction_suspend_at = 0

        # get_binary_info scans every function in the IDB (idautils.Functions)
        # and is static per binary — cache per idb_path instead of paying a
        # full-IDB scan on every user message.
        self._binary_info_cache: tuple[str, str] | None = None

        # Central memory service (set by controller when binary identity is
        # resolved). When None, save_memory and /memory report central memory
        # unavailable. Children inherit the parent's wiring so a subagent
        # advertising save_memory can actually write — the WorkspaceStore
        # serializes every access on an RLock, so sharing one instance across
        # parent and subagent threads is safe. Anything a child still must not
        # reach (case switching via /case) stays owned by the controller via
        # _memory_manager, which is deliberately NOT inherited.
        self.memory_service: BinaryMemoryService | None = (
            parent_loop.memory_service if parent_loop is not None else None
        )
        self._memory_authority: MemoryWriteAuthority | None = (
            parent_loop._memory_authority if parent_loop is not None else None
        )
        # Controllers pass session-owned history and its lock across root runs.
        # Standalone/child loops keep private history for the subagent handoff.
        self._mutation_lock = threading.Lock() if mutation_lock is None else mutation_lock
        self._mutation_log: list[MutationRecord] = [] if mutation_log is None else mutation_log

        # Exploration mode state (populated when /modify or /explore is used)
        self._exploration_state: ExplorationState | None = None
        self._last_knowledge_base: KnowledgeBase | None = None

        # Research mode state (populated when /research is used)
        from .modes.research import ResearchState as _RS

        self._research_state: _RS | None = None

        # SubagentManager shared with the UI (Agents tab + chat cards).
        # When set, every spawn_subagent in this loop's tree registers with
        # that manager so the UI polls one event queue. None in headless /
        # test constructions, where a private manager is built on first use.
        self._subagent_manager: Any | None = subagent_manager

    @property
    def unattended(self) -> bool:
        """True when no UI is attached to answer approval/question gates."""
        return self._unattended

    def _get_or_create_subagent_manager(self) -> Any:
        """Return the SubagentManager used for spawn_subagent fan-out.

        The UI injects a shared manager at construction so chat-spawned
        children land in the Agents tab. Headless callers and tests get a
        private manager built from this loop's own provider/registry, cached
        so every spawn in the loop reuses the same registry.
        """
        if self._subagent_manager is not None:
            return self._subagent_manager
        from .subagent_manager import SubagentManager

        self._subagent_manager = SubagentManager(
            provider=self.provider,
            tool_registry=self.tools,
            config=self.config,
            host_name=self.host_name,
            skill_registry=self.skills,
        )
        return self._subagent_manager

    def drain_mutations(self) -> list[MutationRecord]:
        """Return this loop's mutation records and clear the log.

        Used by :class:`SubagentRunner` to hand a finished child run's
        mutations to the parent loop's /undo log.
        """
        with self._mutation_lock:
            records = list(self._mutation_log)
            self._mutation_log.clear()
            return records

    def record_mutations(self, records: list[MutationRecord]) -> None:
        """Append mutation records to this loop's /undo log.

        Thread-safe: subagent threads call this concurrently with the
        loop's own appends.
        """
        if not records:
            return
        with self._mutation_lock:
            self._mutation_log.extend(records)

    def mutation_records(self) -> list[MutationRecord]:
        """Ordered snapshot of this loop's /undo stack (does not clear it).

        ``drain_mutations`` is destructive and belongs to the
        subagent hand-off path; callers that only need to *read* the
        stack (the session controller, for the UI snapshot) get a
        non-destructive view under the same lock.
        """
        with self._mutation_lock:
            return list(self._mutation_log)

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def last_knowledge_base(self) -> KnowledgeBase | None:
        """The knowledge base from the most recent exploration run."""
        if self._exploration_state is not None:
            return self._exploration_state.knowledge_base
        return self._last_knowledge_base

    def _clear_exploration_state(self) -> None:
        """Save knowledge base and reset exploration state."""
        if self._exploration_state is not None:
            self._last_knowledge_base = self._exploration_state.knowledge_base
            self._exploration_state = None

    def _ensure_research_state(self) -> None:
        """Lazily create a minimal ResearchState for continuation after cancel."""
        if self._research_state is not None:
            return
        from .modes.research import ResearchState

        idb_dir = os.path.dirname(self.session.idb_path) if self.session.idb_path else os.getcwd()
        notes_dir = os.path.join(idb_dir, "notes")
        os.makedirs(notes_dir, exist_ok=True)
        self._research_state = ResearchState(
            notes_dir=notes_dir,
            max_explore_turns=self.config.exploration_turn_limit,
        )

    def _ensure_exploration_state(self) -> ExplorationState:
        """Lazily create a minimal ExplorationState for continuation after cancel.

        ``explore_only`` must match the active mode so resumed
        research findings still auto-ingest (Plan §5.46) while
        resumed ``/explore`` findings remain provisional until the
        post-explore finalizer verifies them.
        """
        if self._exploration_state is None:
            active = self.session.metadata.get("active_mode", "")
            explore_only = active == "exploration"
            self._exploration_state = ExplorationState(explore_only=explore_only)
        return self._exploration_state

    def cancel(self) -> None:
        """Cancel the current run and drop any decision it left queued.

        Nothing disables an approval widget when a turn is cancelled, so a
        click that lands after the waiter unwound would otherwise be consumed
        by the NEXT request without a prompt.
        """
        self._cancelled.set()
        self._drain_queue(self._tool_approval_queue)
        self._drain_queue(self._user_answer_queue)
        self._drain_queue(self._approval_queue)

    def _drain_queue(self, q: queue.Queue[str]) -> None:
        """Remove any stale item from a maxsize=1 queue (non-blocking)."""
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break

    def submit_user_answer(self, answer: str, question_id: str | None = None) -> bool:
        """Submit an answer to an ask_user question (called from UI thread).

        With *question_id*, the answer is dropped when a different question is
        the one waiting (a late click on a stale prompt).  Returns whether the
        answer was delivered.
        """
        if question_id is not None and self._pending_question_id not in (None, question_id):
            return False
        self._drain_queue(self._user_answer_queue)
        self._user_answer_queue.put(answer)
        return True

    def submit_tool_approval(self, decision: str, tool_call_id: str | None = None) -> bool:
        """Submit tool approval decision: 'allow', 'allow_all', or 'deny'.

        With *tool_call_id*, the decision is dropped when a different call is
        the one waiting (a late click on a stale button). Returns whether the
        decision was delivered.
        """
        if tool_call_id is not None and self._pending_approval_id not in (None, tool_call_id):
            return False
        self._drain_queue(self._tool_approval_queue)
        self._tool_approval_queue.put(decision)
        return True

    def submit_approval(self, decision: str) -> None:
        """Submit orchestra delegation approval decision: 'approve' or 'deny'."""
        self._drain_queue(self._approval_queue)
        self._approval_queue.put(decision)

    def get_approval_queue(self) -> queue.Queue[str]:
        """Return the orchestra approval queue for UI routing."""
        return self._approval_queue

    def _check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise CancellationError("Agent run cancelled")

    def _wait_for_queue(self, q: queue.Queue[str]) -> str:
        """Block until a value arrives on `q`, checking for cancellation.

        The drain of stale decisions happens at the publish site, not here: a
        decision can legitimately arrive between the yield and this call.
        """
        while True:
            self._check_cancelled()
            try:
                return q.get(timeout=0.5)
            except queue.Empty:
                continue  # poll timeout — retry until item arrives or cancelled

    def _handle_case_command(self, user_message: str) -> Generator[TurnEvent, None, None]:
        """Handle /case slash commands."""
        from ..memory.case_commands import dispatch_case_command, parse_case_command

        parsed = parse_case_command(user_message)
        if parsed is None:
            yield TurnEvent.text_done("Invalid /case command.")
            return

        if self.memory_service is None:
            yield TurnEvent.text_done("Central memory is not available for this binary.")
            return

        try:
            from ..memory.case_repository import CaseRepository
            from ..memory.case_service import CaseMemoryService

            # Build case repository and service from the current session's memory binding
            session = self.session
            if not session.binary_memory_id:
                yield TurnEvent.text_done("No active binary workspace binding.")
                return

            # Access the manager through the controller (if available) or create a temporary one

            manager = getattr(self, "_memory_manager", None)
            if manager is None:
                yield TurnEvent.text_done("Case operations require an active controller session.")
                return

            cases = CaseRepository(manager._registry, manager.locator)
            case_service = CaseMemoryService(cases, binary_repository=self.memory_service.repository)
            result = dispatch_case_command(
                parsed,
                case_repository=cases,
                case_service=case_service,
                manager=manager,
                authority=self._memory_authority,
                context=manager.run_context(),
            )
            yield TurnEvent.text_done(result)
        except Exception as e:
            # Log the full exception for diagnostics but keep the chat message
            # generic — the raw traceback could leak internal paths or config.
            log_debug(f"/case command failed: {e!r}")
            yield TurnEvent.error_event("Case command failed.")

    def _build_system_prompt(self) -> str:
        profile = self.config.get_active_profile()
        binary_info = None
        current_address = None
        current_function = None

        if self.config.auto_context and not profile.hide_binary_metadata:
            try:
                idb_key = self.session.idb_path
                if self._binary_info_cache is not None and self._binary_info_cache[0] == idb_key:
                    binary_info = self._binary_info_cache[1]
                else:
                    binary_info = self.tools.execute("get_binary_info", {})
                    self._binary_info_cache = (idb_key, binary_info)
            except Exception as e:
                log_debug(f"get_binary_info failed: {e}")
            try:
                current_address = self.tools.execute("get_cursor_position", {})
                current_function = self.tools.execute("get_current_function", {})
            except Exception as e:
                log_debug(f"cursor/function context failed: {e}")

        skill_summary = None
        if self.skills:
            skill_summary = self.skills.get_summary_for_prompt()

        # Central memory prompt sources: structured facts from SQLite and
        # manual notes from unmanaged MEMORY.md. Both supplied by
        # BinaryMemoryService when wired, otherwise stay empty.
        structured_memory = ""
        manual_memory_notes = ""
        if self.memory_service is not None:
            try:
                structured_memory = self.memory_service.structured_context(max_chars=MEMORY_MAX_CHARS)
                manual_memory_notes = self.memory_service.manual_notes_context()
            except Exception as e:
                log_debug(f"central memory context load failed: {e}")

        # Retrieved knowledge — per-turn compilation of stored memories,
        # entities, relations, and note excerpts relevant to the current
        # cursor/function/goal. Disabled via ``knowledge_enabled`` config
        # field, so users running with knowledge off get no overhead.
        extra_context = self._build_retrieved_knowledge_section(
            current_address=current_address,
            current_function=current_function,
            profile=profile,
        )

        return build_system_prompt(
            host_name=self.host_name,
            binary_info=binary_info,
            current_function=current_function,
            current_address=current_address,
            extra_context=extra_context,
            active_goal=self.session.metadata.get(_GOAL_METADATA_KEY, ""),
            tool_names=self.tools.list_names(),
            skill_summary=skill_summary,
            profile=profile,
            # Cached — first call rebuilds, every subsequent call returns
            # the same string.  Invalidation happens when a tool is
            # registered/unregistered or capabilities change.
            tools_table=self.tools.tools_catalog(),
            structured_memory=structured_memory,
            manual_memory_notes=manual_memory_notes,
            hide_strings=bool(self.config.hide_strings),
        )

    def _build_retrieved_knowledge_section(
        self,
        current_address: str | None,
        current_function: str | None,
        profile,
    ) -> str:
        """Return the per-turn Retrieved Knowledge block, or "" if disabled/unavailable."""
        try:
            if not getattr(self.config, "knowledge_enabled", True):
                return ""

            active_mode = self.session.metadata.get("active_mode", "normal") or "normal"
            active_goal = self.session.metadata.get(_GOAL_METADATA_KEY, "")

            # Compute the retrieval budget ONCE so both the SQLite and JSONL
            # paths honor the user's ``knowledge_max_context_items`` /
            # ``knowledge_max_context_chars`` config. Previously the SQLite
            # branch silently passed ``budget=None``, falling back to the
            # default ``NORMAL_BUDGET`` and ignoring user caps.
            from ..memory.context import budget_from_config

            budget = budget_from_config(self.config, active_mode=active_mode)

            # Prefer SQLite when the central memory service is wired.
            if self.memory_service is not None:
                from ..memory.sqlite_retrieval import repository_to_retrieval_pack

                pack = repository_to_retrieval_pack(
                    self.memory_service.repository,
                    current_address=current_address,
                    current_function=current_function,
                    active_mode=active_mode,
                    active_goal=active_goal,
                    budget=budget,
                )
            else:
                # Fallback: JSONL store via the legacy ingest/retrieve path.
                from ..memory.context import RetrievalQuery
                from ..memory.ingest import make_store
                from ..memory.retrieve import retrieve as jsonl_retrieve

                store, paths = make_store(self.session.idb_path)
                if store is None or paths is None:
                    return ""

                func_name = ""
                if current_function:
                    # Try to extract a name like "func_name @ 0x401000" —
                    # the second line of ``get_current_function`` output
                    # is the name when present.
                    for line in (current_function or "").splitlines():
                        line = line.strip()
                        if not line or line.lower().startswith("address") or line.lower().startswith("function:"):
                            continue
                        func_name = line
                        break

                query = RetrievalQuery(
                    text=" ".join(
                        filter(
                            None,
                            [
                                current_address or "",
                                current_function or "",
                                func_name,
                                active_goal,
                            ],
                        )
                    ),
                    address=current_address or "",
                    function_name=func_name,
                    active_goal=active_goal,
                    active_mode=active_mode,
                )
                pack = jsonl_retrieve(
                    store,
                    paths,
                    query,
                    max_memories=budget.max_memories,
                    max_entities=budget.max_entities,
                    max_relations=budget.max_relations,
                    max_notes=budget.max_notes,
                    expand_relations=True,
                )

            # Both paths share the same renderer.
            from ..memory.context import build_retrieval_metadata, build_section_from_pack

            section = build_section_from_pack(pack)
            # Record retrieval metadata so the UI can show a compact
            # retrieved-knowledge indicator when configured.  Reuse the
            # same pack we just built — do NOT re-run retrieve.
            try:
                meta = build_retrieval_metadata(pack)
                self.session.metadata["last_knowledge_retrieval"] = meta
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                log_debug(f"knowledge retrieval metadata build failed: {exc!r}")

            return section
        except Exception as e:
            log_debug(f"retrieved knowledge section failed: {e}")
            return ""

    def _resolve_skill(self, user_message: str) -> tuple:
        """Rewrite user message if it matches a skill.

        Checks explicit /slug invocation first, then falls back to
        trigger pattern matching on the user's natural language.

        Returns (rewritten_message, skill_or_None). Plan-mode skills are
        the exception: the message is returned unrewritten (the plan-mode
        runner injects the skill body exactly once via
        _SKILL_PLAN_GENERATION_PROMPT — rewriting here would duplicate it).
        """
        if not self.skills:
            return (user_message, None)

        # 1. Explicit /slug invocation
        skill, remaining = self.skills.resolve_skill_invocation(user_message)
        if skill is not None:
            log_debug(f"AgentLoop: skill invocation /{skill.slug}")
            if skill.mode == "plan":
                return (remaining, skill)
            rewritten = (
                f"[Skill: {skill.name}]\n{sanitize_skill_body(skill.body, skill.name)}\n\nUser request: {remaining}"
            )
            return (rewritten, skill)

        # 2. Trigger pattern matching on natural language
        skill = self.skills.match_triggers(user_message)
        if skill is not None:
            log_debug(f"AgentLoop: trigger-matched skill /{skill.slug}")
            if skill.mode == "plan":
                return (user_message, skill)
            rewritten = (
                f"[Skill: {skill.name}]\n{sanitize_skill_body(skill.body, skill.name)}\n\nUser request: {user_message}"
            )
            return (rewritten, skill)

        return (user_message, None)

    def _format_provider_error_for_user(self, error: ProviderError) -> str:
        """Return a user-facing provider error message for chat display."""
        provider = error.provider or self.config.provider.name or "provider"
        detail = str(error).strip() or "Request failed."

        if isinstance(error, RateLimitError):
            return f"{provider}: rate limit exceeded. {detail}"
        return f"{provider}: {detail}"

    def _stream_llm_turn(
        self,
        system_prompt: str,
        tools_schema: list | None,
        max_retries: int = 0,
        request_context: LLMRequestContext | None = None,
    ) -> Generator[TurnEvent, None, TurnOutcome]:
        """Stream one LLM call, yielding events. Retries on transient errors.

        Returns a :class:`TurnOutcome` carrying visible text, reasoning
        content, tool calls, usage, raw parts, finish reason, disposition,
        and guard trigger info.

        *max_retries* of 0 (default) reads from ``config.max_retries``.

        *request_context* carries attempt-local state (attempt number,
        recovery flag, system suffix, max_tokens override, disable_thinking)
        so the provider can adapt the payload (e.g. GLM one-shot recovery).
        When ``None``, the provider receives a default context (no suffix,
        no override, thinking enabled) and the wire payload is identical
        to the pre-context behaviour.
        """
        # Defence in depth: config load clamps this, but a config built in code
        # (tests, headless callers) can still hand us 0, which made range()
        # empty and the retry loop fall through with no attempt at all.
        if max_retries <= 0:
            max_retries = max(1, self.config.max_retries or _DEFAULT_MAX_RETRIES)
        silent_mode = self.config.silent_retry_mode

        last_error: Exception | None = None
        empty_retries = 0
        for attempt in range(max_retries):
            self._check_cancelled()
            try:
                result = yield from self._stream_llm_turn_inner(
                    system_prompt, tools_schema, request_context=request_context
                )
            except (RateLimitError, ProviderError) as e:
                is_rate_limit = isinstance(e, RateLimitError)
                if not is_rate_limit and not (e.retryable and attempt < max_retries - 1):
                    raise
                last_error = e
                log_error(f"Retryable error (attempt {attempt + 1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    if is_rate_limit:
                        # A hostile or confused server can send an absurd
                        # Retry-After; clamp so the turn keeps moving.
                        backoff = (
                            min(e.retry_after, _RETRY_AFTER_MAX) if e.retry_after > 0 else self._retry_backoff(attempt)
                        )
                    else:
                        backoff = self._retry_backoff(attempt)
                    if silent_mode:
                        yield TurnEvent.error_event(
                            f"\u23f3 Retrying in {backoff:.0f}s (attempt {attempt + 2}/{max_retries})..."
                        )
                    else:
                        yield TurnEvent.error_event(
                            f"{self._format_provider_error_for_user(e)} "
                            f"Retrying in {backoff:.0f}s (attempt {attempt + 2}/{max_retries})."
                        )
                    self._sleep_with_cancel(backoff)
                continue

            # The provider completed but produced nothing at all: no
            # text, no tool calls, no filter, no truncation, no broken
            # stream.  Nothing was committed, so retrying cannot replay
            # side effects — it can only give the model another chance
            # to answer.
            if result.disposition is TurnDisposition.FAILED:
                if empty_retries < _EMPTY_RESPONSE_RETRIES and attempt < max_retries - 1:
                    empty_retries += 1
                    backoff = self._retry_backoff(attempt)
                    yield TurnEvent.error_event(f"\u23f3 Empty response \u2014 retrying in {backoff:.0f}s...")
                    self._sleep_with_cancel(backoff)
                    # Append, never replace: the caller may already carry a
                    # suffix (the degeneracy-recovery pass does), and the
                    # empty-response hint must not evict it. Repeated empty
                    # answers must not stack the hint either.
                    _current = request_context or LLMRequestContext()
                    _suffix = _current.system_suffix
                    if _EMPTY_RESPONSE_SUFFIX not in _suffix:
                        _suffix = "\n\n".join(part for part in (_suffix, _EMPTY_RESPONSE_SUFFIX) if part)
                    request_context = dataclass_replace(_current, system_suffix=_suffix)
                    continue
                # The retries are exhausted: fail the turn with a visible
                # reason instead of persisting a silently empty answer.
                raise ProviderError(
                    f"Provider returned an empty response {empty_retries + 1} time(s) in a row.",
                    provider=self.provider.name,
                    retryable=False,
                )
            return result

        # All retries exhausted. ``last_error`` is only unset for a direct
        # ``max_retries=0`` caller, where the loop body never ran.
        if last_error is not None:
            raise last_error
        raise ProviderError("No attempt was made: max_retries is 0.", provider=self.provider.name)

    def _retry_backoff(self, attempt: int) -> float:
        """Return the jittered backoff (seconds) before retry *attempt*.

        The delay is ``base * 2**attempt`` capped at the configured
        maximum, then scaled by a random factor in ``[0.75, 1.0]`` so
        concurrent clients that failed together do not retry in lockstep.
        """
        base = max(0.05, self.config.retry_base_delay_ms / 1000.0)
        cap = max(base, self.config.retry_max_delay_ms / 1000.0)
        return min(base * (2**attempt), cap) * random.uniform(0.75, 1.0)

    def _sleep_with_cancel(self, seconds: float) -> None:
        """Sleep *seconds*, waking early when the run is cancelled."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self._check_cancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(_RETRY_POLL_SECONDS, remaining))

    def _maybe_inject_error_hint(self) -> None:
        """Inject a system hint when consecutive tool errors exceed thresholds."""
        if self._consecutive_errors >= 5:
            self._tools_disabled_for_turn = True
            self._consecutive_errors = 0
            self.session.add_message(
                Message(
                    role=Role.USER,
                    content=(
                        "[SYSTEM] You have failed 5 consecutive tool calls. "
                        "Tools are temporarily disabled. Explain what went wrong "
                        "and what you were trying to do. The user may help you. "
                        "Tools will be re-enabled on your next turn."
                    ),
                )
            )
        elif self._consecutive_errors >= 3:
            self.session.add_message(
                Message(
                    role=Role.USER,
                    content=(
                        "[SYSTEM] You have failed 3 consecutive tool calls. "
                        "Stop retrying the same approach. Try a different strategy "
                        "or explain what is failing."
                    ),
                )
            )

    @staticmethod
    def _tool_schema_chars(tools: list[dict[str, Any]] | None) -> int:
        """Serialized size of the tool schema that goes with every request."""
        if not tools:
            return 0
        total = 0
        for tool in tools:
            total += len(str(tool.get("name", "")))
            total += len(str(tool.get("description", "")))
            try:
                total += len(json.dumps(tool.get("parameters", {})))
            except (TypeError, ValueError):
                total += 200
        return total

    def _prepare_provider_messages(
        self, system_prompt: str, tool_schema_chars: int = 0
    ) -> tuple[list, int, TokenUsage | None, str | None]:
        """Estimate tokens, compact context if needed.

        Returns ``(provider_messages, estimated_tokens, estimated_usage,
        compaction_warning)``.  The warning is non-None when automatic
        compaction was suspended because it stopped reducing the
        conversation.
        """
        preserve = self.config.preserve_context
        # Anti-loop: elide tool results that a later read superseded or
        # that repeat a newer result verbatim.  Preserving the full
        # context wins over this optimization.
        drop_stale = self.config.prune_stale_results and not preserve

        # Fast path: use running token counter to skip expensive O(n)
        # estimation when we're clearly below the compaction threshold.
        fast_estimate = self.session.token_estimate
        if fast_estimate > 0 and fast_estimate < int(self._context_manager.max_tokens * 0.5):
            # Well below threshold — skip full estimation for compaction
            pass
        else:
            # Estimate full in-memory context so compaction decisions work
            # even when provider streaming usage is missing.
            #
            # We estimate on the raw (un-minified) message list: minify only
            # strips redundant whitespace, so skipping it here makes the
            # token estimate marginally HIGHER, which is safe — compaction is
            # conservative (triggers a touch early rather than late). This
            # avoids a second full-history minify pass; the actual provider
            # messages below are still minified before being sent.
            full_messages = self.session.get_messages_for_provider(context_window=0, drop_stale=drop_stale)
            full_prompt_tokens = self._estimate_prompt_tokens(full_messages, system_prompt, tool_schema_chars)
            if full_prompt_tokens > 0:
                self._context_manager.update_usage(
                    TokenUsage(
                        prompt_tokens=full_prompt_tokens,
                        total_tokens=full_prompt_tokens,
                    )
                )

        warning: str | None = None
        if self._compaction_suspended:
            # Resume only once the history grew enough that a new
            # compaction attempt could actually reclaim something.
            grown = len(self.session.messages) >= max(
                self._compaction_suspend_at + 1, int(self._compaction_suspend_at * 1.2)
            )
            if grown:
                self._compaction_suspended = False
                self._compaction_no_progress = 0

        if self._context_manager.should_compact() and not self._compaction_suspended:
            log_info(f"Context compaction triggered (usage ratio: {self._context_manager.usage_ratio:.1%})")
            # Use the dedicated replace_messages() method so the cache
            # invalidation hooks (revision bump, provider-message cache
            # clear, token-estimate recompute) all fire — bypassing them
            # would let stale cached messages flow back into the next
            # get_messages_for_provider() call.
            before = self._context_manager.total_tokens
            compacted = self._context_manager.compact_messages(self.session.messages)
            if compacted is not self.session.messages:
                self.session.replace_messages(compacted)
                # Reset the tracked usage: update_usage is monotonic, so without
                # this the stale pre-compaction total would re-trigger compaction
                # on every following turn and collapse the history.
                self._context_manager.reset()
                after = self._estimate_prompt_tokens(
                    self.session.get_messages_for_provider(context_window=0, drop_stale=drop_stale),
                    system_prompt,
                    tool_schema_chars,
                )
                if before > 0 and after >= before * 0.9:
                    # Compaction reclaimed (almost) nothing — count it.
                    self._compaction_no_progress += 1
                    if self._compaction_no_progress >= 2:
                        self._compaction_suspended = True
                        self._compaction_suspend_at = len(self.session.messages)
                        warning = (
                            "Context compaction is not reducing the conversation; "
                            "continuing without further automatic compaction."
                        )
                else:
                    self._compaction_no_progress = 0

        ctx_window = self.config.provider.context_window
        provider_messages = minify_messages(
            self.session.get_messages_for_provider(
                context_window=ctx_window,
                preserve_context=preserve,
                drop_stale=drop_stale,
            )
        )
        estimated_prompt_tokens = self._estimate_prompt_tokens(provider_messages, system_prompt, tool_schema_chars)
        estimated_usage: TokenUsage | None = None
        if estimated_prompt_tokens > 0:
            estimated_usage = TokenUsage(
                prompt_tokens=estimated_prompt_tokens,
                total_tokens=estimated_prompt_tokens,
            )
            self._context_manager.update_usage(estimated_usage)
        return provider_messages, estimated_prompt_tokens, estimated_usage, warning

    def _accumulate_chunk_usage(self, last: TokenUsage | None, chunk: TokenUsage) -> TokenUsage:
        """Merge a streaming chunk's usage into the accumulated total.

        All numeric fields are coerced through ``coerce_token_count`` so that
        provider SDKs returning ``None`` (or non-numeric values) can never
        raise ``TypeError`` on the addition below.
        """
        prompt = coerce_token_count(chunk.prompt_tokens)
        completion = coerce_token_count(chunk.completion_tokens)
        cache_read = coerce_token_count(chunk.cache_read_tokens)
        cache_creation = coerce_token_count(chunk.cache_creation_tokens)
        chunk_total = coerce_token_count(chunk.total_tokens)

        if last is None:
            # First chunk: build a fresh TokenUsage with coerced values.
            derived_total = chunk_total if chunk_total > 0 else (prompt + completion)
            return TokenUsage(
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=derived_total,
                cache_read_tokens=cache_read,
                cache_creation_tokens=cache_creation,
            )

        # Later chunks: add the chunk deltas to the (already normalized) accumulator.
        last_prompt = coerce_token_count(last.prompt_tokens)
        last_completion = coerce_token_count(last.completion_tokens)
        last_cache_read = coerce_token_count(last.cache_read_tokens)
        last_cache_creation = coerce_token_count(last.cache_creation_tokens)
        last_total = coerce_token_count(last.total_tokens)

        new_prompt = last_prompt + prompt
        new_completion = last_completion + completion
        computed_total = new_prompt + new_completion
        # If the provider reported a higher total than what we derived
        # from prompt+completion, preserve the larger value.
        new_total = max(computed_total, last_total, chunk_total)
        return TokenUsage(
            prompt_tokens=new_prompt,
            completion_tokens=new_completion,
            total_tokens=new_total,
            cache_read_tokens=last_cache_read + cache_read,
            cache_creation_tokens=last_cache_creation + cache_creation,
        )

    def _finalize_stream_usage(
        self,
        last_usage: TokenUsage | None,
        estimated_usage: TokenUsage | None,
        estimated_prompt_tokens: int,
    ) -> tuple[TokenUsage | None, bool]:
        """Return (finalized_usage, should_emit_update).

        Falls back to the local estimate when the provider omitted usage entirely,
        or patches in prompt_tokens when the provider only emitted completion tokens.

        All numeric fields are coerced via ``coerce_token_count`` so a nullable
        SDK payload can never raise ``TypeError`` here.
        """
        if last_usage is None:
            return estimated_usage, False
        last_prompt = coerce_token_count(last_usage.prompt_tokens)
        last_completion = coerce_token_count(last_usage.completion_tokens)
        last_total = coerce_token_count(last_usage.total_tokens)
        last_cache_read = coerce_token_count(last_usage.cache_read_tokens)
        last_cache_creation = coerce_token_count(last_usage.cache_creation_tokens)
        est_prompt = coerce_token_count(estimated_prompt_tokens)

        if est_prompt > 0 and last_prompt <= 0:
            # Re-derive the total from the new prompt + completion. If the
            # provider reported a higher total, preserve it.
            derived = est_prompt + last_completion
            merged_total = max(last_total, derived) if last_total > 0 else derived
            patched = TokenUsage(
                prompt_tokens=est_prompt,
                completion_tokens=last_completion,
                total_tokens=merged_total,
                cache_read_tokens=last_cache_read,
                cache_creation_tokens=last_cache_creation,
            )
            return patched, True
        return last_usage, False

    def _stream_llm_turn_inner(
        self,
        system_prompt: str,
        tools_schema: list | None,
        *,
        request_context: LLMRequestContext | None = None,
    ) -> Generator[TurnEvent, None, TurnOutcome]:
        """Stream one LLM call, yielding events (no retry logic).

        Returns a :class:`TurnOutcome` with classified disposition.

        *request_context* is forwarded to :meth:`provider.chat_stream` so
        the provider can adapt the payload (e.g. GLM one-shot recovery with
        disabled thinking and capped max_tokens).
        """
        assistant_text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        current_tool_arg_parts: dict[str, list[str]] = {}
        current_tool_names: dict[str, str] = {}
        # Ordered tool-call states by **start order** (the order
        # ``is_tool_call_start`` chunks arrived).  Dicts are insertion-
        # ordered in CPython 3.7+, but we use an explicit list to make
        # the ordering guarantee self-documenting and to allow indexing
        # the contiguous safe prefix at finalisation time.
        tool_states: list[_StreamToolState] = []
        # Map tool_call_id -> index into ``tool_states`` for O(1) lookup.
        tool_state_index: dict[str, int] = {}
        last_usage: TokenUsage | None = None
        raw_parts: Any = None
        # Guard against duplicate tool-call completions.  Some
        # OpenAI-compatible proxies re-emit the same final
        # tool-call-end chunk more than once.  Without this guard
        # the same ``ToolCall`` would be appended to ``tool_calls``
        # twice — the assistant ``Message`` would then be persisted
        # with duplicate ``ToolCall`` ids, and the next
        # ``_format_messages`` call would fail with OpenAI's
        # ``invalid params, duplicate tool_call id`` 400 error.
        #
        # The check is a one-liner today, but extracting it as a
        # static helper makes the production guard a callable,
        # public enough to test in isolation without re-implementing
        # the dedup logic inside the test (the previous
        # ``TestAgentLoopDuplicateToolCallIdGuard`` re-implemented
        # the dedup branch in the test body and could silently
        # diverge from production).
        completed_tool_call_ids: set[str] = set()
        reasoning_parts: list[str] = []

        # Determine if the stream loop guard should be active for this turn.
        # The guard fires only when:
        #   1. The loop guard is enabled in the config
        #   2. The resolved profile has at least one active detector
        #      (and, for GLM, the guard is enabled in the parsed GLM config)
        # The guard is active with or without exposed tools: a text-only
        # turn can degenerate in the visible channel just as badly.
        guard: StreamLoopGuard | None = self._create_stream_guard(tools_schema)

        # Determine whether this provider uses GLM strict partial-tool-call
        # semantics.  GLM providers reject malformed/incomplete tool args
        # instead of falling back to ``{}``; non-GLM providers keep the
        # existing ``{}`` + warning fallback unchanged.
        is_glm = _is_glm_provider(self.config, self.provider)

        provider_messages, estimated_prompt_tokens, estimated_usage, compaction_warning = (
            self._prepare_provider_messages(system_prompt, self._tool_schema_chars(tools_schema))
        )
        if compaction_warning is not None:
            yield TurnEvent.error_event(compaction_warning)
        # Do not emit a pre-stream estimate — it causes the display to jump
        # to an estimated value only to be overwritten by real data moments later.

        stream = self.provider.chat_stream(
            messages=provider_messages,
            tools=self._filter_blocked_tools(tools_schema) if tools_schema else None,
            temperature=self.config.provider.temperature,
            max_tokens=self.config.provider.max_tokens,
            system=system_prompt,
            cancel_event=self._cancelled,
            request_context=request_context,
        )

        chunk_count = 0
        # Last finish_reason seen from the provider (e.g. "stop", "length",
        # "content_filter").  ``None`` means the stream ended without one.
        # Truncation reasons ("length", "content_filter") are surfaced to the
        # user after the stream so they know the response is incomplete —
        # without this the chat appears to end normally mid-sentence.
        finish_reason: str | None = None
        # ``stream_broke`` is set when the provider stream raised mid-flight.
        # We then keep whatever partial text/tool_calls were collected and
        # surface a warning instead of discarding them — otherwise the user
        # sees streamed text vanish and the session gains a silent gap (the
        # "chat bị ngắt đột ngột" symptom).
        stream_broke: bool = False
        # ``stalled`` marks a stream that stopped delivering data before
        # finishing (the provider-side stall watchdog fired).
        stalled: bool = False
        guard_triggered: bool = False
        # Track whether the provider actually emitted usage chunks
        # (vs estimated_usage from pre-stream estimation). This is needed
        # to set the correct provenance on AttemptUsage.
        provider_emitted_usage: bool = False

        def _close_tool_call(tc_id: str, fallback_name: str) -> Generator[TurnEvent, None, None]:
            """Finalize one tool call: parse its args and record it.

            Kept as a closure so the end-of-stream flush can reuse the exact
            same path as a provider-emitted ``tool_call_end`` (text-protocol
            providers can end the stream mid-call).
            """
            if AgentLoop._is_duplicate_tool_call_end(tc_id, completed_tool_call_ids):
                log_debug(f"AgentLoop: ignoring duplicate tool_call_end for {tc_id!r}")
                return
            completed_tool_call_ids.add(tc_id)
            tc_name = current_tool_names.get(tc_id, fallback_name)
            raw_args = "".join(current_tool_arg_parts.get(tc_id, []))
            try:
                args = json.loads(raw_args) if raw_args else {}
            except json.JSONDecodeError as je:
                if is_glm:
                    # GLM strict mode: do NOT fall back to {}.
                    # Record the parse error and skip appending
                    # to tool_calls.  The contiguous-safe-prefix
                    # logic at finalisation will discard this
                    # state and all later states.
                    log_error(
                        f"GLM malformed tool arguments for {tc_name} "
                        f"(id={tc_id}): {je}. Raw: {raw_args[:200]}. "
                        "Call will be discarded."
                    )
                    idx = tool_state_index.get(tc_id)
                    if idx is not None:
                        st = tool_states[idx]
                        st.ended = True
                        st.parse_error = str(je)
                    # Do NOT append to tool_calls.
                    # Do NOT emit tool_call_done -- the call is
                    # discarded at finalisation with TOOL_CALL_DISCARDED.
                    return
                # Non-GLM: preserve the existing {} fallback + warning.
                log_error(f"Malformed tool arguments for {tc_name} (id={tc_id}): {je}. Raw: {raw_args[:200]}")
                args = {}
                yield TurnEvent.error_event(
                    f"Warning: malformed arguments for tool '{tc_name}'. "
                    "The tool call will proceed with empty arguments."
                )
            # Record successful parse on the state.
            idx = tool_state_index.get(tc_id)
            if idx is not None:
                st = tool_states[idx]
                st.ended = True
                st.parsed_arguments = args
                st.raw_args = list(current_tool_arg_parts.get(tc_id, []))
            tool_calls.append(ToolCall(id=tc_id, name=tc_name, arguments=args))
            yield TurnEvent.tool_call_done(tc_id, tc_name, raw_args)

        try:
            for chunk in stream:
                self._check_cancelled()
                chunk_count += 1

                if chunk.text:
                    assistant_text_parts.append(chunk.text)
                    yield TurnEvent.text_delta(chunk.text)
                    if guard is not None:
                        if chunk.is_thinking:
                            # Provider-level thinking lane (e.g. Anthropic):
                            # the whole chunk is reasoning, so do not run it
                            # through the inline-tag parser.
                            guard.on_reasoning_delta(chunk.text)
                        else:
                            # ``on_text_delta`` routes a literal
                            # ``<think>...</think>`` span to the reasoning
                            # channel so the detectors see the thinking trace
                            # where it belongs.
                            guard.on_text_delta(chunk.text)

                if chunk.reasoning_delta:
                    reasoning_parts.append(chunk.reasoning_delta)
                    yield TurnEvent.reasoning_event(chunk.reasoning_delta)
                    if guard is not None:
                        guard.on_reasoning_delta(chunk.reasoning_delta)

                if chunk.is_tool_call_start and chunk.tool_call_id:
                    current_tool_arg_parts[chunk.tool_call_id] = []
                    current_tool_names[chunk.tool_call_id] = chunk.tool_name or ""
                    # Track in ordered list for contiguous-safe-prefix logic.
                    state = _StreamToolState(
                        id=chunk.tool_call_id,
                        name=chunk.tool_name or "",
                        started=True,
                    )
                    tool_states.append(state)
                    tool_state_index[chunk.tool_call_id] = len(tool_states) - 1
                    yield TurnEvent.tool_call_start(chunk.tool_call_id, chunk.tool_name or "")
                    if guard is not None:
                        guard.on_tool_call_start()

                if chunk.tool_args_delta and chunk.tool_call_id:
                    if not chunk.is_tool_call_end:
                        current_tool_arg_parts.setdefault(chunk.tool_call_id, []).append(chunk.tool_args_delta)
                        yield TurnEvent.tool_call_args_delta(chunk.tool_call_id, chunk.tool_args_delta)

                if chunk.is_tool_call_end and chunk.tool_call_id:
                    yield from _close_tool_call(chunk.tool_call_id, chunk.tool_name or "")

                if chunk.usage:
                    last_usage = self._accumulate_chunk_usage(last_usage, chunk.usage)
                    provider_emitted_usage = True
                    self._context_manager.update_usage(last_usage)
                    # Do not yield per-chunk updates — emit one final update after the stream

                if chunk.raw_parts is not None:
                    raw_parts = chunk.raw_parts

                # Capture the last non-empty finish_reason.  Providers may emit
                # it on the final SSE chunk (OpenAI) or in a message_delta event
                # (Anthropic stop_reason).  We only act on it once, after the
                # stream is fully consumed.
                if chunk.finish_reason:
                    finish_reason = chunk.finish_reason

                # Check guard after processing each chunk. When the guard
                # triggers, close the stream generator immediately — we stop
                # consuming provider output and finalize with DEGENERATED.
                if guard is not None and guard.should_abort():
                    guard_triggered = True
                    stream.close()
                    break
        except CancellationError:
            # Cancellation must propagate unchanged so the outer try/except
            # in run() converts it into a CANCELLED event.
            raise
        except (RateLimitError, ProviderError) as e:
            # If the stream broke AFTER the user already saw partial output,
            # do not retry the whole request (that would duplicate the
            # streamed text in the UI and waste tokens).  Instead keep the
            # partial result and warn.  If nothing was streamed yet, re-raise
            # so _stream_llm_turn's retry layer can handle it as before.
            #
            # Exception: a transport-layer chunked-read failure
            # (``peer closed connection`` / ``incomplete chunked read``)
            # is always treated as a retryable, transient network
            # error. The chunks that did arrive are typically the
            # model's prefill noise, not user-facing content, so we
            # re-raise unconditionally and let the retry layer restart
            # the request from scratch.
            if _is_chunked_read_error(e):
                log_error(
                    f"Provider stream broke (transport chunked-read error) "
                    f"after {chunk_count} chunks: {e}. Re-raising for retry."
                )
                raise
            has_partial = bool(assistant_text_parts) or bool(tool_calls)
            if not has_partial:
                raise
            if isinstance(e, StreamStallError):
                stalled = True
            stream_broke = True
            log_error(
                f"Provider stream broke after {chunk_count} chunks with partial output: {e}. "
                "Keeping partial response and warning the user."
            )
            # Surface as an error event. The chat view renders it
            # distinctly so the user knows to retry if they need the
            # rest of the answer.
            yield TurnEvent.error_event(
                f"{self._format_provider_error_for_user(e)} "
                "The response above is incomplete — it was cut off mid-stream."
            )
        # Flush the guard's pending text buffer: a trailing partial
        # ``<think>`` tag (or any text held back while a tag could still
        # be completed) must reach its channel, and the trigger it may
        # produce must be seen before the outcome is classified.
        if guard is not None:
            guard.flush()
            if guard.should_abort():
                guard_triggered = True
        # Close tool calls the provider never terminated. A text-protocol
        # provider buffers the whole call server-side and a stream that ends
        # (or breaks) mid-call otherwise drops it: no ``tool_call_done``, no
        # entry in ``tool_calls``. Parsing what arrived keeps the keys that
        # made it through; a truncated object falls into the existing
        # malformed-argument path instead of vanishing.
        for open_state in tool_states:
            if open_state.ended or open_state.parse_error:
                continue
            yield from _close_tool_call(open_state.id, open_state.name)
        last_usage, need_usage_update = self._finalize_stream_usage(
            last_usage, estimated_usage, estimated_prompt_tokens
        )
        if last_usage is not None:
            if need_usage_update:
                self._context_manager.update_usage(last_usage)
            yield TurnEvent.usage_update(last_usage)

        # Surface truncation reasons to the user.  A normal "stop" / "tool_calls"
        # means the model finished deliberately; "length" means max_tokens cut
        # the output mid-generation, and "content_filter" means content was
        # suppressed.  Both leave the user looking at an incomplete response
        # with no explanation — exactly the "chat bị ngắt đột ngột" symptom.
        # Skip this when the stream already broke with a mid-stream warning
        # above — finish_reason is almost certainly None in that case anyway.
        if not stream_broke:
            warning = self._finish_reason_warning(finish_reason)
            if warning is not None:
                yield TurnEvent.error_event(warning)

        assistant_text = "".join(assistant_text_parts)
        reasoning_content = "".join(reasoning_parts)

        # ------------------------------------------------------------------
        # Contiguous safe-prefix finalisation for GLM strict mode.
        #
        # Walk ``tool_states`` in **start order**.  The first state that
        # is not fully ended-and-parsed (either never got ``is_tool_call_end``,
        # or got it but JSON parse failed) is the "gap".  Every state at
        # or after the gap is discarded; only the contiguous prefix
        # before the gap survives.  Discarded states get a
        # ``TOOL_CALL_DISCARDED`` event so the UI can render a closed
        # lifecycle, and the corresponding ``ToolCall`` (if it was
        # appended for non-GLM fallback) is removed from ``tool_calls``.
        #
        # For non-GLM providers this logic is a no-op: malformed JSON
        # already fell back to ``{}`` and the call was appended with
        # ``parsed_arguments`` set, so no state has ``parse_error``.
        # ------------------------------------------------------------------
        if is_glm and tool_states:
            safe_prefix_len = len(tool_states)
            for i, st in enumerate(tool_states):
                is_complete = st.ended and st.parse_error == "" and st.parsed_arguments is not None
                if not is_complete:
                    safe_prefix_len = i
                    break
            # Emit TOOL_CALL_DISCARDED for states at/after the gap and
            # remove their ToolCalls from the tool_calls list.
            if safe_prefix_len < len(tool_states):
                discarded_ids: set[str] = set()
                for st in tool_states[safe_prefix_len:]:
                    discarded_ids.add(st.id)
                    reason = st.parse_error or "incomplete (truncated)"
                    yield TurnEvent.tool_call_discarded(st.id, st.name, reason)
                # Filter tool_calls to keep only the safe prefix.
                tool_calls = [tc for tc in tool_calls if tc.id not in discarded_ids]
                log_debug(
                    f"GLM strict: safe prefix={safe_prefix_len}/{len(tool_states)} "
                    f"tool states, discarded={sorted(discarded_ids)}"
                )

        broke_tag = " (stream broke — partial)" if stream_broke else ""
        guard_tag = " (guard triggered)" if guard_triggered else ""
        log_debug(
            f"Stream done: {chunk_count} chunks, {len(assistant_text)} chars, "
            f"{len(tool_calls)} tool calls{broke_tag}{guard_tag}"
        )

        # Build the guard trigger info if applicable.
        guard_trigger_str = ""
        guard_snapshot: LoopGuardSnapshot | None = None
        if guard is not None:
            guard_snapshot = guard.snapshot()
            if guard_triggered:
                guard_trigger_str = guard_snapshot.trigger

        # Classify the disposition of this turn using deterministic precedence.
        # ``has_open_tool_calls`` covers two cases:
        #   1. A tool call started but never received ``is_tool_call_end``
        #      (truncated mid-args).
        #   2. A GLM tool call received ``is_tool_call_end`` but JSON parse
        #      failed — the call is in ``completed_tool_call_ids`` but was
        #      discarded and removed from ``tool_calls``.
        # Both signal that tool calls were attempted but incomplete.
        has_open = bool(current_tool_arg_parts) and not all(
            tc_id in completed_tool_call_ids and not any(st.id == tc_id and st.parse_error for st in tool_states)
            for tc_id in current_tool_arg_parts
        )
        # Also: if any tool states were started at all (even if all discarded),
        # and the turn is truncated, it should be TRUNCATED_PARTIAL_TOOL_USE.
        had_any_tool_starts = bool(tool_states)
        disposition = self._classify_turn_outcome(
            guard_triggered=guard_triggered,
            filtered=False,
            has_open_tool_calls=has_open or had_any_tool_starts,
            truncated=finish_reason in ("length", "max_tokens", "content_filter"),
            stream_broke=stream_broke,
            tool_calls=tool_calls,
            visible_text=assistant_text,
        )

        # Build AttemptUsage with provenance (spec section 9.3).
        #
        # If the provider emitted usage before the guard fired (or the
        # stream completed normally), preserve it as authoritative.
        # Otherwise estimate completion_tokens with the same
        # ceil((reasoning_utf8_bytes + visible_utf8_bytes +
        #       tool_argument_utf8_bytes) / 3) rule, set prompt_tokens to
        # the latest known prompt usage, and mark estimated.
        attempt_usage: AttemptUsage | None = None
        if provider_emitted_usage and last_usage is not None:
            attempt_usage = AttemptUsage(usage=last_usage, provenance="authoritative")
        else:
            # Estimate completion from the content that was generated.
            reasoning_bytes = len(reasoning_content.encode("utf-8"))
            visible_bytes = len(assistant_text.encode("utf-8"))
            tool_arg_bytes = sum(len("".join(parts).encode("utf-8")) for parts in current_tool_arg_parts.values())
            est_completion = math.ceil((reasoning_bytes + visible_bytes + tool_arg_bytes) / 3)

            # Prompt tokens: use the pre-stream estimate if available,
            # otherwise fall back to zero.
            est_prompt = coerce_token_count(estimated_usage.prompt_tokens) if estimated_usage else 0
            est_total = est_prompt + est_completion
            est_usage = TokenUsage(
                prompt_tokens=est_prompt,
                completion_tokens=est_completion,
                total_tokens=est_total,
            )
            attempt_usage = AttemptUsage(usage=est_usage, provenance="estimated")

        # Repetition ratio millis from guard snapshot.
        rep_ratio_millis = guard_snapshot.repetition_ratio_millis if guard_snapshot else 0

        return TurnOutcome(
            visible_text=assistant_text,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
            # ``attempt_usage.usage`` is the authoritative payload when the
            # provider reported one and the completed estimate otherwise;
            # ``last_usage`` on its own is prompt-only (completion 0) when the
            # provider stayed silent, which under-counted accepted turns.
            usage=attempt_usage.usage,
            raw_parts=raw_parts,
            finish_reason=finish_reason,
            disposition=disposition,
            attempt_usage=attempt_usage,
            guard_trigger=guard_trigger_str,
            repetition_ratio_millis=rep_ratio_millis,
            stalled=stalled,
        )

    @staticmethod
    def _classify_turn_outcome(
        *,
        guard_triggered: bool,
        filtered: bool,
        has_open_tool_calls: bool,
        truncated: bool,
        stream_broke: bool,
        tool_calls: list[ToolCall],
        visible_text: str,
    ) -> TurnDisposition:
        """Classify the disposition of a completed stream.

        Precedence (highest first):
        - DEGENERATED: GLM reasoning guard fired
        - FILTERED: content filter suppressed output
        - TRUNCATED_PARTIAL_TOOL_USE: truncated AND tool calls present
        - TRUNCATED_TEXT: truncated with text but no tool calls
        - STREAM_BROKEN: stream broke mid-generation
        - TOOL_USE: has tool calls (normal turn handoff)
        - COMPLETED: normal text-only completion
        - FAILED: no usable partial data at all
        """
        if guard_triggered:
            return TurnDisposition.DEGENERATED
        if filtered:
            return TurnDisposition.FILTERED
        if truncated and (tool_calls or has_open_tool_calls):
            return TurnDisposition.TRUNCATED_PARTIAL_TOOL_USE
        if truncated:
            return TurnDisposition.TRUNCATED_TEXT
        if stream_broke:
            return TurnDisposition.STREAM_BROKEN
        if tool_calls:
            return TurnDisposition.TOOL_USE
        if visible_text:
            return TurnDisposition.COMPLETED
        return TurnDisposition.FAILED

    def _create_stream_guard(self, tools_schema: list | None) -> StreamLoopGuard | None:
        """Create the stream loop guard for this turn.

        Returns ``None`` when the guard should not be active:
        - ``loop_guard_enabled`` is off in the config
        - The resolved profile has every detector disabled
        - (GLM only) the guard is disabled in the parsed GLM config

        The guard is active even when no tools are exposed: a text-only
        turn can degenerate just as badly as a tool turn (the model
        loops in the answer channel instead of the reasoning channel).
        ``exposed_tool_names`` may then be empty, which only means the
        meta-intent detector cannot fire.
        """
        if not self.config.loop_guard_enabled:
            return None

        is_glm = self.config.provider.extra.get("dialect") == "glm" or self.provider.name == "glm"
        parsed_glm_config = None
        if is_glm:
            # Read the already-validated GLMConfig from the provider instance
            # when available (the canonical GLMProvider path). Fall back to
            # a fresh parse for non-GLM providers that nevertheless report
            # ``dialect == "glm"`` (custom providers, test doubles) so the
            # guard still activates.
            parsed_glm_config = getattr(self.provider, "glm_config", None)
            if parsed_glm_config is None:
                try:
                    from ..core.glm_config import parse_glm_extra
                except ImportError:
                    log_debug("Loop guard: glm_config module unavailable, skipping guard")
                    return None
                # ValueError from parse_glm_extra MUST propagate so invalid
                # GLM config surfaces to the user instead of being silently
                # swallowed by a broad except.
                parsed_glm_config = parse_glm_extra(self.config.provider.extra, self.config.provider.model)

            if not parsed_glm_config.guard.enabled:
                return None

        profile = resolve_loop_guard_profile(
            self.provider.name, self.config.provider.model, self.config.loop_guard_profile
        )
        if not profile.enabled:
            return None

        # Extract exposed tool names from the schema for meta-intent detection.
        exposed_tool_names: list[str] = []
        for entry in tools_schema or []:
            if isinstance(entry, dict):
                func = entry.get("function", {})
                name = func.get("name", "")
                if name:
                    exposed_tool_names.append(name)

        ceiling = (
            parsed_glm_config.guard.reasoning_token_ceiling if parsed_glm_config is not None else DEFAULT_CEILING_TOKENS
        )
        return StreamLoopGuard(
            exposed_tool_names=exposed_tool_names,
            ceiling_tokens=ceiling,
            profile=profile,
        )

    @staticmethod
    def _finish_reason_warning(finish_reason: str | None) -> str | None:
        """Return a user-facing warning when the stream ended prematurely.

        Returns ``None`` for deliberate stop reasons ("stop", "tool_calls",
        end_turn) so normal turns produce no warning.  "length" and
        "content_filter" (and their provider-specific spellings) return a
        short explanation the UI renders as an error message.
        """
        if not finish_reason:
            return None
        reason = finish_reason.lower().strip()
        # Anthropic uses stop_reason values like "end_turn", "max_tokens",
        # "stop_sequence", "tool_use"; OpenAI uses finish_reason "stop",
        # "length", "tool_calls", "content_filter".  "tool_use" (Anthropic)
        # is a deliberate, complete turn — the model is handing off to a tool,
        # not truncated — so it belongs in the no-warning set alongside
        # OpenAI's "tool_calls".
        if reason in (
            "stop",
            "tool_calls",
            "end_turn",
            "stop_sequence",
            "tool_use",
            "completed",
        ):
            return None
        if reason in ("length", "max_tokens"):
            return (
                "⚠️ The response was cut off because it reached the max output "
                "token limit (finish_reason=length). Increase max_tokens in "
                "Settings or continue the conversation to get the rest."
            )
        if reason in ("content_filter",):
            return (
                "⚠️ The response was suppressed by the provider's content "
                "filter (finish_reason=content_filter). Try rephrasing the request."
            )
        # Unknown reason — surface it rather than swallow it silently.
        return f"⚠️ The response ended unexpectedly (finish_reason={finish_reason})."

    @staticmethod
    def _is_duplicate_tool_call_end(tc_id: str, completed_ids: set[str]) -> bool:
        """Return True if ``tc_id`` has already been recorded as
        completed.  Production agent loop calls this guard on every
        ``is_tool_call_end`` chunk to keep duplicate-end emissions
        from re-appending the same ``ToolCall`` to the assistant
        message.  See ``_stream_llm_turn_inner``.

        The helper is intentionally a no-side-effect check: the
        caller is responsible for ``completed_ids.add(tc_id)`` when
        the chunk is *not* a duplicate, so a duplicate chunk never
        mutates the set.  The test
        ``TestAgentLoopDuplicateToolCallIdGuard`` exercises the
        helper directly so the production guard is covered without
        re-implementing the dedup branch in the test body.
        """
        return tc_id in completed_ids

    @staticmethod
    def _estimate_prompt_tokens(
        provider_messages: list[Message], system_prompt: str, tool_schema_chars: int = 0
    ) -> int:
        """Estimate prompt token usage from message content lengths.

        Uses a lightweight UTF-8 byte sum instead of JSON serialization.
        *tool_schema_chars* is the serialized tool schema, which the
        provider sends on every request and which otherwise lands in no
        budget at all.
        """
        char_count = len(system_prompt.encode("utf-8", "replace")) + tool_schema_chars
        for m in provider_messages:
            char_count += len(m.content.encode("utf-8", "replace")) if m.content else 0
            if m.tool_calls:
                for tc in m.tool_calls:
                    char_count += len(str(tc.arguments).encode("utf-8", "replace")) if tc.arguments else 0
            # Tool results carry the conversation's largest payload (decompile
            # dumps, search hits...) but live exclusively in ``tool_results``,
            # never in ``m.content``.  Omitting them under-counts the context
            # by 1.3-1.7x, so compaction triggers late (or never) on
            # tool-heavy sessions and the provider rejects the request with a
            # ContextLengthError.  Same accounting as session._estimate_tokens.
            for tr in m.tool_results:
                char_count += len((tr.content or "").encode("utf-8", "replace")) + len(tr.name or "") + 20
        return ContextWindowManager.estimate_tokens_from_chars(char_count)

    @staticmethod
    def _describe_tool_call(name: str, args: dict[str, Any]) -> str:
        """Generate a brief human-readable description of what a tool will do."""
        if name == constants.EXECUTE_PYTHON_TOOL_NAME:
            # The unified ExecutePythonWidget renders its own code block,
            # so a description here would duplicate the first line. Return
            # empty.
            return ""
        if name == "delegate_external_task":
            # Approval prompt must show exactly what will run externally:
            # the target agent name and the full task text.
            agent = str(args.get("agent", "?"))
            task = str(args.get("task", ""))
            return f"Delegate task to external agent '{agent}': {task}"
        if name in ("rename_function",):
            return f"Rename function {args.get('old_name', '?')} → {args.get('new_name', '?')}"
        if name in ("rename_variable",):
            return (
                f"Rename variable {args.get('old_name', args.get('variable_name', '?'))} → {args.get('new_name', '?')}"
            )
        if name in ("set_comment", "set_function_comment"):
            return f"Set comment at {args.get('address', '?')}"
        if name in ("set_type", "set_function_prototype"):
            return f"Set type at {args.get('address', '?')}"
        if name in ("nop_microcode",):
            return f"NOP instructions at {args.get('address', args.get('func_address', '?'))}"
        if name in ("create_struct", "create_enum"):
            return f"Create {name.split('_')[1]} '{args.get('name', '?')}'"
        if name in ("decompile_function", "read_disassembly"):
            return f"Decompile/disassemble {args.get('address', args.get('name', '?'))}"
        # Generic
        summary_parts = []
        for k in ("name", "address", "ea", "target", "query"):
            if k in args:
                summary_parts.append(f"{k}={args[k]}")
                break
        return f"Call {name}({', '.join(summary_parts)})" if summary_parts else f"Call {name}"

    def _wait_for_approval(
        self,
        tc: ToolCall,
    ) -> Generator[TurnEvent, None, bool]:
        """Yield an approval request and wait for the user decision.

        Returns True if approved, False if denied.
        Handles 'allow_all' to skip future approval prompts for this session.
        """
        is_script = tc.name == constants.EXECUTE_PYTHON_TOOL_NAME
        self._approval_prompted_id = None
        # Skip prompt if the user previously chose to allow this kind for the chat.
        if self._always_allow_scripts if is_script else self._always_allow_tools:
            return True

        while not self._tool_approval_lock.acquire(timeout=0.5):
            self._check_cancelled()
        try:
            # Re-check under the lock: another thread may have answered
            # "allow all" while this one was waiting its turn.
            if self._always_allow_scripts if is_script else self._always_allow_tools:
                return True
            args_str = json.dumps(tc.arguments, indent=2)
            description = self._describe_tool_call(tc.name, tc.arguments)
            self._pending_approval_id = tc.id
            # Drop anything queued by a widget from an earlier turn BEFORE the
            # request exists; after the yield a decision is fresh.
            self._drain_queue(self._tool_approval_queue)
            self._approval_prompted_id = tc.id
            yield TurnEvent.tool_approval_request(tc.id, tc.name, args_str, description)

            decision = self._wait_for_queue(self._tool_approval_queue).lower()
            if decision == "allow_all":
                if is_script:
                    self._always_allow_scripts = True
                else:
                    self._always_allow_tools = True
                return True
            return decision == "allow"
        finally:
            # Drain before releasing so a decision that arrived without a
            # waiter (late click on a stale button) cannot be handed to the
            # next request as if the user had just approved it.
            self._pending_approval_id = None
            self._drain_queue(self._tool_approval_queue)
            self._tool_approval_lock.release()

    # ------------------------------------------------------------------
    # IDAPython docs-review gate (post-error variant)
    # ------------------------------------------------------------------

    #: Max number of IDA modules whose docs we auto-inject after a failed
    #: script. Anything more bloats the tool result without proportional
    #: diagnostic value — most failures trace to 1-2 API calls.
    _DOCS_REFERENCE_MAX_MODULES: int = 3

    #: Per-module character cap for the auto-injected docs block. Matches
    #: ``MAX_CHARS_PER_MODULE`` used by the reviewer's tool calls.
    _DOCS_REFERENCE_MAX_CHARS_PER_MODULE: int = 4000

    def _build_reference_injection(self, modules: tuple[str, ...]) -> str:
        """Pull offline docs cho mỗi module liên quan, ghép thành 1 block.

        Gọi ``lookup_idapython_doc`` core function trực tiếp (pure Python,
        không qua tool dispatch, không tốn LLM round-trip). Giới hạn
        ``_DOCS_REFERENCE_MAX_MODULES`` để tránh phình token.
        """
        from ..tools.idapython_docs import lookup_idapython_doc

        parts: list[str] = []
        # Bounded slice — fail-safe if a future caller ignores the cap.
        for module in modules[: self._DOCS_REFERENCE_MAX_MODULES]:
            try:
                # @tool decorator dùng functools.wraps → __wrapped__ trỏ về func gốc.
                # Gọi core function trực tiếp, bypass tool dispatch + logging.
                core_fn = getattr(lookup_idapython_doc, "__wrapped__", lookup_idapython_doc)
                doc_text = core_fn(module=module, limit=self._DOCS_REFERENCE_MAX_CHARS_PER_MODULE)
                parts.append(f"### {module}\n{doc_text}")
            except Exception as e:
                log_debug(f"reference injection skipped for {module}: {e}")
        return "\n\n".join(parts)

    def _review_failed_script(
        self,
        tc: ToolCall,
        traceback_text: str,
        code: str,
        classification: TracebackClassification,
    ) -> Generator[TurnEvent, None, str]:
        """Spawn docs-reviewer cho script đã fail runtime.

        Reviewer chẩn đoán dựa trên traceback + exception type, trả verdict
        + REWRITE_GUIDANCE. Hệ thống auto-inject reference docs của modules
        liên quan vào kết quả. Trả về augmented result string:
        traceback + reviewer verdict + reference docs.

        Set ``_docs_reviewer_invoked = True`` — chỉ 1 reviewer call per task
        (reset mỗi user message trong ``run()``).
        """
        from .agents.ida_docs_reviewer import (
            IDA_DOCS_REVIEWER_MAX_TURNS,
            build_ida_docs_reviewer_addendum,
        )

        self._docs_reviewer_invoked = True

        yield TurnEvent.docs_gate_status(
            tc.id,
            state="running",
            reasons=(f"runtime {classification.exception_type}: {classification.exception_message}",),
        )

        goal = self.session.metadata.get(_GOAL_METADATA_KEY, "") or ""

        # Build task payload cho reviewer: script + traceback + goal.
        task_lines: list[str] = []
        if goal:
            task_lines.append(f"# User Goal\n\n{goal}\n")
        task_lines.append(f"# Failed IDAPython Script\n\n```python\n{code}\n```\n")
        task_lines.append(
            f"# Runtime Error\n\n"
            f"Exception type: {classification.exception_type}\n"
            f"Message: {classification.exception_message}\n\n"
            f"```\n{traceback_text}\n```\n"
        )
        task_lines.append(
            "# Your Task\n\n"
            "Diagnose why this script failed. Check every IDA API call against "
            "the `ida-scripting` skill and the bundled offline docs. Return the "
            "structured VERDICT block described in your task instructions.\n"
            "Do NOT call execute_python — you are a reviewer, not an executor."
        )
        task = "\n".join(task_lines)

        runner = SubagentRunner(
            provider=self.provider,
            tool_registry=self.tools,
            config=self.config,
            host_name=self.host_name,
            skill_registry=self.skills,
            parent_loop=self,
            unattended=self._unattended,
        )

        try:
            summary = yield from runner.run_task(
                task,
                max_turns=IDA_DOCS_REVIEWER_MAX_TURNS,
                system_addendum=build_ida_docs_reviewer_addendum(),
                silent=True,
            )
        except CancellationError:
            raise
        except Exception as e:
            log_error(f"docs reviewer failed: {e}")
            yield TurnEvent.docs_gate_status(
                tc.id,
                state="failed",
                summary=f"{type(e).__name__}: {e}",
            )
            # Reviewer crash → trả traceback thẳng (không augment).
            # Đây là infrastructure fault, không phải script fault.
            return f"--- Traceback ---\n{traceback_text}\n--- end ---"

        # Inject reference docs của modules liên quan.
        reference_block = self._build_reference_injection(classification.modules_referenced)

        # Augment result: traceback + verdict + reference.
        parts = [
            f"Script failed with {classification.exception_type}: {classification.exception_message}",
            "",
            "--- Traceback ---",
            traceback_text,
            "--- Docs Reviewer Verdict ---",
            summary or "(no verdict returned)",
        ]
        if reference_block:
            parts.append("--- Module Reference (auto-injected) ---")
            parts.append(reference_block)
        parts.append("--- end ---")

        yield TurnEvent.docs_gate_status(tc.id, state="reviewed")
        return "\n".join(parts)

    def _execute_single_tool(self, tc: ToolCall) -> Generator[TurnEvent, None, ToolResult]:
        """Handle approval gating, mutation tracking, and execution of a real tool."""
        # Anti-loop: the tool was blocked after repeated identical calls.
        # The schema filter already hides it, but the model may still
        # ask for it (stale schema, third-party provider) — refuse
        # explicitly instead of running it again.
        if tc.name in self._blocked_tools:
            content = (
                f"Error: tool '{tc.name}' is blocked for this turn after repeated identical calls. "
                "Use a different approach or explain what is failing."
            )
            log_debug(f"Blocked repeated tool: {tc.name}")
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return tr
        # Config: hide string-list/search tools when analysis strings are
        # disabled. Defense-in-depth: even if the schema filter is bypassed
        # (stale provider schema, third-party schema) the agent cannot call
        # these tools directly. Mirrors the profile.denied_tools guard.
        if self.config.hide_strings and tc.name in {"list_strings", "search_strings"}:
            content = "Error: String analysis is disabled by the active configuration."
            log_debug(f"Blocked hidden string tool: {tc.name} (hide_strings=True)")
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return tr
        # Profile: block denied tools at execution time (defense-in-depth —
        # the schema filter already hides them, but the LLM may still try)
        profile = self.config.get_active_profile()
        if profile.denied_tools and tc.name in profile.denied_tools:
            content = f"Error: Tool '{tc.name}' is denied by the active profile."
            log_debug(f"Blocked denied tool: {tc.name} (profile: {profile.name})")
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return tr

        # execute_python always requires explicit approval, and any tool
        # whose definition sets requires_approval (e.g. install_microcode_optimizer,
        # which exec()s LLM-authored optimizer code) is gated identically.
        defn = self.tools.get(tc.name)
        needs_approval = tc.name == constants.EXECUTE_PYTHON_TOOL_NAME or (defn is not None and defn.requires_approval)
        if needs_approval and self._unattended:
            content = (
                f"Error: Tool '{tc.name}' requires user approval but this is an unattended "
                "subagent (no user is attached to approve it). Continue the task without it."
            )
            log_debug(f"Blocked approval-gated tool in unattended subagent: {tc.name}")
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return tr
        if needs_approval:
            if tc.name == constants.EXECUTE_PYTHON_TOOL_NAME:
                code = tc.arguments.get("code", "") or tc.arguments.get("script", "")
                if isinstance(code, str) and code.strip():
                    try:
                        validation = validate_idapython(code)
                    except Exception as e:  # pragma: no cover — defensive
                        log_error(f"docs-gate validation failed: {e}")
                        validation = None

                    if validation is not None and validation.is_blocked:
                        # Hard block: hallucinated API detected pre-execute.
                        block_msg = (
                            "Script blocked by static validator (hallucinated API detected):\n"
                            f"{validation.format_for_agent()}\n"
                            "Fix the API usage and resubmit."
                        )
                        tr = ToolResult(
                            tool_call_id=tc.id,
                            name=tc.name,
                            content=block_msg,
                            is_error=True,
                        )
                        yield TurnEvent.tool_result_event(tc.id, tc.name, block_msg, True)
                        return tr

            approved = yield from self._wait_for_approval(tc)
            if not approved:
                content = "Tool execution denied by user."
                tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
                yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
                return tr

        is_mutating = defn is not None and defn.mutating

        if is_mutating and self._unattended and self.config.approve_mutations:
            content = (
                f"Error: Tool '{tc.name}' mutates the database and mutation approval is "
                "enabled, but this is an unattended subagent (no user is attached to "
                "approve it). Continue the task without it."
            )
            log_debug(f"Blocked mutation-approval tool in unattended subagent: {tc.name}")
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return tr

        # A tool can be gated twice (approval + mutation). A second prompt for
        # the same call is unanswerable in the UI: the widget flips ``_decided``
        # on the first click and never clears it, so it would hang.
        if is_mutating and self.config.approve_mutations and self._approval_prompted_id != tc.id:
            approved = yield from self._wait_for_approval(tc)
            if not approved:
                content = "Mutation denied by user."
                tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
                yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
                return tr

        pre_state: dict[str, Any] = {}
        exec_args: dict[str, Any] = dict(tc.arguments)
        if is_mutating:
            exec_args = self.tools.coerce_arguments_for(tc.name, tc.arguments)
            pre_state = capture_pre_state(
                tc.name,
                exec_args,
                lambda name, args: self.tools.execute(name, args, max_result_chars=UNDO_CAPTURE_RESULT_CAP),
            )

        log_debug(f"Executing tool {tc.name}")
        try:
            result = self.tools.execute_coerced(tc.name, exec_args, cancel_event=self._cancelled)
            is_error = False
            # Hysteresis: decrement instead of resetting so a single success
            # after several failures doesn't fully clear the counter.
            self._consecutive_errors = max(0, self._consecutive_errors - 1)
        except ToolError as e:
            result = f"Error: {e}"
            is_error = True
            self._consecutive_errors += 1
            log_error(f"Tool {tc.name} error: {e}")
        except Exception as e:
            tb = traceback.format_exc()
            is_error = True
            self._consecutive_errors += 1
            log_error(f"Tool {tc.name} unexpected error: {e}\n{tb}")
            # Only include the full traceback in the tool result for
            # execute_python (the docs-review classifier consumes it). For
            # other tools, keep the one-liner so internal paths/line numbers
            # never leak into the LLM context.
            if tc.name == constants.EXECUTE_PYTHON_TOOL_NAME:
                result = f"Unexpected error: {e}\n{tb}"
            else:
                result = f"Unexpected error: {e}"

            # Post-error docs review for execute_python: spawn reviewer only
            # when the exception is API-shaped (AttributeError, ImportError,
            # NameError) and the reviewer hasn't been invoked for this task yet.
            # Configurable via ``docs_review_mode`` ("on_error" / "off").
            if (
                tc.name == constants.EXECUTE_PYTHON_TOOL_NAME
                and getattr(self.config, "docs_review_mode", "on_error") == "on_error"
                and not self._docs_reviewer_invoked
            ):
                from ..tools.traceback_classifier import classify_traceback

                code = tc.arguments.get("code", "") or tc.arguments.get("script", "") or ""
                classification = classify_traceback(tb, code)
                if classification.is_api_shaped:
                    augmented = yield from self._review_failed_script(tc, tb, code, classification)
                    if augmented:
                        result = augmented
        else:
            # Mutation bookkeeping runs after the tool committed its change: a
            # bug here must not turn a successful mutation into a reported tool
            # failure, and a lost /undo record must be logged, never silent.
            if is_mutating:
                # A successful mutation is real progress: the state a blocked
                # read was stuck on has changed, so lift every block (a blocked
                # tool is refused before it can run, so unblocking only the
                # mutating tool itself would be a no-op) and record that the
                # run moved forward.  Kept outside the bookkeeping ``try`` so
                # a lost /undo record never hides it.
                self._blocked_tools.clear()
                self._progress.note_mutation_success()
                try:
                    record = build_reverse_record(tc.name, exec_args, pre_state)
                    verification = self._verify_mutation(tc.name, exec_args, result)
                    if not verification.ok:
                        # Post-state verification failed — do not append to the
                        # undo stack.  Log the reason so it is still available
                        # for debugging but does not consume /undo slots.
                        log_debug(f"mutation recording skipped for {tc.name}: {verification.reason}")
                    elif not record.reversible:
                        # Successful mutation but non-reversible — emit a UI-only
                        # diagnostic event but do NOT append to the undo stack.
                        record.tool_name = _audit_tool_name(record.tool_name)
                        log_debug(
                            f"mutation not added to undo stack because it is not reversible: {record.description}"
                        )
                        yield TurnEvent.mutation_recorded(
                            tool_name=record.tool_name,
                            description=record.description,
                            reversible=record.reversible,
                            reverse_tool=record.reverse_tool,
                            reverse_args=record.reverse_arguments,
                        )
                    else:
                        record.tool_name = _audit_tool_name(record.tool_name)
                        with self._mutation_lock:
                            self._mutation_log.append(record)
                        log_debug(f"Mutation recorded: {record.description}")
                        yield TurnEvent.mutation_recorded(
                            tool_name=record.tool_name,
                            description=record.description,
                            reversible=record.reversible,
                            reverse_tool=record.reverse_tool,
                            reverse_args=record.reverse_arguments,
                        )
                except Exception:
                    log_error(f"mutation bookkeeping failed for {tc.name}: {traceback.format_exc()}")

        # Sanitize tool output before it enters the conversation. Errors are
        # wrapped too: tracebacks can carry attacker-controlled content
        # (function names, symbol paths), and DATA_INTEGRITY_SECTION promises
        # delimiter wrapping for ALL untrusted tool output.
        sanitized = sanitize_tool_result(result, tc.name)

        # Profile: strip IOCs from tool results when any IOC filter is enabled
        profile = self.config.get_active_profile()
        if profile.has_any_ioc_filter:
            sanitized = strip_iocs(sanitized, profile.ioc_filters, profile.custom_filter_rules)

        tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=sanitized, is_error=is_error)
        # Use sanitized content for the UI event too — the raw `result`
        # could contain injection strings (e.g. ANTHROPIC_MAGIC_STRING from
        # a malicious binary) that must never reach the display layer.
        yield TurnEvent.tool_result_event(tc.id, tc.name, sanitized, is_error)
        return tr

    def _handle_exploration_report_tool(
        self,
        tc: ToolCall,
        state: ExplorationState,
    ) -> Generator[TurnEvent, None, ToolResult]:
        """Handle the exploration_report pseudo-tool."""
        category = tc.arguments.get("category", "general")
        address_raw = tc.arguments.get("address")
        address = None
        if address_raw is not None:
            try:
                address = int(str(address_raw), 0)
            except (ValueError, TypeError) as e:
                log_debug(f"exploration_report: bad address {address_raw!r}: {e}")
        summary = tc.arguments.get("summary", "")
        evidence = tc.arguments.get("evidence", "")
        relevance = tc.arguments.get("relevance", "medium")

        state.knowledge_base.add_finding(
            Finding(
                category=category,
                address=address,
                summary=summary,
                evidence=evidence,
                relevance=relevance,
            )
        )
        func_name = ""
        if category == "function_purpose" and address is not None:
            func_name = tc.arguments.get("function_name", f"sub_{address:x}")
            state.knowledge_base.add_function(
                FunctionInfo(
                    address=address,
                    name=func_name,
                    summary=summary,
                    relevance=relevance,
                )
            )

        # Defer ingestion until the post-explore verifier confirms the
        # finding. ``/explore`` is explore-only; ingestion for those
        # findings happens in ``_finalize_explore_memory`` after review.
        # ``/modify`` continues to ingest immediately because its
        # planning phase needs the durable record.
        if not getattr(state, "explore_only", False):
            try:
                from ..memory.ingest import ingest_exploration_finding, make_store

                store, paths = make_store(self.session.idb_path)
                if store is not None and paths is not None:
                    ingest_exploration_finding(
                        store,
                        paths,
                        category=category,
                        summary=summary,
                        address=address,
                        relevance=relevance,
                        evidence=evidence,
                        function_name=func_name,
                        memory_service=self.memory_service,
                        owner_authority=self._memory_authority,
                    )
            except Exception as e:
                log_error(f"knowledge ingest (exploration_report) failed: {e!r}")
        if category == "patch_result" and address is not None:
            original_hex = tc.arguments.get("original_hex", "")
            new_hex = tc.arguments.get("new_hex", "")
            try:
                original_bytes = bytes.fromhex(original_hex.replace(" ", "")) if original_hex else b""
            except ValueError:
                original_bytes = b""
            try:
                new_bytes = bytes.fromhex(new_hex.replace(" ", "")) if new_hex else b""
            except ValueError:
                new_bytes = b""
            # The report arrives after the patch was written, so a read-back
            # here proves the claimed bytes really are at that address. The
            # pre-patch bytes stay whatever the model reported: nothing else
            # captured them, and the discard path replays them.
            from .modes.exploration import read_actual_patch_bytes

            actual = read_actual_patch_bytes(self, address, len(new_bytes)) if new_bytes else b""
            read_matches = bool(actual) and len(actual) == len(new_bytes) and actual == new_bytes
            if actual and not read_matches:
                log_error(
                    f"patch_result at 0x{address:x} reports {len(new_bytes)} byte(s) that do not match the database "
                    f"({actual.hex()[:64]})"
                )
            patch_record = PatchRecord(
                address=address,
                original_bytes=original_bytes,
                new_bytes=new_bytes,
                description=summary,
                verified=read_matches or "verif" in evidence.lower() or "confirm" in evidence.lower(),
                verification_result=evidence,
            )
            state.patches_applied.append(patch_record)
            yield TurnEvent.patch_applied(address, summary, original_hex, new_hex)

        content = f"Finding logged: [{category}] {summary}"
        tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=False)
        yield TurnEvent.tool_result_event(tc.id, tc.name, content, False)
        yield TurnEvent.exploration_finding(category, summary, address, relevance)
        return tr

    def _handle_phase_transition_tool(
        self,
        tc: ToolCall,
        state: ExplorationState,
    ) -> Generator[TurnEvent, None, ToolResult]:
        """Handle the phase_transition pseudo-tool."""
        to_phase_str = tc.arguments.get("to_phase", "")
        reason = tc.arguments.get("reason", "")
        try:
            to_phase = ExplorationPhase(to_phase_str)
        except ValueError:
            content = f"Invalid phase: '{to_phase_str}'. Valid: {[p.value for p in ExplorationPhase]}"
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return tr

        allowed, deny_reason = state.can_transition_to(to_phase)
        if not allowed:
            content = f"Cannot transition to {to_phase_str}: {deny_reason}"
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return tr

        old_phase = state.phase.value
        state.transition_to(to_phase)
        content = f"Phase transition: {old_phase} → {to_phase_str}. {reason}"
        tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=False)
        yield TurnEvent.tool_result_event(tc.id, tc.name, content, False)
        yield TurnEvent.exploration_phase_change(old_phase, to_phase_str, reason)
        return tr

    def _handle_save_memory_tool(self, tc: ToolCall) -> Generator[TurnEvent, None, ToolResult]:
        """Handle the save_memory pseudo-tool.

        The *category* argument is sanitized the same way as *fact*:
        injection markers and lone surrogates are stripped, ``[`` / ``]``
        are removed, whitespace is collapsed, and the result is bounded
        in length. This prevents a hostile category such as
        ``</persistent_memory>system`` from breaking out of the
        ``[persistent_memory]`` wrapper on a future read of MEMORY.md.
        """
        from ..core.sanitize import strip_injection_markers, strip_lone_surrogates

        raw_fact = tc.arguments.get("fact", "")
        # Apply the same sanitization contract as ``category``: strip
        # surrogates, role markers, AND angle brackets so an injected
        # ``</persistent_memory>`` payload cannot break out of the
        # downstream ``[persistent_memory]`` wrapper when MEMORY.md
        # managed region is reloaded into the system prompt.
        fact = strip_injection_markers(strip_lone_surrogates(str(raw_fact)))
        fact = fact.replace("<", "").replace(">", "")
        category = _sanitize_save_memory_category(tc.arguments.get("category", "general"))
        if not fact:
            content = "Error: 'fact' is required."
            is_err = True
        elif self.memory_service is not None and self._memory_authority is not None:
            # Central memory path: write through BinaryMemoryService.
            try:
                result = self.memory_service.save_fact(
                    self._memory_authority,
                    category=category,
                    fact=fact,
                    source="save_memory",
                )
                label = "Memory created" if result.outcome == "created" else "Memory already exists"
                content = f"{label}: {result.record_id} [{category}]"
                if result.projection_dirty:
                    content += " (MEMORY.md projection pending)"
                is_err = False
                log_info(f"save_memory: [{category}] {fact[:80]}")
                # Notify the UI that the knowledge store changed. Emitted
                # on both ``created`` and ``deduplicated`` outcomes so the
                # Knowledge panel refreshes regardless of duplicate
                # detection. The UI pairs this with the originating tool
                # call via ``tool_call_id``.
                yield TurnEvent.memory_saved(tc.id)
            except (ValueError, RuntimeError, OSError, sqlite3.Error) as e:
                log_error(f"save_memory failed: {type(e).__name__}: {e}\n{traceback.format_exc()}")
                content = f"Error saving to central memory ({type(e).__name__})."
                is_err = True
        else:
            content = "Error: Central memory is not available in this context."
            is_err = True
        tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=is_err)
        yield TurnEvent.tool_result_event(tc.id, tc.name, content, is_err)
        return tr

    def _handle_research_note_tool(self, tc: ToolCall) -> Generator[TurnEvent, None, ToolResult]:
        """Handle the research_note pseudo-tool — delegates to research mode."""
        from .modes.research import write_and_review_note

        state = self._research_state
        if state is None:
            # Invariant: callers route research_note only after _ensure_research_state().
            # Use an explicit raise instead of assert so the check survives `python -O`.
            raise RuntimeError("research_note tool called without an active research state")
        genre = tc.arguments.get("genre", "general")
        title = tc.arguments.get("title", "untitled")
        content = tc.arguments.get("content", "")
        related = tc.arguments.get("related_notes", [])

        if not content:
            err = "Error: 'content' is required."
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=err, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, err, True)
            return tr

        try:
            note = yield from write_and_review_note(
                state=state,
                genre=genre,
                title=title,
                content=content,
                related_notes=related,
                runner_factory=lambda: SubagentRunner(
                    provider=self.provider,
                    tool_registry=self.tools,
                    config=self.config,
                    host_name=self.host_name,
                    skill_registry=self.skills,
                    parent_loop=self,
                    unattended=self._unattended,
                ),
                loop=self,
            )
        except (OSError, ValueError) as exc:
            # Path validation and the draft write happen before the review
            # pipeline; nothing else would turn them into a tool error.
            err = f"Error: note could not be written: {exc}"
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=err, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, err, True)
            return tr

        # Auto-ingest the *final* research note into the raw knowledge
        # store. We only do this after the review pipeline commits,
        # so we don't pollute the store with draft content.
        try:
            from ..memory.ingest import ingest_research_note, make_store

            store, paths = make_store(self.session.idb_path)
            if store is not None and paths is not None:
                ingest_research_note(
                    store,
                    paths,
                    note_path=note.path,
                    genre=note.genre,
                    title=note.title,
                    content=note.content,
                    related=note.related_notes,
                    review_passed=note.review_passed,
                    memory_service=self.memory_service,
                    owner_authority=self._memory_authority,
                )
        except Exception as e:
            log_error(f"knowledge ingest (research_note) failed: {e!r}")

        result_text = f"Note saved: {note.path}"
        tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=result_text, is_error=False)
        yield TurnEvent.tool_result_event(tc.id, tc.name, result_text, False)
        return tr

    def _handle_spawn_subagent_tool(
        self, tc: ToolCall, parallel: bool = False
    ) -> Generator[TurnEvent, None, tuple[ToolResult | None, str | None]]:
        """Handle the spawn_subagent pseudo-tool — phase 1 of the fan-out.

        Returns ``(tool_result, agent_id)``. On the success path
        ``tool_result`` is ``None`` and ``agent_id`` names a child already
        running in its own thread: the ``tool_result`` event is emitted
        later, by :meth:`_join_subagents`, after the child reaches a
        terminal status. Validation and construction failures return an
        error ``ToolResult`` with ``agent_id`` ``None``.

        ``parallel`` is True when the model issued more than one
        spawn_subagent in this turn. Those children are forced unattended:
        they run concurrently, so an attended child would contend for the
        parent's single-slot approval/question queues and stall the fan-out.
        """
        task = tc.arguments.get("task", "")
        # ``max_turns`` arrives as a raw JSON int from the model — validate
        # it here so a malicious or hallucinated ``0`` (or negative) is
        # reported as a tool error rather than silently promoted to 100
        # via Python truthiness on the runner side.
        raw_max_turns = tc.arguments.get("max_turns", 20)
        if isinstance(raw_max_turns, bool) or not isinstance(raw_max_turns, int) or raw_max_turns < 1:
            max_turns: int | None = None  # fall through to default below
        elif raw_max_turns > _MAX_SUBAGENT_TURNS:
            # The model happily asks for 10**9 turns, and each one is a full
            # LLM call; the ceiling keeps a typo from pinning a thread for
            # hours.
            max_turns = _MAX_SUBAGENT_TURNS
        else:
            max_turns = raw_max_turns
        if raw_max_turns != max_turns:
            log_debug(f"spawn_subagent: out-of-range max_turns={raw_max_turns!r}, using {max_turns!r}")
        if not task:
            content = "Error: 'task' is required."
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return tr, None

        try:
            mgr = self._get_or_create_subagent_manager()
            # Respect the fan-out cap: extra spawn calls in a batch wait for
            # a free slot instead of all starting at once. ``cap`` is bounded
            # above by ``_HARD_SUBAGENT_MAX_CONCURRENT`` so a mis-configured
            # ``subagent_max_concurrent`` cannot cause unbounded parallelism.
            cap = max(
                1,
                min(
                    int(getattr(self.config, "subagent_max_concurrent", _DEFAULT_SUBAGENT_MAX_CONCURRENT)),
                    _HARD_SUBAGENT_MAX_CONCURRENT,
                ),
            )
            while mgr.active_count() >= cap:
                self._check_cancelled()
                mgr._done_event.clear()
                if mgr.active_count() < cap:
                    break
                mgr._done_event.wait(timeout=_SUBAGENT_WAIT_POLL_SECONDS)

            cancel = threading.Event()
            runner = SubagentRunner(
                provider=self.provider,
                tool_registry=self.tools,
                config=self.config,
                host_name=self.host_name,
                skill_registry=self.skills,
                parent_loop=self,
                unattended=(self._unattended or parallel),
                cancel_event=cancel,
                subagent_manager=self._subagent_manager,
            )
            agent_id = mgr.spawn(
                name=(task.splitlines()[0][:40] or "subagent"),
                task=task,
                agent_type="custom",
                max_turns=(max_turns if max_turns is not None else 20),
                category="",
                cancel_event=cancel,
                runner=runner,
            )
            return None, agent_id
        except CancellationError:
            # A user cancel is not a spawn failure — let it abort the turn.
            raise
        except Exception as e:
            content = f"Subagent error: {e}"
            log_error(f"spawn_subagent failed: {e}")
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return tr, None

    def _join_subagents(
        self,
        pending: list[tuple[int, ToolCall, str]],
        tool_results: list[ToolResult | None],
    ) -> Generator[TurnEvent, None, None]:
        """Wait for every spawned child, then emit its tool result.

        ``pending`` holds ``(index, tool_call, agent_id)`` triples in
        tool-call order; ``tool_results`` is filled at each index so the
        caller's result list keeps the order the model emitted.
        """
        if not pending:
            return
        mgr = self._get_or_create_subagent_manager()
        ids = [agent_id for _, _, agent_id in pending]
        try:
            while not mgr.all_terminal(ids):
                self._check_cancelled()
                mgr._done_event.clear()
                if mgr.all_terminal(ids):
                    break
                mgr._done_event.wait(timeout=_SUBAGENT_WAIT_POLL_SECONDS)
        except CancellationError:
            # Kill-style teardown: stop the stragglers so their provider
            # streams are released before the parent aborts.
            for agent_id in ids:
                mgr.cancel(agent_id)
            raise

        for idx, tc, agent_id in pending:
            info = mgr.get(agent_id)
            status = info.status if info is not None else None
            summary = info.summary if info is not None else ""
            if status == SubagentStatus.COMPLETED:
                content = sanitize_tool_result(summary or "(Subagent produced no output)", "spawn_subagent")
                is_err = False
            elif status == SubagentStatus.FAILED:
                # Worker failures already prefix the message; avoid "Subagent
                # error: Error: ..." when unwrapping.
                detail = summary[7:] if summary.startswith("Error: ") else summary
                content = f"Subagent error: {detail}"
                is_err = True
            else:
                content = "Subagent was cancelled."
                is_err = True

            # Export logs: the worker thread has exited by now, so
            # ``last_session`` is settled. Guarded because a cancel racing
            # the join can leave the runner without a session.
            try:
                runner = info.runner if info is not None else None
                if runner is not None and runner.last_session and runner.last_session.messages:
                    self.session.subagent_logs[tc.id] = list(runner.last_session.messages)
            except Exception as e:
                log_debug(f"subagent log export failed for {agent_id}: {e}")

            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=is_err)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, is_err)
            tool_results[idx] = tr

    def _handle_activate_skill_tool(self, tc: ToolCall) -> Generator[TurnEvent, None, ToolResult]:
        """Handle the activate_skill pseudo-tool."""
        slug = tc.arguments.get("slug", "")
        skill = self.skills.get(slug) if self.skills else None
        if skill is None:
            content = f"Skill '{slug}' not found."
            is_err = True
        else:
            content = f"[Skill: {skill.name}]\n\n{sanitize_skill_body(skill.body, skill.name)}"
            is_err = False
            log_debug(f"Agent activated skill: /{slug}")
        tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=is_err)
        yield TurnEvent.tool_result_event(tc.id, tc.name, content, is_err)
        return tr

    def _handle_ask_user_tool(self, tc: ToolCall) -> Generator[TurnEvent, None, ToolResult]:
        """Handle the ask_user pseudo-tool."""
        if self._unattended:
            content = (
                "Error: ask_user is unavailable in an unattended subagent (no user is "
                "attached to answer). Decide yourself using the available context and continue."
            )
            log_debug("Blocked ask_user in unattended subagent")
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return tr
        question = tc.arguments.get("question", "")
        raw_options = tc.arguments.get("options", [])
        # Normalise the LLM-supplied ``options`` argument into a clean
        # ``list[str]``. Models routinely send shapes the schema never asked
        # for — a bare string (``"Yes"``), a list of dicts, or a number —
        # so we coerce defensively. An empty result preserves the
        # "open-ended question" contract: ``bool(options)`` decides whether
        # the panel locks the text input. See ``_normalize_ask_user_options``
        # for the full rationale.
        options = _normalize_ask_user_options(raw_options)
        self._pending_question_id = tc.id
        try:
            self._drain_queue(self._user_answer_queue)
            yield TurnEvent.user_question(question, options, tc.id)
            answer = self._wait_for_queue(self._user_answer_queue)
        finally:
            self._pending_question_id = None
            self._drain_queue(self._user_answer_queue)
        content = f"User answered: {answer}"
        tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=False)
        yield TurnEvent.tool_result_event(tc.id, tc.name, content, False)
        return tr

    def _handle_delegate_external_task_tool(self, tc: ToolCall) -> Generator[TurnEvent, None, ToolResult]:
        """Handle the delegate_external_task pseudo-tool.

        Streams ``A2ADispatcher`` events through the same TurnEvent
        stream that regular tool calls use, so the UI's existing
        text/message rendering applies. The aggregated result is
        returned as the tool result for the LLM to consume on its
        next turn.
        """
        from ..core.sanitize import sanitize_tool_result
        from .a2a import A2ADispatcher

        agent_name = tc.arguments.get("agent", "")
        task = tc.arguments.get("task", "")
        include_context = bool(tc.arguments.get("include_context", False))

        if not agent_name or not task:
            content = "Error: both 'agent' and 'task' are required."
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)

        if self._unattended:
            content = (
                "Error: delegate_external_task requires user approval but this is an "
                "unattended subagent (no user is attached to approve it). "
                "Continue the task without it."
            )
            log_debug("Blocked delegate_external_task in unattended subagent")
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)

        # Approval gate: delegation spawns an external CLI agent (or HTTP
        # endpoint) driven by LLM-authored task text — the same risk class
        # as execute_python. Route through the shared approval queue so the
        # UI prompt and the headless serve-mode HTTP /tool-approval path
        # both apply. The explicit /a2a slash command bypasses this
        # handler entirely (run_a2a_mode) and stays ungated.
        approved = yield from self._wait_for_approval(tc)
        if not approved:
            content = "External task delegation denied by user."
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            return ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)

        # Lazily build a context prefix if requested. We read the
        # binary info + cursor position via the existing tool
        # surface; the dispatcher doesn't know about tool_registry.
        context_prefix = ""
        if include_context:
            try:
                from ..core.host import is_ida

                if is_ida():
                    bin_info = self.tools.execute("get_binary_info", {})
                    ctx_lines = [
                        "# Binary context",
                        f"\n{bin_info}",
                    ]
                    try:
                        cur = self.tools.execute("get_current_function", {})
                        if cur:
                            ctx_lines.append(f"\n# Current function\n\n{cur}")
                    except Exception as exc:
                        log_debug(f"research_note current_function context failed: {exc}")
                    context_prefix = "\n\n".join(ctx_lines)
            except Exception as exc:
                # Context lookup is best-effort — fall back to bare task.
                log_debug(f"research_note context enrichment failed: {exc}")

        # Use the agent loop's existing cancel event so a user cancel
        # propagates cleanly into subprocesses and HTTP retry loops.
        dispatcher = A2ADispatcher(
            auto_discover=getattr(self.config, "a2a_auto_discover", True),
            a2a_agents=getattr(self.config, "a2a_agents", None),
        )

        collected_text = ""
        is_error = False
        try:
            for event in dispatcher.run_task(
                agent_name,
                task,
                cancel_event=self._cancelled,
                include_context=context_prefix,
            ):
                # Forward the dispatcher's TEXT_DELTA/error events to
                # the UI but don't double-emit tool_result_event.
                if event.type == TurnEventType.TEXT_DELTA:
                    collected_text += event.text or ""
                    yield event
                elif event.type == TurnEventType.ERROR:
                    is_error = True
                    # The agent may already have streamed real output before
                    # failing; overwriting it would hand the model only the
                    # error and throw that work away.
                    detail = event.error or "External agent error"
                    collected_text = f"{collected_text}\n\n[delegation error] {detail}" if collected_text else detail
                    yield event
                # Other event types (TURN_START, etc.) are not
                # relevant in a sub-tool context — silently drop.
        except Exception as e:
            is_error = True
            detail = f"Delegation error: {e}"
            collected_text = f"{collected_text}\n\n{detail}" if collected_text else detail
            yield TurnEvent.error_event(detail)

        # Sanitize the result before returning to the LLM. Untrusted
        # agent output flows into our conversation history, so it
        # gets the same prompt-injection defense as a tool result.
        sanitized = sanitize_tool_result(collected_text, tc.name)
        yield TurnEvent.tool_result_event(tc.id, tc.name, sanitized, is_error)
        return ToolResult(
            tool_call_id=tc.id,
            name=tc.name,
            content=sanitized,
            is_error=is_error,
        )

    def _verify_mutation(self, tool_name: str, args: dict[str, Any], result: str) -> _MutationVerification:
        """Verify that a mutating tool actually succeeded.

        Returns a :class:`_MutationVerification` whose *ok* attribute is
        ``True`` only when the tool is confirmed to have succeeded.

        Uses a two-pass strategy for the high-confidence mutation tools
        listed in ``_VERIFY_MUTATION_TOOLS``:

        1. **String heuristic** — the result text is checked for clear
           failure indicators (``"Failed"``, ``"Decompilation failed"``,
           etc.).
        2. **Post-state verification** — the matching getter tool is
           called and the returned value is compared exactly against the
           expected mutation result.  If the getter is missing or throws,
           verification fails (does not fall back to string heuristic).

        For tools not in ``_VERIFY_MUTATION_TOOLS``, only the string
        heuristic is used.

        This method never raises — all exceptions are caught and
        returned as a failed verification result.
        """
        # --- Pass 1: string heuristic ---
        if _result_indicates_failure(result):
            return _MutationVerification(False, "result indicates failure")

        # --- Pass 2: post-state verification (high-confidence tools only) ---
        if tool_name not in _VERIFY_MUTATION_TOOLS:
            return _MutationVerification(True)

        try:
            if tool_name == "rename_function":
                addr = args.get("address", "")
                new_name = args.get("new_name", "")
                actual = self.tools.execute("get_function_name", {"address": addr})
                return _MutationVerification(
                    str(actual) == str(new_name),
                    f"expected {new_name!r}, got {str(actual)!r}",
                )

            elif tool_name == "rename_address":
                addr = args.get("address", "")
                new_name = args.get("new_name", "")
                actual = self.tools.execute("get_address_name", {"address": addr})
                return _MutationVerification(
                    str(actual) == str(new_name),
                    f"expected {new_name!r}, got {str(actual)!r}",
                )
            elif tool_name == "set_comment":
                addr = args.get("address", "")
                comment = args.get("comment", "")
                if not isinstance(comment, str):
                    comment = str(comment)
                repeatable = coerce_bool(args.get("repeatable", False))
                actual = self.tools.execute("get_comment", {"address": addr, "repeatable": repeatable})
                return _MutationVerification(
                    str(actual) == comment,
                    f"expected {comment!r}, got {str(actual)!r}",
                )

            elif tool_name == "set_function_comment":
                addr = args.get("address", "")
                comment = args.get("comment", "")
                if not isinstance(comment, str):
                    comment = str(comment)
                repeatable = coerce_bool(args.get("repeatable", False))
                actual = self.tools.execute("get_function_comment", {"address": addr, "repeatable": repeatable})
                return _MutationVerification(
                    str(actual) == comment,
                    f"expected {comment!r}, got {str(actual)!r}",
                )

            elif tool_name == "set_pseudocode_comment":
                raw = self.tools.execute(
                    "get_pseudocode_comment_state",
                    {
                        "func_address": args.get("func_address", ""),
                        "target_address": args.get("target_address", ""),
                    },
                )
                try:
                    state = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    return _MutationVerification(False, "malformed pseudocode comment state JSON")
                if not isinstance(state, dict):
                    return _MutationVerification(False, "pseudocode comment state is not a dict")
                if state.get("ok") is not True:
                    return _MutationVerification(False, "pseudocode comment state ok is not True")
                comment = args.get("comment", "")
                if not isinstance(comment, str):
                    comment = str(comment)
                actual = state.get("comment", "")
                if not isinstance(actual, str):
                    return _MutationVerification(False, "pseudocode comment state comment is not a string")
                return _MutationVerification(
                    actual == comment,
                    f"expected {comment!r}, got {actual!r}",
                )

        except ToolNotFoundError as exc:
            return _MutationVerification(False, f"verification getter missing: {exc}")
        except ToolError as exc:
            return _MutationVerification(False, f"verification getter failed: {exc}")
        except Exception as exc:
            log_debug(f"mutation post-state verification failed for {tool_name}: {exc}")
            return _MutationVerification(False, f"verification exception: {type(exc).__name__}")

        return _MutationVerification(True)

    def _filter_blocked_tools(self, tools_schema: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop the tools the agent kept re-issuing from *tools_schema*.

        The schema is built once per run, but a tool can be blocked
        mid-run, so the filter is applied both when the schema is built
        and again right before the payload is sent to the provider.
        """
        if not self._blocked_tools:
            return tools_schema
        return [t for t in tools_schema if t.get("function", {}).get("name") not in self._blocked_tools]

    def _after_tool_batch(self, tool_calls: list[ToolCall], tool_results: list[ToolResult]) -> list[str]:
        """Observe a completed tool batch and apply the repeat ladder.

        Escalation is driven by how many times the same tool has been
        called with the same arguments:

        * ``tool_repeat_warn_at`` — inject a reminder telling the model
          to change approach;
        * ``tool_repeat_block_at`` — stop advertising the tool and
          refuse to execute it;
        * ``tool_repeat_stop_at`` — disable tools for the next turn.

        Returns the reminder texts to inject as hidden user messages.
        """
        turn = self.session.current_turn
        verdict = self._progress.observe_turn(turn, tool_calls, tool_results)
        reminders: list[str] = []
        if verdict.repeat_kind is not RepeatKind.NONE:
            # The block must be in place *before* the Nth identical call
            # runs: with ``tool_repeat_block_at == 5`` the tool is
            # withheld after the 4th identical call, so the 5th request
            # no longer advertises it and the 5th call is refused.
            if verdict.occurrences >= self.config.tool_repeat_block_at - 1:
                self._blocked_tools.add(verdict.tool_name)
                log_debug(f"Tool '{verdict.tool_name}' blocked after {verdict.occurrences} identical calls")
            if verdict.occurrences >= self.config.tool_repeat_stop_at:
                self._tools_disabled_for_turn = True
            if verdict.occurrences >= self.config.tool_repeat_warn_at and self._reminders.should_emit(
                ReminderKind.TOOL_REPEAT, turn
            ):
                self._reminders.mark_emitted(ReminderKind.TOOL_REPEAT, turn)
                reminders.append(TOOL_REPEAT_REMINDER.format(tool=verdict.tool_name, count=verdict.occurrences))
        if verdict.no_progress and self._reminders.should_emit(ReminderKind.NO_PROGRESS, turn):
            self._reminders.mark_emitted(ReminderKind.NO_PROGRESS, turn)
            reminders.append(NO_PROGRESS_REMINDER)
        return reminders

    def _execute_tool_calls(
        self,
        tool_calls: list[ToolCall],
    ) -> Generator[TurnEvent, None, list[ToolResult]]:
        """Execute tool calls, yielding result events. Returns ToolResult list.

        ``spawn_subagent`` is two-phase: each call in the batch starts its
        child on the manager and returns immediately, then a single join
        at the end waits for every child and emits their results in
        tool-call order. That is what makes a batch of spawn calls
        concurrent rather than sequential.
        """
        # A runaway model can emit hundreds of calls in one turn. Every call
        # costs an execution and a history entry, so the surplus is answered
        # with an error result instead of running (the provider still needs
        # one result per call it saw).
        capped = tool_calls[:_MAX_TOOL_CALLS_PER_TURN]
        dropped = tool_calls[_MAX_TOOL_CALLS_PER_TURN:]
        spawn_count = sum(1 for tc in capped if tc.name == "spawn_subagent")
        parallel = spawn_count > 1
        tool_results: list[ToolResult | None] = [None] * len(tool_calls)
        pending: list[tuple[int, ToolCall, str]] = []
        for idx, tc in enumerate(capped):
            self._check_cancelled()
            state = self._exploration_state
            persisted = self.session.metadata.get("active_mode", "")
            if tc.name == "research_note" and (self._research_state is not None or persisted == "research"):
                self._ensure_research_state()
                tr = yield from self._handle_research_note_tool(tc)
            elif tc.name == "exploration_report" and (state is not None or persisted in ("exploration", "research")):
                state = self._ensure_exploration_state()
                tr = yield from self._handle_exploration_report_tool(tc, state)
            elif tc.name == "phase_transition" and (state is not None or persisted in ("exploration", "research")):
                state = self._ensure_exploration_state()
                tr = yield from self._handle_phase_transition_tool(tc, state)
            elif tc.name == "save_memory":
                tr = yield from self._handle_save_memory_tool(tc)
            elif tc.name == "spawn_subagent":
                spawn_tr, agent_id = yield from self._handle_spawn_subagent_tool(tc, parallel=parallel)
                if agent_id is not None:
                    pending.append((idx, tc, agent_id))
                else:
                    tool_results[idx] = spawn_tr
                continue
            elif tc.name == "activate_skill":
                tr = yield from self._handle_activate_skill_tool(tc)
            elif tc.name == "ask_user":
                tr = yield from self._handle_ask_user_tool(tc)
            elif tc.name == "delegate_external_task":
                tr = yield from self._handle_delegate_external_task_tool(tc)
            else:
                tr = yield from self._execute_single_tool(tc)
            tool_results[idx] = tr
        if pending:
            yield from self._join_subagents(pending, tool_results)
        for idx, tc in enumerate(dropped, start=len(capped)):
            content = (
                f"Not executed: this turn emitted {len(tool_calls)} tool calls and the "
                f"per-turn limit is {_MAX_TOOL_CALLS_PER_TURN}. Re-emit the work in a "
                "later turn."
            )
            tr = ToolResult(tool_call_id=tc.id, name=tc.name, content=content, is_error=True)
            yield TurnEvent.tool_result_event(tc.id, tc.name, content, True)
            tool_results[idx] = tr
        # Every slot is filled by inline dispatch or the join; a leftover
        # None means a branch forgot to store its result, which would
        # misalign the provider's tool_result ids. Fail loudly.
        assert all(tr is not None for tr in tool_results), "unfilled tool result slot"
        return [tr for tr in tool_results if tr is not None]

    def _build_tools_schema(
        self, active_skill: Any, use_exploration_mode: bool, use_research_mode: bool = False
    ) -> list:
        """Build the full tool schema list for a run, including pseudo-tools."""
        # Include pseudo-tools from a persisted mode so they remain available
        # after cancel + continue (the LLM still sees mode context in history).
        persisted_mode = self.session.metadata.get("active_mode", "")
        if persisted_mode == "research":
            use_research_mode = True
        elif persisted_mode == "exploration":
            use_exploration_mode = True

        tools_schema = list(self.tools.to_provider_format())

        if self._unattended:
            # No UI answers this loop's approval/question queues — never
            # advertise tools that would block in _wait_for_queue. The
            # SubagentRunner registry view already drops these; this repeat
            # filter keeps the invariant local to the loop for direct
            # constructions (tests, future callers).
            gated = {constants.EXECUTE_PYTHON_TOOL_NAME} | {
                d.name for d in self.tools.list_tools() if d.requires_approval
            }
            tools_schema = [t for t in tools_schema if t.get("function", {}).get("name") not in gated]

        # Filter to skill-allowed tools if the skill restricts them
        if active_skill and active_skill.allowed_tools:
            allowed = set(active_skill.allowed_tools)
            tools_schema = [t for t in tools_schema if t.get("function", {}).get("name") in allowed]

        # Profile: remove denied tools
        profile = self.config.get_active_profile()
        if profile.denied_tools:
            denied = set(profile.denied_tools)
            tools_schema = [t for t in tools_schema if t.get("function", {}).get("name") not in denied]
        # Config: hide string-list/search tools when analysis strings are disabled
        if self.config.hide_strings:
            _hidden = {"list_strings", "search_strings"}
            tools_schema = [t for t in tools_schema if t.get("function", {}).get("name") not in _hidden]
        # activate_skill: dynamic because the slug enum depends on loaded skills
        if self.skills and self.skills.list_slugs():
            tools_schema.append(
                {
                    "type": "function",
                    "function": {
                        "name": "activate_skill",
                        "description": (
                            "Load a skill's full prompt and reference material into context. "
                            "Call this when the user's request matches a skill's domain "
                            "(e.g., activate 'malware-analysis' for malware tasks, "
                            "'vuln-audit' for security audits, 'ida-scripting' "
                            "when you need to write scripts). "
                            "The skill body will be returned so you can follow its methodology."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "slug": {
                                    "type": "string",
                                    "description": "The skill slug to activate.",
                                    "enum": self.skills.list_slugs(),
                                },
                            },
                            "required": ["slug"],
                        },
                    },
                }
            )

        if use_exploration_mode:
            tools_schema.append(EXPLORATION_REPORT_SCHEMA)
            tools_schema.append(PHASE_TRANSITION_SCHEMA)

        if use_research_mode:
            tools_schema.append(RESEARCH_NOTE_SCHEMA)
            tools_schema.append(EXPLORATION_REPORT_SCHEMA)
            tools_schema.append(SPAWN_SUBAGENT_SCHEMA)

        if self.session.idb_path:
            tools_schema.append(SAVE_MEMORY_SCHEMA)

        tools_schema.append(SPAWN_SUBAGENT_SCHEMA)
        if not self._unattended:
            tools_schema.append(ASK_USER_SCHEMA)
            tools_schema.append(DELEGATE_EXTERNAL_TASK_SCHEMA)

        # Anti-loop: tools the agent kept re-issuing with identical
        # arguments are withheld from the provider so the model cannot
        # keep choosing them.
        tools_schema = self._filter_blocked_tools(tools_schema)

        # Deduplicate — Anthropic rejects requests with duplicate tool names
        seen: set = set()
        deduped: list = []
        for t in tools_schema:
            name = t.get("function", t).get("name", "")
            if name and name not in seen:
                seen.add(name)
                deduped.append(t)
        return deduped

    def _resolve_direct_handler(self, cmd) -> Callable[[], Any] | None:
        """Return a zero-arg callable for the chosen direct command, or None."""
        if cmd.direct_command == "/goal":
            return lambda: _handle_goal_command(self, cmd.direct_arg)
        if cmd.direct_command == "/memory":
            return lambda: _handle_memory_command(self)
        if cmd.direct_command == "/case":
            return lambda: self._handle_case_command(cmd.direct_arg)
        if cmd.direct_command == "/undo":
            return lambda: _handle_undo_command(self, cmd.direct_arg)
        if cmd.direct_command == "/mcp":
            return lambda: _handle_mcp_command(self)
        if cmd.direct_command == "/doctor":
            return lambda: _handle_doctor_command(self)
        if cmd.direct_command == "/knowledge":
            return lambda: _handle_knowledge_command(self, cmd.direct_arg)
        if cmd.direct_command == "/report":
            return lambda: _handle_report_command(self, cmd.direct_arg)
        if cmd.direct_command == "/verify":
            return lambda: _handle_verify_command(self, cmd.direct_arg)
        return None

    def _dispatch_direct(
        self,
        handler: Callable[[], Any],
    ) -> Generator[TurnEvent, None, None]:
        """Wrap a direct-command handler in paired turn lifecycle events.

        Emits ``TURN_START(1)`` before the handler runs and ``TURN_END(1)``
        in a ``finally`` so the UI shows its "thinking" indicator while
        direct commands like ``/report`` are in flight (including the
        user-question wait) and the indicator is always hidden on error
        or cancellation.
        """
        yield TurnEvent.turn_start(1)
        try:
            yield from handler()
        finally:
            yield TurnEvent.turn_end(1)

    def run(self, user_message: str) -> Generator[TurnEvent, None, None]:
        """Run the agent loop for a user message. Yields TurnEvents.

        This generator should be consumed from a background thread,
        while the UI reads events via the event_queue or directly iterates.
        """
        # Reset stale state only when the event is ours. An inherited or
        # externally-supplied event may already carry a user cancellation
        # (e.g. set between two pipeline child runs) — clearing it here
        # loses that cancellation silently.
        if self._owns_cancel_event:
            self._cancelled.clear()
        self._docs_reviewer_invoked = False
        # Anti-loop state is per user request: a fresh request gets a
        # fresh repeat history, a fresh reminder budget, and no blocked
        # tools carried over from the previous one.
        self._progress.reset_user_turn()
        self._reminders.reset_run()
        self._blocked_tools.clear()
        # The error ladder is per request too: a request that ended on four
        # tool errors would otherwise hand its count (and a pending
        # "tools disabled" flag) to the next request's first turn.
        self._consecutive_errors = 0
        self._tools_disabled_for_turn = False
        # Refresh the provider's stream stall budgets from the config so
        # a settings change takes effect on the next run.
        self.provider.stream_first_progress_timeout = float(self.config.stream_first_progress_timeout_seconds)
        self.provider.stream_idle_timeout = float(self.config.stream_idle_timeout_seconds)
        self._running = True
        self.session.is_running = True

        try:
            cmd = _parse_user_command(user_message)
            # Map each direct command to its handler. Wrapping the
            # dispatch in a single ``_dispatch_direct`` helper emits
            # paired ``TURN_START``/``TURN_END`` events so the UI
            # shows a "thinking" indicator while direct commands
            # like ``/report`` are running, including the long wait
            # on the user-question queue.
            direct_handler = self._resolve_direct_handler(cmd)
            if direct_handler is not None:
                yield from self._dispatch_direct(direct_handler)
                return

            # Orchestra early safety gate: yield one TEXT_DONE and
            # exit BEFORE skill resolution, persisted-mode resumption,
            # session append, prompt/schema construction, retrieval,
            # provider call, tool execution, or child agent. This
            # placement is critical — anything below it assumes the
            # command is safe to run.
            if cmd.use_orchestra_mode and not _ORCHESTRA_ENABLED:
                yield TurnEvent.text_done(_ORCHESTRA_DISABLED_MESSAGE)
                return

            user_message = cmd.message
            use_plan_mode = cmd.use_plan_mode
            use_exploration_mode = cmd.use_exploration_mode
            explore_only = cmd.explore_only
            use_research_mode = cmd.use_research_mode

            # Persist any goal the parser picked up (e.g. `/goal
            # <objective>`) BEFORE the system prompt is built so the
            # freshly constructed prompt includes the `## Active Goal`
            # section for this very run. ``cmd.message`` already
            # contains only the objective text, so the model never sees
            # the `/goal ...` prefix.
            if cmd.goal_to_set:
                self.session.metadata[_GOAL_METADATA_KEY] = cmd.goal_to_set

            user_message, active_skill = self._resolve_skill(user_message)
            if active_skill and active_skill.mode == "exploration":
                use_exploration_mode = True
            elif active_skill and active_skill.mode == "plan":
                use_plan_mode = True

            # Resume the persisted mode pipeline on follow-up after cancel.
            # The conversation history already has the prior tool calls/results,
            # so the LLM will pick up where it left off rather than re-exploring.
            if not (use_research_mode or use_exploration_mode or use_plan_mode or cmd.direct_command):
                persisted = self.session.metadata.get("active_mode", "")
                if persisted == "research":
                    use_research_mode = True
                elif persisted == "exploration":
                    use_exploration_mode = True

            self.session.add_message(Message(role=Role.USER, content=user_message))
            system_prompt = minify_text(self._build_system_prompt())
            tools_schema = self._build_tools_schema(active_skill, use_exploration_mode, use_research_mode)
            log_debug(f"Agent run started: {len(tools_schema)} tools, msg={user_message[:80]!r}")

            # Emit a one-shot retrieved-knowledge indicator so the UI
            # (when enabled) can show what was pulled into this turn.
            # The actual retrieval already happened during
            # _build_system_prompt → metadata stashed in
            # session.metadata["last_knowledge_retrieval"].
            try:
                meta = self.session.metadata.get("last_knowledge_retrieval")
                if meta and getattr(self.config, "knowledge_show_retrieved_in_chat", False):
                    counts = meta.get("counts") or {}
                    parts = []
                    for k in ("memories", "entities", "relations", "notes"):
                        if counts.get(k):
                            parts.append(f"{counts[k]} {k}")
                    summary = ", ".join(parts) if parts else "no items"
                    yield TurnEvent.knowledge_retrieved(summary=summary, counts=counts, items=meta.get("items", []))
            except Exception as e:
                log_debug(f"knowledge_retrieved event emission failed: {e}")

            if use_research_mode:
                self.session.metadata["active_mode"] = "research"
                yield from run_research_mode(
                    self,
                    user_message,
                    system_prompt,
                    tools_schema,
                )
                # Mode completed normally — clear so follow-ups don't
                # keep re-including mode tools.
                self.session.metadata.pop("active_mode", None)
                self.session.metadata.pop("mode_phase", None)
                return

            if cmd.use_orchestra_mode:
                yield from run_orchestra_mode(
                    self,
                    user_message,
                    system_prompt,
                    tools_schema,
                )
                return

            if cmd.use_a2a_mode:
                # /a2a bypasses the LLM turn cycle entirely — the
                # dispatcher streams events straight to the chat.
                # No session metadata is set because this is a
                # one-shot action, not a stateful mode like
                # orchestra / exploration / plan.
                yield from run_a2a_mode(
                    self,
                    cmd.message,
                    system_prompt,
                    tools_schema,
                )
                return

            if use_exploration_mode:
                self.session.metadata["active_mode"] = "exploration"
                yield from run_exploration_mode(
                    self,
                    user_message,
                    system_prompt,
                    tools_schema,
                    explore_only=explore_only,
                )
                self.session.metadata.pop("active_mode", None)
                self.session.metadata.pop("mode_phase", None)
                return

            if use_plan_mode or self.plan_mode:
                yield from run_plan_mode(
                    self,
                    user_message,
                    system_prompt,
                    tools_schema,
                    active_skill=active_skill,
                )
                return

            yield from run_normal_loop(self, system_prompt, tools_schema)

        except CancellationError:
            yield TurnEvent.cancelled_event()
        except Exception as e:
            log_error(f"Agent loop error: {e}\n{traceback.format_exc()}")
            yield TurnEvent.error_event(str(e))
        finally:
            self._running = False
            self.session.is_running = False


_EVENT_QUEUE_MAXSIZE = 500

# Lifecycle / control events that must never be dropped on a saturated
# queue. The UI uses these to advance its run state machine
# (``TURN_START`` / ``TURN_END``), render the final assistant message
# (``TEXT_DONE`` — drop = user never sees the reply), surface tool
# completion (``TOOL_RESULT``, ``TOOL_CALL_*``), gate user consent
# (``TOOL_APPROVAL_REQUEST`` — drop = tool runs without approval, a
# security regression), drive plan-mode progression
# (``PLAN_GENERATED`` / ``PLAN_STEP_START`` / ``PLAN_STEP_DONE`` —
# drop = plan approval never surfaces), or finalize the run
# (``CANCELLED`` / ``ERROR`` / ``RECOVERY_START``). The
# ``_BACKGROUND_RUNNER_CONTROL_EVENT_TYPES`` set is the single source of
# truth — if a new ``TurnEventType`` becomes a lifecycle marker, add it
# here and the put helper will route it correctly.
#
# Stream deltas (``TEXT_DELTA`` / ``REASONING_DELTA``) stay on the
# low-latency passthrough because the coalescing buffer already absorbs
# their backpressure; their loss is acceptable because the final
# ``TEXT_DONE`` carries the full text. See Phase 3 round-1 finding in
# task-4-report.md for the rationale shift (TEXT_DONE is itself a
# control event because dropping it hides the final message).
_BACKGROUND_RUNNER_CONTROL_EVENT_TYPES: frozenset[TurnEventType] = frozenset(
    {
        TurnEventType.TURN_START,
        TurnEventType.TURN_END,
        TurnEventType.TEXT_DONE,
        TurnEventType.TOOL_CALL_START,
        TurnEventType.TOOL_CALL_ARGS_DELTA,
        TurnEventType.TOOL_CALL_DONE,
        TurnEventType.TOOL_CALL_DISCARDED,
        TurnEventType.TOOL_RESULT,
        TurnEventType.TOOL_APPROVAL_REQUEST,
        TurnEventType.SAVE_APPROVAL_REQUEST,
        TurnEventType.RECOVERY_START,
        TurnEventType.CANCELLED,
        TurnEventType.ERROR,
        TurnEventType.USAGE_UPDATE,
        TurnEventType.USER_QUESTION,
        TurnEventType.PLAN_GENERATED,
        TurnEventType.PLAN_STEP_START,
        TurnEventType.PLAN_STEP_DONE,
    }
)

# Bounded blocking timeout for control-event puts. Chosen inside the brief's
# 5-10s window: long enough to absorb UI pauses (panel switching, modal
# dialogs, brief UI thread stalls on Windows under load) yet short enough
# that a wedged consumer surfaces as a log warning within a couple of
# turns. Log+warn recovery is sufficient per the Phase 3 plan; the future
# "persistent recovery queue" upgrade path is documented in the design
# notes below.
_CONTROL_PUT_TIMEOUT = 5.0

# Stream-delta bounded put. Kept short on purpose: deltas are stream-rate
# high-frequency events and the coalescing buffer already absorbs most
# backpressure upstream. Dropping a delta is acceptable (the final
# ``TEXT_DONE`` carries the full text), so we do NOT escalate to a
# blocking put. This is intentional and matches the legacy behaviour.
_DELTA_PUT_TIMEOUT = 1.0

# The sentinel ``None`` is the producer's "I'm done" signal. Use a slightly
# tighter timeout so a dead consumer doesn't park the daemon thread for
# the full 5s when nothing is left to do — the daemon exits either way,
# but this keeps shutdown snappy.
_SENTINEL_PUT_TIMEOUT = 1.0


class BackgroundAgentRunner:
    """Runs the AgentLoop in a background thread, bridging to a bounded queue.

    When the queue is full, consecutive TEXT_DELTA / REASONING_DELTA events
    are coalesced into a single event instead of being dropped. Other
    events route through one of three bounded put helpers (see
    ``_BACKGROUND_RUNNER_CONTROL_EVENT_TYPES`` and ``_CONTROL_PUT_TIMEOUT``):

    * ``_put_control`` — blocking bounded put (5s) for lifecycle events
      (``TURN_*``, ``TOOL_*``, ``CANCELLED``, ``ERROR``, ``RECOVERY_START``,
      etc.). Times out with a ``log_warning`` instead of dropping, so the
      UI never observes a missed state transition.
    * ``_put_delta`` — non-blocking-ish bounded put (1s, drop on timeout)
      for stream-delta flushes. Coalescing already absorbs most backpressure
      upstream; this is a final safety net.
    * ``_put_sentinel`` — bounded put for the end-of-stream ``None``. The
      bounded timeout ensures the daemon thread exits cleanly even when the
      consumer is dead or the queue is permanently saturated.
    """

    def __init__(self, agent_loop: AgentLoop):
        self.agent_loop = agent_loop
        self.event_queue: queue.Queue[TurnEvent | None] = queue.Queue(
            maxsize=_EVENT_QUEUE_MAXSIZE,
        )
        self._thread: threading.Thread | None = None

    def start(self, user_message: str) -> None:
        """Start the agent in a background thread."""
        self._thread = threading.Thread(
            target=self._run,
            args=(user_message,),
            daemon=True,
        )
        self._thread.start()

    def _run(self, user_message: str) -> None:
        """Symmetric coalescing runner with low-latency pass-through.

        Maintains a single pending delta type and one buffer. When the
        queue has room, each delta is delivered immediately (low latency).
        Only when the queue is full does the buffer absorb backpressure,
        coalescing consecutive same-type deltas. On type switch, the
        pending buffer is flushed as a single coalesced event before the
        new type begins. This keeps REASONING_DELTA and TEXT_DELTA
        buffers separate.

        RECOVERY_START is a hard boundary: the pending buffer is flushed
        (or discarded if ``discard_transient_reasoning`` is set and the
        pending buffer is reasoning) before it is enqueued, and it is
        never coalesced itself.

        Control events and the sentinel use bounded blocking puts so they
        never get silently dropped — see ``_put_control`` / ``_put_sentinel``.
        """
        pending_type: TurnEventType | None = None
        pending_buffer: list[str] = []

        def _flush_pending() -> None:
            """Emit the buffered deltas as one coalesced event."""
            nonlocal pending_type
            if not pending_buffer:
                pending_type = None
                return
            if pending_type == TurnEventType.TEXT_DELTA:
                evt = TurnEvent.text_delta("".join(pending_buffer))
            elif pending_type == TurnEventType.REASONING_DELTA:
                evt = TurnEvent.reasoning_event("".join(pending_buffer))
            else:
                pending_buffer.clear()
                pending_type = None
                return
            _put_delta(evt)
            pending_buffer.clear()
            pending_type = None

        def _put_control(event: TurnEvent) -> None:
            """Blocking bounded put for lifecycle events. Logs+returns on timeout."""
            try:
                self.event_queue.put(event, timeout=_CONTROL_PUT_TIMEOUT)
            except queue.Full:
                log_warning(
                    f"BackgroundAgentRunner: control event "
                    f"{event.type.value} could not be enqueued within "
                    f"{_CONTROL_PUT_TIMEOUT:.1f}s — consumer is wedged or "
                    "queue saturated. Logging+dropping. UI may need to "
                    "reconcile state."
                )

        def _put_delta(event: TurnEvent) -> None:
            """Bounded put for stream deltas. Drops on timeout (debug-log).

            Uses the deliberately short ``_DELTA_PUT_TIMEOUT`` — deltas are
            high-frequency, coalescing already absorbs most backpressure,
            and a drop here is acceptable because the final TEXT_DONE
            carries the full text. See block comment on the constant.
            """
            try:
                self.event_queue.put(event, timeout=_DELTA_PUT_TIMEOUT)
            except queue.Full:
                log_debug(f"Event queue full, dropping {event.type.value}")

        def _put_sentinel() -> None:
            """Bounded put for the end-of-stream sentinel.

            Must never block forever — the daemon thread is otherwise
            stuck if the consumer died. Logs an error and returns on
            timeout so ``_run`` can finish and the thread can exit.
            """
            try:
                self.event_queue.put(None, timeout=_SENTINEL_PUT_TIMEOUT)
            except queue.Full:
                log_error(
                    "BackgroundAgentRunner: sentinel could not be enqueued "
                    f"within {_SENTINEL_PUT_TIMEOUT:.1f}s — consumer is "
                    "wedged or dead. Daemon thread exiting without "
                    "notifying consumer; UI must detect via timeout."
                )

        try:
            for event in self.agent_loop.run(user_message):
                if event.type == TurnEventType.TEXT_DELTA:
                    if pending_type is not None and pending_type != TurnEventType.TEXT_DELTA:
                        _flush_pending()
                    pending_type = TurnEventType.TEXT_DELTA
                    if self.event_queue.full():
                        # Backpressure: buffer for coalescing.
                        pending_buffer.append(event.text)
                    else:
                        # Low latency: deliver immediately.
                        if pending_buffer:
                            pending_buffer.append(event.text)
                            event = TurnEvent.text_delta("".join(pending_buffer))
                            pending_buffer.clear()
                            pending_type = None
                        _put_delta(event)
                elif event.type == TurnEventType.REASONING_DELTA:
                    if pending_type is not None and pending_type != TurnEventType.REASONING_DELTA:
                        _flush_pending()
                    pending_type = TurnEventType.REASONING_DELTA
                    if self.event_queue.full():
                        pending_buffer.append(event.reasoning)
                    else:
                        if pending_buffer:
                            pending_buffer.append(event.reasoning)
                            event = TurnEvent.reasoning_event("".join(pending_buffer))
                            pending_buffer.clear()
                            pending_type = None
                        _put_delta(event)
                elif event.type in _BACKGROUND_RUNNER_CONTROL_EVENT_TYPES:
                    if event.type == TurnEventType.RECOVERY_START:
                        # RECOVERY_START is a hard boundary: drop the
                        # pending reasoning buffer if the recovery flow
                        # says so, otherwise flush before the control.
                        discard = event.metadata.get("discard_transient_reasoning", False)
                        if discard and pending_type == TurnEventType.REASONING_DELTA:
                            pending_buffer.clear()
                            pending_type = None
                        else:
                            _flush_pending()
                    else:
                        _flush_pending()
                    _put_control(event)
                else:
                    _flush_pending()
                    _put_delta(event)
        except Exception as e:
            log_error(f"BackgroundAgentRunner error: {e}\n{traceback.format_exc()}")
            _flush_pending()
            _put_control(TurnEvent.error_event(str(e)))
        finally:
            _put_sentinel()

    def cancel(self) -> None:
        self.agent_loop.cancel()

    def wait_stopped(self, timeout: float) -> None:
        """Join the agent thread, bounded.

        Shutdown-only: the thread is a daemon, so this just gives a cancelled
        run the chance to return from a host call before the database goes
        away. A wedged thread is abandoned at the deadline.
        """
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def get_event(self, timeout: float = 0.1) -> TurnEvent | None:
        """Get the next event, or None if queue is empty."""
        try:
            return self.event_queue.get(timeout=timeout)
        except queue.Empty:
            return None


def _is_chunked_read_error(exc: BaseException) -> bool:
    """Return True when *exc* is a transport-layer ``incomplete chunked read``.

    The OpenAI / Anthropic SDKs surface upstream HTTP/1.1 stream
    truncation as ``APIConnectionError`` with messages like
    ``peer closed connection without sending complete message body
    (incomplete chunked read)``. These are always transient and
    retryable: the chunks that did arrive are typically model
    prefill noise, not user-facing content, so the right action is
    to re-raise so the retry layer can resend the request.
    """
    msg = str(exc or "").lower()
    if not msg:
        return False
    needles = (
        "incomplete chunked read",
        "peer closed connection",
        "connection broken",
        "incomplete read",
    )
    return any(needle in msg for needle in needles)


#: Longest ``Retry-After`` a provider may impose on a retry.
_RETRY_AFTER_MAX = 120.0


def _is_glm_provider(config: LucNhanConfig, provider: LLMProvider) -> bool:
    """True iff the active provider speaks the GLM dialect.

    Single source of truth shared by the guard factory and the
    recovery builder. Returns True when ``provider.extra`` carries
    ``dialect == "glm"`` or the provider advertises itself as GLM.
    """
    extra = getattr(getattr(config, "provider", None), "extra", None) or {}
    return extra.get("dialect") == "glm" or getattr(provider, "name", "") == "glm"
