"""Tests for the tool approval gate extension (requires_approval).

install_microcode_optimizer exec()s LLM-authored Python, so it must be
approval-gated like execute_python. These tests pin:

1. ``ToolDefinition.requires_approval`` exists (default False).
2. ``install_microcode_optimizer`` sets it to True.
3. ``AgentLoop._execute_single_tool`` routes any tool whose definition
   sets ``requires_approval`` through ``_wait_for_approval`` — deny must
   block execution, allow must run the handler, and plain tools must not
   trigger the gate.
"""

from __future__ import annotations

import os
import sys
import unittest
from collections.abc import Callable
from collections.abc import Generator as GeneratorType
from typing import Any
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
from tests.mocks.ida_mock import install_ida_mocks

install_ida_mocks()

from lucnhan.agent.loop import AgentLoop
from lucnhan.agent.turn import TurnEvent, TurnEventType
from lucnhan.core.config import LucNhanConfig
from lucnhan.core.types import ModelInfo, ProviderCapabilities, ToolCall
from lucnhan.providers.base import LLMProvider
from lucnhan.state.session import SessionState
from lucnhan.tools.base import ParameterSchema, ToolDefinition
from lucnhan.tools.registry import ToolRegistry


class _NullProvider(LLMProvider):
    """Provider stub — the gate tests drive _execute_single_tool directly."""

    def __init__(self) -> None:
        super().__init__(api_key="test", model="mock-model")

    @property
    def name(self) -> str:
        return "mock"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities()

    def _get_client(self) -> None:
        return None

    def _fetch_models_live(self) -> list[ModelInfo]:
        return [ModelInfo(id="mock-model", name="Mock", provider="mock")]

    @staticmethod
    def _builtin_models() -> list[ModelInfo]:
        return [ModelInfo(id="mock-model", name="Mock", provider="mock")]

    def _format_messages(self, messages: list) -> list:
        return messages

    def _build_request_kwargs(self, messages, tools, temperature, max_tokens, system, **kwargs):
        return {}

    def _call_api(self, client, kwargs):
        return None

    def _normalize_response(self, raw):
        return raw

    def _handle_api_error(self, e: Exception) -> None:
        raise e

    def _stream_chunks(self, client, kwargs, cancel_event=None):
        yield from ()


def _drain_generator_with_return(
    generator: GeneratorType,
    on_first_yield: Callable[[], None] | None = None,
) -> tuple[list, Any]:
    """Drain a generator, returning events and return value.

    *on_first_yield* runs after the first event, i.e. after the request was
    published — answering earlier would be a stale click.
    """
    events: list = []
    while True:
        try:
            events.append(next(generator))
            if on_first_yield is not None:
                on_first_yield()
                on_first_yield = None
        except StopIteration as stopped:
            return events, stopped.value


class TestRequiresApprovalFlag(unittest.TestCase):
    def test_tool_definition_requires_approval_defaults_false(self):
        td = ToolDefinition(name="plain", description="d")
        self.assertIs(td.requires_approval, False)

    def test_tool_definition_accepts_requires_approval(self):
        td = ToolDefinition(
            name="x",
            description="d",
            parameters=[],
            handler=lambda: "",
            requires_approval=True,
        )
        self.assertIs(td.requires_approval, True)

    def test_install_microcode_optimizer_flagged_requires_approval(self):
        from lucnhan.ida.tools.microcode import install_microcode_optimizer

        # @tool attaches the ToolDefinition as a function attribute.
        defn = getattr(install_microcode_optimizer, "_tool_definition", None)
        self.assertIsNotNone(defn)
        self.assertIs(defn.requires_approval, True)


class TestApprovalGateBehavior(unittest.TestCase):
    """The agent loop must gate requires_approval tools like execute_python."""

    def _make_loop(self, tools: ToolRegistry) -> AgentLoop:
        config = LucNhanConfig()
        config.auto_context = False  # Skip IDA API calls
        session = SessionState(provider_name="mock", model_name="mock-model")
        return AgentLoop(provider=_NullProvider(), tool_registry=tools, config=config, session=session)

    @staticmethod
    def _guarded_registry(executed: list[str]) -> ToolRegistry:
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="guarded_tool",
                description="Executes agent-authored code",
                parameters=[ParameterSchema(name="code", type="string", description="code", required=True)],
                handler=lambda code: (executed.append(code), f"ran {code}")[1],
                requires_approval=True,
            )
        )
        return registry

    def test_requires_approval_tool_requests_approval_and_honors_deny(self):
        executed: list[str] = []
        loop = self._make_loop(self._guarded_registry(executed))
        tc = ToolCall(id="call_gate_1", name="guarded_tool", arguments={"code": "boom"})

        events, tr = _drain_generator_with_return(
            loop._execute_single_tool(tc), on_first_yield=lambda: loop._tool_approval_queue.put("deny")
        )

        approval_events = [e for e in events if e.type == TurnEventType.TOOL_APPROVAL_REQUEST]
        self.assertEqual(len(approval_events), 1)
        self.assertEqual(approval_events[0].tool_name, "guarded_tool")
        self.assertEqual(executed, [], "denied tool must never execute")
        self.assertTrue(tr.is_error)
        self.assertIn("denied by user", tr.content)

    def test_requires_approval_tool_runs_after_allow(self):
        executed: list[str] = []
        loop = self._make_loop(self._guarded_registry(executed))
        tc = ToolCall(id="call_gate_2", name="guarded_tool", arguments={"code": "ok"})

        _events, tr = _drain_generator_with_return(
            loop._execute_single_tool(tc), on_first_yield=lambda: loop._tool_approval_queue.put("allow")
        )

        self.assertEqual(executed, ["ok"])
        self.assertFalse(tr.is_error)
        self.assertIn("ran ok", tr.content)

    def test_plain_tool_skips_approval_gate(self):
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="plain_tool",
                description="No approval needed",
                parameters=[ParameterSchema(name="code", type="string", description="c", required=True)],
                handler=lambda code: f"ran {code}",
            )
        )
        loop = self._make_loop(registry)
        tc = ToolCall(id="call_gate_3", name="plain_tool", arguments={"code": "x"})

        events, tr = _drain_generator_with_return(loop._execute_single_tool(tc))

        types = [e.type for e in events]
        self.assertNotIn(TurnEventType.TOOL_APPROVAL_REQUEST, types)
        self.assertFalse(tr.is_error)
        self.assertIn("ran x", tr.content)


class TestDelegateExternalTaskGate(unittest.TestCase):
    """``delegate_external_task`` spawns external CLI agents (or HTTP
    endpoints) driven by LLM-authored task text — the pseudo-tool
    dispatch inside a normal agent turn must be approval-gated like
    execute_python: deny blocks the subprocess, allow dispatches once,
    and the prompt shows the target agent + full task text. The
    explicit ``/a2a`` user command stays ungated (user-mediated).
    """

    def _make_loop(self) -> AgentLoop:
        config = LucNhanConfig()
        config.auto_context = False  # Skip IDA API calls
        session = SessionState(provider_name="mock", model_name="mock-model")
        return AgentLoop(provider=_NullProvider(), tool_registry=ToolRegistry(), config=config, session=session)

    @staticmethod
    def _delegate_tc() -> ToolCall:
        return ToolCall(
            id="call_delegate_1",
            name="delegate_external_task",
            arguments={"agent": "claude", "task": "analyze sample.exe for C2 callbacks"},
        )

    def test_delegate_requires_approval_and_honors_deny(self):
        loop = self._make_loop()
        tc = self._delegate_tc()
        dispatched: list[dict] = []

        def fake_run(self_dispatcher, agent_name, task, cancel_event=None, include_context=""):
            dispatched.append({"agent": agent_name, "task": task})
            yield TurnEvent.text_delta("payload")

        with patch("lucnhan.agent.a2a.dispatcher.A2ADispatcher.run_task", new=fake_run):
            events, tr = _drain_generator_with_return(
                loop._handle_delegate_external_task_tool(tc),
                on_first_yield=lambda: loop._tool_approval_queue.put("deny"),
            )

        approval_events = [e for e in events if e.type == TurnEventType.TOOL_APPROVAL_REQUEST]
        self.assertEqual(len(approval_events), 1)
        self.assertEqual(approval_events[0].tool_name, "delegate_external_task")
        self.assertEqual(dispatched, [], "denied delegation must never spawn a subprocess")
        self.assertTrue(tr.is_error)
        self.assertIn("denied by user", tr.content)

    def test_partial_output_survives_a_later_error(self):
        """An agent that streams then fails must not lose its work."""
        loop = self._make_loop()
        tc = self._delegate_tc()

        def fake_run(self_dispatcher, agent_name, task, cancel_event=None, include_context=""):
            yield TurnEvent.text_delta("first finding")
            yield TurnEvent.error_event("Timeout after 120s")

        with patch("lucnhan.agent.a2a.dispatcher.A2ADispatcher.run_task", new=fake_run):
            _events, tr = _drain_generator_with_return(
                loop._handle_delegate_external_task_tool(tc),
                on_first_yield=lambda: loop._tool_approval_queue.put("allow"),
            )

        self.assertTrue(tr.is_error)
        self.assertIn("first finding", tr.content)
        self.assertIn("Timeout after 120s", tr.content)

    def test_delegate_runs_after_allow(self):
        loop = self._make_loop()
        tc = self._delegate_tc()
        dispatched: list[dict] = []

        def fake_run(self_dispatcher, agent_name, task, cancel_event=None, include_context=""):
            dispatched.append({"agent": agent_name, "task": task})
            yield TurnEvent.text_delta("external answer")

        with patch("lucnhan.agent.a2a.dispatcher.A2ADispatcher.run_task", new=fake_run):
            _events, tr = _drain_generator_with_return(
                loop._handle_delegate_external_task_tool(tc),
                on_first_yield=lambda: loop._tool_approval_queue.put("allow"),
            )

        self.assertEqual(
            dispatched,
            [{"agent": "claude", "task": "analyze sample.exe for C2 callbacks"}],
            "exactly one dispatcher run with the requested agent + task",
        )
        self.assertFalse(tr.is_error)
        self.assertIn("external answer", tr.content)

    def test_delegate_approval_prompt_shows_agent_and_task(self):
        loop = self._make_loop()
        tc = self._delegate_tc()

        def fake_run(self_dispatcher, agent_name, task, cancel_event=None, include_context=""):
            yield TurnEvent.text_delta("ok")

        with patch("lucnhan.agent.a2a.dispatcher.A2ADispatcher.run_task", new=fake_run):
            events, _tr = _drain_generator_with_return(
                loop._handle_delegate_external_task_tool(tc),
                on_first_yield=lambda: loop._tool_approval_queue.put("allow"),
            )

        approval = next(e for e in events if e.type == TurnEventType.TOOL_APPROVAL_REQUEST)
        self.assertIn("claude", approval.text)
        self.assertIn("analyze sample.exe for C2 callbacks", approval.text)
        # Raw JSON args are part of the prompt too — both fields visible.
        self.assertIn("claude", approval.tool_args)
        self.assertIn("analyze sample.exe for C2 callbacks", approval.tool_args)

    def test_a2a_mode_stays_ungated(self):
        """The explicit /a2a slash command routes through run_a2a_mode
        (not the pseudo-tool handler) and never requests approval."""
        from lucnhan.agent.a2a.types import A2AEvent, ExternalAgentConfig
        from lucnhan.agent.modes.a2a import run_a2a_mode

        loop = MagicMock()
        loop._cancelled = None
        loop.config = MagicMock()
        loop.config.a2a_auto_discover = True
        loop.config.a2a_agents = []
        agents = [ExternalAgentConfig(name="claude", transport="subprocess", endpoint="claude")]

        def fake_run(*args, **kwargs):
            yield A2AEvent(type="stdout", text="working")
            yield A2AEvent(type="completed", text="done!", done=True)

        with (
            patch("lucnhan.agent.a2a.dispatcher.SubprocessBridge.discover", return_value=agents),
            patch("lucnhan.agent.a2a.dispatcher.SubprocessBridge.run_task", new=fake_run),
        ):
            events, _ = _drain_generator_with_return(run_a2a_mode(loop, "claude do thing", "", []))

        types = [e.type for e in events]
        self.assertNotIn(TurnEventType.TOOL_APPROVAL_REQUEST, types)
        self.assertTrue(any(e.type == TurnEventType.TEXT_DONE for e in events))


if __name__ == "__main__":
    unittest.main()


class TestDoubleGate(unittest.TestCase):
    """A tool gated for approval AND for mutation must be asked once.

    ``execute_python`` is approval-gated and marked ``mutating``; with
    ``approve_mutations`` on, the loop used to emit a second request for the
    same call. The UI widget latches ``_decided`` on the first click and the
    second request had no answerable controls, so the turn hung until cancel.
    """

    def _make_loop(self, tools: ToolRegistry) -> AgentLoop:
        config = LucNhanConfig()
        config.auto_context = False
        config.approve_mutations = True
        session = SessionState(provider_name="mock", model_name="mock-model")
        return AgentLoop(provider=_NullProvider(), tool_registry=tools, config=config, session=session)

    @staticmethod
    def _registry(executed: list[str], *, requires_approval: bool) -> ToolRegistry:
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="gated_tool",
                description="gated",
                parameters=[ParameterSchema(name="code", type="string", description="c", required=True)],
                handler=lambda code: (executed.append(code), f"ran {code}")[1],
                requires_approval=requires_approval,
                mutating=True,
            )
        )
        return registry

    def test_approval_plus_mutation_asks_once(self):
        executed: list[str] = []
        loop = self._make_loop(self._registry(executed, requires_approval=True))
        tc = ToolCall(id="call_double_1", name="gated_tool", arguments={"code": "x"})

        events, tr = _drain_generator_with_return(
            loop._execute_single_tool(tc), on_first_yield=lambda: loop._tool_approval_queue.put("allow")
        )

        approvals = [e for e in events if e.type == TurnEventType.TOOL_APPROVAL_REQUEST]
        self.assertEqual(len(approvals), 1, "the same call must not be approved twice")
        self.assertEqual(executed, ["x"])
        self.assertFalse(tr.is_error)

    def test_mutation_only_tool_is_still_asked_once(self):
        executed: list[str] = []
        loop = self._make_loop(self._registry(executed, requires_approval=False))
        tc = ToolCall(id="call_double_2", name="gated_tool", arguments={"code": "y"})

        events, tr = _drain_generator_with_return(
            loop._execute_single_tool(tc), on_first_yield=lambda: loop._tool_approval_queue.put("deny")
        )

        approvals = [e for e in events if e.type == TurnEventType.TOOL_APPROVAL_REQUEST]
        self.assertEqual(len(approvals), 1)
        self.assertEqual(executed, [])
        self.assertIn("Mutation denied", tr.content)

    def test_mutation_after_denial_is_asked_again(self):
        executed: list[str] = []
        loop = self._make_loop(self._registry(executed, requires_approval=False))
        for i in range(2):
            tc = ToolCall(id=f"call_again_{i}", name="gated_tool", arguments={"code": str(i)})
            events, _tr = _drain_generator_with_return(
                loop._execute_single_tool(tc), on_first_yield=lambda: loop._tool_approval_queue.put("deny")
            )
            approvals = [e for e in events if e.type == TurnEventType.TOOL_APPROVAL_REQUEST]
            self.assertEqual(len(approvals), 1, f"call {i} must be asked")
        self.assertEqual(executed, [])
