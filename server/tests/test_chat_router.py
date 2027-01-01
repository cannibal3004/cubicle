from fastapi import HTTPException
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.routers import chat as chat_router
from app.services.context_builder import build_history_messages
from app.services.turn_manager import TurnManager
from app.services.action_gateway import ActionGateway
from app.services.llm_config import LLMConfig
from app.services.storage_service import StorageService
from app.services.workspace_service import WorkspaceService
from app.services import storage_service as storage_module


class NoComposio:
    def get_api_key(self):
        return ""


class DecidingApprovalBroker:
    """Approval broker stand-in that answers every request the same way."""

    def __init__(self, decision="allow"):
        self.decision = decision
        self.opened = []

    def open(self, thread_id, bot_id, call, request_id=None):
        self.opened.append(request_id)
        return {
            "request_id": request_id,
            "thread_id": thread_id,
            "bot_id": bot_id,
            "tool": call.name,
            "summary": call.summary,
            "arguments": call.arguments_for_display,
            "status": "pending",
        }

    async def wait(self, request_id):
        return self.decision


def _scripted_stream(recorder, rounds):
    """Yield a different scripted event list on each call, recording inputs."""
    state = {"calls": 0}

    async def stream_chat_completion(model, messages, system_prompt="", config=None, tools=None, one_shot=False):
        index = min(state["calls"], len(rounds) - 1)
        state["calls"] += 1
        recorder.setdefault("rounds", []).append(
            {"model": model, "messages": [dict(m) for m in messages], "system_prompt": system_prompt, "tools": tools}
        )
        for event in rounds[index]:
            yield event

    return stream_chat_completion


def _fake_stream(recorder):
    async def stream_chat_completion(model, messages, system_prompt="", config=None, tools=None, one_shot=False):
        recorder["model"] = model
        recorder["messages"] = messages
        recorder["system_prompt"] = system_prompt
        recorder["tools"] = tools
        yield {"type": "reasoning.delta", "delta": "Considering "}
        yield {"type": "reasoning.delta", "delta": "the question."}
        yield {"type": "content.delta", "delta": "Hello "}
        yield {"type": "content.delta", "delta": "there"}
        yield {"type": "turn.completed", "ok": True}

    return stream_chat_completion


async def _collect_sse(response):
    # sse-starlette keeps the raw generator as `body_iterator` and encodes each
    # {"event", "data"} dict only when the response is actually sent.
    events = []
    async for chunk in response.body_iterator:
        if isinstance(chunk, dict):
            events.append(json.loads(chunk["data"]))
            continue
        text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
        for line in text.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[len("data:"):].strip()))
    return events


async def _fake_context_window(config, model):
    return 32000


def _fake_request(last_event_id=None):
    headers = {"last-event-id": str(last_event_id)} if last_event_id is not None else {}
    return SimpleNamespace(headers=headers)


async def _start_and_stream(thread_id, model=None, after=0):
    """Start a server-side turn, then follow it to the end like the browser does."""
    started = await chat_router.start_turn(thread_id, chat_router.StartTurnRequest(model=model))
    response = await chat_router.stream_turn(thread_id, _fake_request(), turn=None, after=after)
    events = await _collect_sse(response)
    return started, events


class ChatStreamRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.storage = StorageService(Path(self.temp_dir.name))
        self.config = LLMConfig(
            provider="openai_compatible",
            api_key="",
            base_url="http://localhost:11434/v1",
            reasoning_effort="",
            default_model="default-model",
        )

    def tearDown(self):
        try:
            self.temp_dir.cleanup()
        except PermissionError:
            # Windows keeps the SQLite file open briefly after the last connection.
            pass

    def _patches(self, recorder, stream=None, gateway=None, config=None, manager=None):
        patches = [
            mock.patch.object(storage_module, "storage_service", self.storage),
            mock.patch.object(chat_router.llm_service, "current_llm_config", return_value=config or self.config),
            mock.patch.object(chat_router.llm_service, "stream_chat_completion", stream or _fake_stream(recorder)),
            mock.patch.object(chat_router, "composio_service", NoComposio()),
            mock.patch.object(chat_router, "turn_manager", manager or TurnManager()),
            mock.patch.object(chat_router, "_context_window_for", _fake_context_window),
            # Conversation titles are written in the background by a model request of their own:
            # not here, where the model's replies are scripted (tests/test_conversations covers them).
            mock.patch.object(chat_router.conversation_titles, "schedule", lambda thread_id: None),
        ]
        if gateway is not None:
            patches.append(mock.patch.object(chat_router, "action_gateway", gateway))
        return patches

    def _run_turn(self, thread_id, model=None, stream=None, gateway=None, config=None):
        recorder = {}
        patches = self._patches(recorder, stream=stream, gateway=gateway, config=config)
        for p in patches:
            p.start()
        try:
            _, events = asyncio.run(_start_and_stream(thread_id, model=model))
        finally:
            for p in reversed(patches):
                p.stop()
        return recorder, events

    def _gateway(self, decision="allow"):
        workspace_root = Path(self.temp_dir.name) / "workspace"
        workspace_root.mkdir(exist_ok=True)
        (workspace_root / "hello.txt").write_text("hello", encoding="utf-8")
        broker = DecidingApprovalBroker(decision)
        return ActionGateway(workspace=WorkspaceService(workspace_root), approvals=broker, audit=self.storage), broker

    def test_plain_turn_streams_deltas_and_persists_the_reply(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "hi"}
        )

        recorder, events = self._run_turn(bot["id"])

        self.assertEqual(events[0]["type"], "turn.started")
        self.assertEqual(events[0]["model"], bot["model"])
        self.assertEqual([e["delta"] for e in events if e["type"] == "content.delta"], ["Hello ", "there"])
        self.assertEqual(
            [e["delta"] for e in events if e["type"] == "reasoning.delta"],
            ["Considering ", "the question."],
        )
        self.assertEqual(events[-1]["type"], "turn.completed")

        self.assertEqual(recorder["model"], bot["model"])
        self.assertIn(bot["system_prompt"], recorder["system_prompt"])
        self.assertIn("## Tools", recorder["system_prompt"])
        self.assertEqual([t["function"]["name"] for t in recorder["tools"]], ["shared_folder_list", "shared_folder_read", "shared_folder_write", "shared_folder_delete", "share_file", "memory_read", "memory_write", "memory_edit", "skill_read", "skill_save", "skill_publish", "work_notes_read", "work_notes_write", "work_notes_edit", "project_log", "project_log_read", "projects_list", "project_create", "project_join", "todo_list", "todo_add", "todo_update", "todo_clear", "schedule_list", "schedule_create", "schedule_update", "schedule_delete", "ask_user", "web_fetch", "cubicle_help", "subagent_run", "bots_list", "bots_status", "bots_create", "bots_send", "bots_reply", "mcp_list_servers", "mcp_add_server", "mcp_test_server", "mcp_remove_server"])
        self.assertEqual(recorder["messages"][-1], {"role": "user", "content": "hi", "image_url": None})

        saved = self.storage.get_messages(bot["id"])
        self.assertEqual(saved[-1]["sender"], "bot")
        self.assertEqual(saved[-1]["text"], "Hello there")
        # Thinking is kept for display but stays out of `text`, which is what
        # gets replayed to the model on the next turn.
        self.assertEqual(saved[-1]["raw_payload"], {"reasoning": "Considering the question.", "reasoning_parts": [{"at": 0, "after": 0, "start": 0}]})
        self.assertNotIn("Considering", saved[-1]["text"])

    def test_unknown_threads_are_not_found_and_a_request_model_overrides_the_bots(self):
        # A thread is one of the caller's bots; anything else does not exist for them.
        with self.assertRaises(HTTPException) as ctx:
            self._run_turn("no-such-bot")
        self.assertEqual(ctx.exception.status_code, 404)

        bot = self.storage.get_bots()[0]
        self.storage.add_message({"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "hi"})
        recorder, events = self._run_turn(bot["id"])
        self.assertEqual(recorder["model"], bot["model"])
        recorder, _ = self._run_turn(bot["id"], model="override-model")
        self.assertEqual(recorder["model"], "override-model")

    def test_model_tool_call_runs_through_the_gateway_and_feeds_back(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "what is in the workspace?"}
        )
        gateway, broker = self._gateway("allow")
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                [
                    {"type": "content.delta", "delta": "Let me look."},
                    {"type": "tool_calls", "calls": [{"id": "call_1", "name": "shared_folder_list", "arguments": "{}"}]},
                    {"type": "turn.completed", "ok": True},
                ],
                [
                    {"type": "content.delta", "delta": "There is hello.txt."},
                    {"type": "turn.completed", "ok": True},
                ],
            ],
        )

        _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)

        types = [e["type"] for e in events]
        self.assertEqual(types.count("request.opened"), 1)
        self.assertIn("tool.started", types)
        completed = next(e for e in events if e["type"] == "tool.completed")
        self.assertEqual(completed["callName"], "shared_folder_list")
        self.assertEqual(completed["tool"], "workspace.list")
        self.assertEqual([entry["name"] for entry in completed["result"]["entries"]], ["hello.txt"])
        self.assertEqual(len(broker.opened), 1)

        self.assertEqual(len(recorder["rounds"]), 2)
        second = recorder["rounds"][1]["messages"]
        self.assertEqual(second[-2]["role"], "assistant")
        self.assertEqual(second[-2]["tool_calls"][0]["name"], "shared_folder_list")
        self.assertEqual(second[-1]["role"], "tool")
        self.assertEqual(second[-1]["tool_call_id"], "call_1")
        self.assertIn("hello.txt", second[-1]["content"])

        saved = self.storage.get_messages(bot["id"])[-1]
        self.assertEqual(saved["text"], "Let me look.\n\nThere is hello.txt.")
        self.assertEqual(saved["raw_payload"]["tool_calls"][0]["status"], "completed")
        self.assertEqual(saved["raw_payload"]["tool_calls"][0]["name"], "shared_folder_list")

    def test_denied_tool_call_is_reported_to_the_model_and_not_executed(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "write a file"}
        )
        gateway, _ = self._gateway("deny")
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                [
                    {"type": "tool_calls", "calls": [{"id": "call_1", "name": "shared_folder_write", "arguments": "{\"path\": \"new.txt\", \"content\": \"x\"}"}]},
                    {"type": "turn.completed", "ok": True},
                ],
                [{"type": "content.delta", "delta": "Understood, I will not write it."}, {"type": "turn.completed", "ok": True}],
            ],
        )

        _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)

        self.assertIn("tool.denied", [e["type"] for e in events])
        self.assertNotIn("tool.started", [e["type"] for e in events])
        self.assertFalse((Path(self.temp_dir.name) / "workspace" / "new.txt").exists())
        tool_message = recorder["rounds"][1]["messages"][-1]
        self.assertEqual(tool_message["role"], "tool")
        self.assertIn("denied", tool_message["content"])
        saved = self.storage.get_messages(bot["id"])[-1]
        self.assertEqual(saved["raw_payload"]["tool_calls"][0]["status"], "denied")
        self.assertEqual(saved["text"], "Understood, I will not write it.")

    def test_invalid_tool_arguments_never_reach_the_gateway(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "read it"}
        )
        gateway, broker = self._gateway("allow")
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                [
                    {"type": "tool_calls", "calls": [{"id": "call_1", "name": "shared_folder_read", "arguments": "{}"}]},
                    {"type": "turn.completed", "ok": True},
                ],
                [{"type": "content.delta", "delta": "Which file?"}, {"type": "turn.completed", "ok": True}],
            ],
        )

        _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)

        failed = next(e for e in events if e["type"] == "tool.failed")
        self.assertIn("'path' is required", failed["error"])
        self.assertEqual(broker.opened, [])
        self.assertIn("'path' is required", recorder["rounds"][1]["messages"][-1]["content"])

    def test_tool_rounds_are_capped(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "loop"}
        )
        gateway, _ = self._gateway("allow")
        recorder = {}
        forever = [
            {"type": "tool_calls", "calls": [{"id": "c", "name": "shared_folder_list", "arguments": "{}"}]},
            {"type": "turn.completed", "ok": True},
        ]
        with mock.patch.object(chat_router.settings, "LLM_MAX_TOOL_ROUNDS", 2):
            _, events = self._run_turn(bot["id"], stream=_scripted_stream(recorder, [forever]), gateway=gateway)

        # Two tool rounds, then one forced text-only round without tools.
        self.assertEqual(len(recorder["rounds"]), 3)
        self.assertIsNotNone(recorder["rounds"][1]["tools"])
        self.assertIsNone(recorder["rounds"][2]["tools"])
        self.assertIn("tool budget for this turn is used up", recorder["rounds"][2]["system_prompt"])
        # The second round's calls were answered as skipped, never executed.
        last_tool_message = recorder["rounds"][2]["messages"][-1]
        self.assertEqual(last_tool_message["role"], "tool")
        self.assertIn("skipped", last_tool_message["content"])
        self.assertEqual([e["type"] for e in events].count("tool.started"), 1)
        # The scripted model still produced no text, so the fallback note is shown.
        self.assertIn("Stopped after 2 tool rounds", "".join(e.get("delta", "") for e in events if e["type"] == "content.delta"))
        saved = self.storage.get_messages(bot["id"])[-1]
        self.assertEqual([r["status"] for r in saved["raw_payload"]["tool_calls"]], ["completed", "skipped"])

    def test_rounds_that_only_repeat_earlier_calls_end_the_tool_loop(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "loop"}
        )
        gateway, _ = self._gateway("allow")
        recorder = {}
        same_call = [
            {"type": "tool_calls", "calls": [{"id": "c", "name": "shared_folder_list", "arguments": "{\"path\": \".\"}"}]},
            {"type": "turn.completed", "ok": True},
        ]
        patches = [
            mock.patch.object(chat_router.settings, "LLM_MAX_TOOL_ROUNDS", 50),
            mock.patch.object(chat_router.settings, "LLM_STALLED_ROUNDS", 2),
        ]
        for p in patches:
            p.start()
        try:
            _, events = self._run_turn(bot["id"], stream=_scripted_stream(recorder, [same_call]), gateway=gateway)
        finally:
            for p in reversed(patches):
                p.stop()

        # Round 1 is new; rounds 2 and 3 repeat it with the same listing; then the final call.
        self.assertEqual(len(recorder["rounds"]), 4)
        self.assertIsNotNone(recorder["rounds"][2]["tools"])
        self.assertIsNone(recorder["rounds"][3]["tools"])
        self.assertIn("not making progress", recorder["rounds"][3]["system_prompt"])
        self.assertEqual([e["type"] for e in events].count("tool.started"), 3)
        limit = next(e for e in events if e["type"] == "turn.limit")
        self.assertEqual((limit["reason"], limit["rounds"]), ("stalled", 3))
        self.assertIn("only repeated earlier calls", "".join(e.get("delta", "") for e in events if e["type"] == "content.delta"))

    def test_calls_whose_results_change_are_progress(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "loop"}
        )
        gateway, _ = self._gateway("allow")
        recorder = {}
        write = [
            {"type": "tool_calls", "calls": [{"id": "w", "name": "shared_folder_write", "arguments": "{\"path\": \"n.txt\", \"content\": \"1\"}"}]},
            {"type": "turn.completed", "ok": True},
        ]
        look = [
            {"type": "tool_calls", "calls": [{"id": "r", "name": "shared_folder_read", "arguments": "{\"path\": \"n.txt\"}"}]},
            {"type": "turn.completed", "ok": True},
        ]
        append = [
            {"type": "tool_calls", "calls": [{"id": "w2", "name": "shared_folder_write", "arguments": "{\"path\": \"n.txt\", \"content\": \"12\"}"}]},
            {"type": "turn.completed", "ok": True},
        ]
        done = [{"type": "content.delta", "delta": "Done."}, {"type": "turn.completed", "ok": True}]
        with mock.patch.object(chat_router.settings, "LLM_STALLED_ROUNDS", 1):
            _, events = self._run_turn(bot["id"], stream=_scripted_stream(recorder, [write, look, append, look, done]), gateway=gateway)
        # The second read returns different content, so nothing stalled.
        self.assertEqual(len(recorder["rounds"]), 5)
        self.assertNotIn("turn.limit", [e["type"] for e in events])
        self.assertEqual("".join(e.get("delta", "") for e in events if e["type"] == "content.delta").strip(), "Done.")

    def test_a_turn_that_fills_the_window_by_itself_trims_its_older_rounds_and_goes_on(self):
        bot = self.storage.get_bots()[0]
        # Only this turn's own user message: compaction has nothing older to fold.
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "write it up"}
        )
        gateway, _ = self._gateway("allow")
        recorder = {}
        report = "r" * 40_000
        stream = _scripted_stream(
            recorder,
            [
                [{"type": "tool_calls", "calls": [{"id": "c1", "name": "shared_folder_write",
                                                   "arguments": json.dumps({"path": "report.md", "content": report})}]},
                 {"type": "usage", "prompt_tokens": 5_000, "completion_tokens": 20},
                 {"type": "turn.completed", "ok": True}],
                # Past the 90% stop line of the 32k window.
                [{"type": "tool_calls", "calls": [{"id": "c2", "name": "shared_folder_list", "arguments": "{}"}]},
                 {"type": "usage", "prompt_tokens": 29_500, "completion_tokens": 20},
                 {"type": "turn.completed", "ok": True}],
                [{"type": "content.delta", "delta": "Done."},
                 {"type": "usage", "prompt_tokens": 20_000, "completion_tokens": 5},
                 {"type": "turn.completed", "ok": True}],
            ],
        )
        _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)
        kinds = [e["type"] for e in events]
        self.assertIn("context.trimmed", kinds)
        self.assertNotIn("turn.limit", kinds)
        self.assertEqual(len(recorder["rounds"]), 3)
        third = recorder["rounds"][2]
        self.assertIsNotNone(third["tools"])  # still free to call tools
        written = next(m for m in third["messages"] if m.get("tool_calls") and m["tool_calls"][0]["id"] == "c1")
        arguments = json.loads(written["tool_calls"][0]["arguments"])
        self.assertEqual(arguments["path"], "report.md")
        self.assertLess(len(arguments["content"]), 1_000)
        self.assertIn("cut to make room", arguments["content"])
        # The newest round is whole; the first round went to the model whole too.
        self.assertEqual(third["messages"][-1]["tool_call_id"], "c2")
        first_written = recorder["rounds"][1]["messages"]
        self.assertTrue(any(m.get("tool_calls") and report in m["tool_calls"][0]["arguments"] for m in first_written))
        stored = self.storage.get_messages(bot["id"])[-1]
        self.assertEqual(stored["text"], "Done.")
        self.assertEqual(stored["raw_payload"]["usage"]["context_trims"], 1)

    def test_a_full_context_that_cannot_be_compacted_ends_the_tool_loop(self):
        bot = self.storage.get_bots()[0]
        # Only this turn's own user message: there is nothing older to fold.
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "dig"}
        )
        gateway, _ = self._gateway("allow")
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                [{"type": "tool_calls", "calls": [{"id": "c1", "name": "shared_folder_list", "arguments": "{}"}]},
                 {"type": "usage", "prompt_tokens": 29_500, "completion_tokens": 20},
                 {"type": "turn.completed", "ok": True}],
                [{"type": "content.delta", "delta": "Here is what I have."},
                 {"type": "usage", "prompt_tokens": 29_600, "completion_tokens": 5},
                 {"type": "turn.completed", "ok": True}],
            ],
        )
        _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)
        kinds = [e["type"] for e in events]
        self.assertIn("context.compacting", kinds)
        self.assertNotIn("context.compacted", kinds)
        limit = next(e for e in events if e["type"] == "turn.limit")
        self.assertEqual((limit["reason"], limit["rounds"]), ("context", 1))
        self.assertEqual(len(recorder["rounds"]), 2)
        self.assertIsNone(recorder["rounds"][1]["tools"])
        self.assertIn("context window is nearly full", recorder["rounds"][1]["system_prompt"])
        # The last round's tool result was still fed back before the answer.
        self.assertEqual(recorder["rounds"][1]["messages"][-1]["tool_call_id"], "c1")
        self.assertEqual(
            "".join(e.get("delta", "") for e in events if e["type"] == "content.delta").strip(),
            "Here is what I have.\n\n[Stopped: the context window is full and could not be compacted further.]",
        )

    def test_unfinished_todo_items_are_named_when_tools_are_withdrawn(self):
        bots = self.storage.get_bots()
        bot = bots[0]
        bot["todo"] = [
            {"id": "t1", "text": "read", "state": "done"},
            {"id": "t2", "text": "write", "state": "doing"},
            {"id": "t3", "text": "test", "state": "open"},
        ]
        self.storage.save_bots(bots)
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "dig"}
        )
        gateway, _ = self._gateway("allow")
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                [{"type": "tool_calls", "calls": [{"id": "c1", "name": "shared_folder_list", "arguments": "{}"}]},
                 {"type": "usage", "prompt_tokens": 29_500, "completion_tokens": 20},
                 {"type": "turn.completed", "ok": True}],
                [{"type": "content.delta", "delta": "Left: write, test."},
                 {"type": "usage", "prompt_tokens": 29_600, "completion_tokens": 5},
                 {"type": "turn.completed", "ok": True}],
            ],
        )
        with mock.patch("app.services.storage_service.storage_service", self.storage):
            _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)
        self.assertEqual(next(e for e in events if e["type"] == "turn.limit")["reason"], "context")
        self.assertIn("still has 2 unfinished item(s)", recorder["rounds"][1]["system_prompt"])

    def test_a_tool_call_cut_at_the_output_limit_costs_one_round_not_the_turn(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "probe"}
        )
        gateway, _ = self._gateway("allow")
        recorder = {}
        broken = '{"command": "cd /workspace && python3 - <<PY\\nhosts=[' + '\\"x\\",' * 50
        stream = _scripted_stream(
            recorder,
            [
                [{"type": "tool_calls", "calls": [{"id": "c1", "name": "computer_terminal_execute", "arguments": broken}]},
                 {"type": "truncated", "reason": "length"},
                 {"type": "turn.completed", "ok": True}],
                [{"type": "content.delta", "delta": "That was too long; here is a shorter plan."}, {"type": "turn.completed", "ok": True}],
            ],
        )
        _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)
        kinds = [e["type"] for e in events]
        self.assertIn("turn.truncated", kinds)
        failed = next(e for e in events if e["type"] == "tool.failed")
        self.assertIn("not valid JSON", failed["error"])
        self.assertIn("cut off at the completion token limit", failed["error"])
        # The second round happened, and what it was sent is valid for a strict server.
        self.assertEqual(len(recorder["rounds"]), 2)
        replayed = recorder["rounds"][1]["messages"]
        assistant = next(m for m in replayed if m.get("role") == "assistant" and m.get("tool_calls"))
        parsed = json.loads(assistant["tool_calls"][0]["arguments"])
        self.assertIn("malformed_arguments", parsed)
        self.assertIn("cut off", replayed[-1]["content"])
        self.assertEqual("".join(e.get("delta", "") for e in events if e["type"] == "content.delta").strip(), "That was too long; here is a shorter plan.")
        # The stored record keeps the quoted text, so it can be inspected later.
        stored = self.storage.get_messages(bot["id"])[-1]["raw_payload"]["tool_calls"][0]
        self.assertIn("malformed_arguments", stored["raw_arguments"])

    def test_a_background_job_started_in_a_turn_is_watched_for_its_conversation(self):
        from app.services import job_watch
        from app.services.action_gateway import ActionDefinition

        bot = self.storage.get_bots()[0]
        self.storage.add_message({"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "start the copy"})
        gateway, _ = self._gateway("allow")

        async def terminal(call):
            return {"computer_id": "computer-x", "exit_code": 0, "background": True, "job_id": "job-abc", "pid": 77,
                    "log": "/home/pwuser/.cubicle-jobs/job-abc.log", "exit_file": "/home/pwuser/.cubicle-jobs/job-abc.exit", "stdout": "", "stderr": ""}

        gateway.register_action(ActionDefinition(name="computer.terminal_execute", tool="computer", action="terminal_execute", intent="run", risk="external", requires_approval=True), terminal)
        stream = _scripted_stream({}, [
            [{"type": "tool_calls", "calls": [{"id": "c1", "name": "computer_terminal_execute", "arguments": '{"command": "rsync -a /a /b", "background": true}'}]},
             {"type": "turn.completed", "ok": True}],
            [{"type": "content.delta", "delta": "Started."}, {"type": "turn.completed", "ok": True}],
        ])
        with mock.patch.object(job_watch.settings, "DATA_DIR", Path(self.temp_dir.name)):
            _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)
            completed = next(e for e in events if e["type"] == "tool.completed")
            self.assertIn("You will get a message", json.dumps(completed["result"]))
            watched = job_watch.job_watcher.pending()
        self.assertEqual([(w["job_id"], w["thread_id"], w["command"], w["computer_id"]) for w in watched], [("job-abc", bot["id"], "rsync -a /a /b", "computer-x")])

    def test_after_a_failed_call_the_rest_of_the_round_that_changes_things_is_not_run(self):
        from app.services.action_gateway import ActionDefinition

        bot = self.storage.get_bots()[0]
        self.storage.add_message({"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "deploy it"})
        gateway, _ = self._gateway("allow")
        ran = []

        async def terminal(call):
            command = call.arguments.get("command")
            ran.append(command)
            return {"computer_id": "computer-x", "exit_code": 1 if command.startswith("scp") else 0, "stdout": "", "stderr": "no such file"}

        gateway.register_action(ActionDefinition(name="computer.terminal_execute", tool="computer", action="terminal_execute", intent="run", risk="external", requires_approval=True), terminal)
        recorder = {}
        stream = _scripted_stream(recorder, [
            # The script's write fails (its arguments are bad): the run and the check after it are not run; a read still is.
            [{"type": "tool_calls", "calls": [
                {"id": "c1", "name": "write_file", "arguments": '{"content": "echo hi"}'},
                {"id": "c2", "name": "computer_terminal_execute", "arguments": '{"command": "sleep 300; sh /workspace/run.sh"}'},
                {"id": "c3", "name": "shared_folder_list", "arguments": "{}"},
                {"id": "c4", "name": "computer_terminal_execute", "arguments": '{"command": "cat /workspace/out.log"}'},
            ]}, {"type": "turn.completed", "ok": True}],
            # A command that exits non-zero stops the ones after it too.
            [{"type": "tool_calls", "calls": [
                {"id": "c5", "name": "computer_terminal_execute", "arguments": '{"command": "scp run.sh host:"}'},
                {"id": "c6", "name": "computer_terminal_execute", "arguments": '{"command": "ssh host sh run.sh"}'},
            ]}, {"type": "turn.completed", "ok": True}],
            [{"type": "content.delta", "delta": "The write failed; fixing it."}, {"type": "turn.completed", "ok": True}],
        ])

        _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)

        self.assertEqual(ran, ["scp run.sh host:"])
        skipped = [e["error"] for e in events if e["type"] == "tool.failed" and "Not run:" in e.get("error", "")]
        self.assertEqual(len(skipped), 3)
        self.assertIn("write_file earlier in this round failed", skipped[0])
        self.assertIn("computer_terminal_execute earlier in this round failed", skipped[2])
        records = {r["id"]: r for r in self.storage.get_messages(bot["id"])[-1]["raw_payload"]["tool_calls"]}
        self.assertEqual([records[c]["status"] for c in ("c2", "c4", "c6")], ["skipped"] * 3)
        self.assertNotEqual(records["c3"]["status"], "skipped")  # a read still runs
        self.assertIn("Not run", recorder["rounds"][1]["messages"][-1]["content"])

    def test_a_text_reply_cut_at_the_output_limit_says_so(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "essay"}
        )
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [[{"type": "content.delta", "delta": "Once upon a"}, {"type": "truncated", "reason": "length"}, {"type": "turn.completed", "ok": True}]],
        )
        _, events = self._run_turn(bot["id"], stream=stream)
        text = "".join(e.get("delta", "") for e in events if e["type"] == "content.delta")
        self.assertTrue(text.startswith("Once upon a"))
        self.assertIn("cut off at the model's output limit", text)
        self.assertIn("cut off", self.storage.get_messages(bot["id"])[-1]["text"])

    def test_the_bot_can_write_its_notes_during_a_turn(self):
        from app.services.bot_memory import register_memory_actions

        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "remember the repo"}
        )
        gateway, _ = self._gateway("allow")
        register_memory_actions(gateway)
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                [{"type": "tool_calls", "calls": [{"id": "n1", "name": "memory_write", "arguments": "{\"text\": \"Repo: ~/proj\"}"}]},
                 {"type": "turn.completed", "ok": True}],
                [{"type": "content.delta", "delta": "Noted the repo."}, {"type": "turn.completed", "ok": True}],
            ],
        )
        with mock.patch("app.services.storage_service.storage_service", self.storage):
            _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)
        self.assertEqual(next(b for b in self.storage.get_bots() if b["id"] == bot["id"])["memory"], "Repo: ~/proj")
        # No approval was needed, and the result echoed the notes.
        self.assertNotIn("approval.requested", [e["type"] for e in events])
        self.assertIn("Repo: ~/proj", recorder["rounds"][1]["messages"][-1]["content"])
        self.assertIn("Your notes", recorder["rounds"][0]["system_prompt"])

    def test_secret_values_are_redacted_from_tool_results(self):
        from app.services.secrets_service import Redactor

        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "read it"}
        )
        gateway, _ = self._gateway("allow")  # hello.txt contains "hello"
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                [{"type": "tool_calls", "calls": [{"id": "r1", "name": "shared_folder_read", "arguments": "{\"path\": \"hello.txt\"}"}]},
                 {"type": "turn.completed", "ok": True}],
                [{"type": "content.delta", "delta": "Read it."}, {"type": "turn.completed", "ok": True}],
            ],
        )
        patches = self._patches(recorder, stream=stream, gateway=gateway)
        patches.append(mock.patch.object(chat_router, "redactor_for", lambda thread_id: Redactor({"MY_KEY": "hello"})))
        patches.append(mock.patch.object(chat_router, "names_for", lambda thread_id: ["MY_KEY"]))
        for p in patches:
            p.start()
        try:
            _, events = asyncio.run(_start_and_stream(bot["id"]))
        finally:
            for p in reversed(patches):
                p.stop()
        tool_reply = recorder["rounds"][1]["messages"][-1]["content"]
        self.assertIn("[secret MY_KEY]", tool_reply)
        self.assertNotIn("hello", tool_reply)
        completed = next(e for e in events if e["type"] == "tool.completed")
        self.assertNotIn("hello", json.dumps(completed))
        saved = self.storage.get_messages(bot["id"])[-1]
        self.assertNotIn("hello", saved["raw_payload"]["tool_calls"][0]["result"])
        # The names are only announced when the bot has a computer (the fake provider has none here).
        self.assertNotIn("MY_KEY", recorder["rounds"][0]["system_prompt"])

    def test_forced_final_round_answer_is_used_when_the_model_gives_one(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "loop"}
        )
        gateway, _ = self._gateway("allow")
        recorder = {}
        tool_round = [
            {"type": "tool_calls", "calls": [{"id": "c", "name": "shared_folder_list", "arguments": "{}"}]},
            {"type": "turn.completed", "ok": True},
        ]
        final_round = [{"type": "content.delta", "delta": "Here is what I found so far."}, {"type": "turn.completed", "ok": True}]
        with mock.patch.object(chat_router.settings, "LLM_MAX_TOOL_ROUNDS", 1):
            _, events = self._run_turn(bot["id"], stream=_scripted_stream(recorder, [tool_round, final_round]), gateway=gateway)

        self.assertEqual(len(recorder["rounds"]), 2)
        text = "".join(e.get("delta", "") for e in events if e["type"] == "content.delta")
        # The answer, then why the tools stopped: a reply ending mid-plan would otherwise look like giving up.
        note = "[Stopped after 1 tool rounds: the tool budget for this turn ran out.]"
        self.assertEqual(text, f"Here is what I found so far.\n\n{note}")
        self.assertEqual(self.storage.get_messages(bot["id"])[-1]["text"], f"Here is what I found so far.\n\n{note}")

    def test_a_call_written_in_the_final_round_is_dropped_from_the_reply(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "loop"}
        )
        gateway, _ = self._gateway("allow")
        recorder = {}
        same_call = [
            {"type": "tool_calls", "calls": [{"id": "c", "name": "shared_folder_list", "arguments": "{\"path\": \".\"}"}]},
            {"type": "turn.completed", "ok": True},
        ]
        # Told not to call tools, the model writes the call again as text (two blocks, the last unfinished).
        block = "<tool_call>\n<function=shared_folder_list>\n<parameter=path>\n.\n</parameter>\n</function>\n</tool_call>"
        final_round = [
            {"type": "content.delta", "delta": "The listing is in. Let me look once more:\n\n"},
            {"type": "content.delta", "delta": f"{block}\n\n<tool_call>\n<function=shared_folder_list>"},
            {"type": "turn.completed", "ok": True},
        ]
        patches = [
            mock.patch.object(chat_router.settings, "LLM_MAX_TOOL_ROUNDS", 50),
            mock.patch.object(chat_router.settings, "LLM_STALLED_ROUNDS", 2),
        ]
        for p in patches:
            p.start()
        try:
            _, events = self._run_turn(
                bot["id"], stream=_scripted_stream(recorder, [same_call, same_call, same_call, final_round]), gateway=gateway
            )
        finally:
            for p in reversed(patches):
                p.stop()

        self.assertIsNone(recorder["rounds"][3]["tools"])
        self.assertEqual([e["type"] for e in events].count("tool.started"), 3)  # nothing ran from the text
        expected = "The listing is in. Let me look once more:\n\n[Stopped: the last tool rounds only repeated earlier calls with the same results.]"
        saved = self.storage.get_messages(bot["id"])[-1]
        self.assertEqual(saved["text"], expected)
        self.assertNotIn("<function=", json.dumps(saved["raw_payload"]))
        # The chat had already shown the block: it is told to show the stored text instead.
        replaced = [e for e in events if e["type"] == "content.replace"]
        self.assertEqual([e["text"] for e in replaced], [expected])

    def test_helpers_run_side_by_side_and_report_back(self):
        bots = self.storage.get_bots()
        bots[0] = {**bots[0], "trusted_tools": ["shared_folder_list"]}  # a read the user trusts: helpers may use it
        self.storage.save_bots(bots)
        bot = bots[0]
        self.storage.add_message({"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "look around"})
        gateway, _ = self._gateway("allow")
        parent_rounds, helper_requests = [], []
        in_flight = {"now": 0, "most": 0}
        both_started = asyncio.Event()

        async def stream(model, messages, system_prompt="", config=None, tools=None, one_shot=False):
            if not system_prompt.startswith("You are a read-only helper"):
                parent_rounds.append({"messages": [dict(m) for m in messages], "tools": tools})
                if len(parent_rounds) == 1:
                    yield {"type": "tool_calls", "calls": [
                        {"id": "h1", "name": "subagent_run", "arguments": json.dumps({"task": "List the shared folder."})},
                        {"id": "h2", "name": "subagent_run", "arguments": json.dumps({"task": "Check it once more.", "context": "hello.txt is there"})},
                    ]}
                else:
                    yield {"type": "content.delta", "delta": "Both helpers found hello.txt."}
                yield {"type": "turn.completed", "ok": True}
                return
            helper_requests.append({"messages": [dict(m) for m in messages], "tools": [t["function"]["name"] for t in tools or []]})
            if len(messages) == 1:
                # Each helper's first request waits until the other has started: they run side by side.
                in_flight["now"] += 1
                in_flight["most"] = max(in_flight["most"], in_flight["now"])
                if in_flight["now"] >= 2:
                    both_started.set()
                await asyncio.wait_for(both_started.wait(), 5)
                in_flight["now"] -= 1
                yield {"type": "tool_calls", "calls": [{"id": f"x{len(helper_requests)}", "name": "shared_folder_list", "arguments": "{}"}]}
            else:
                yield {"type": "content.delta", "delta": "The folder holds hello.txt."}
            yield {"type": "turn.completed", "ok": True}

        _, events = self._run_turn(bot["id"], stream=stream, gateway=gateway)

        self.assertEqual(in_flight["most"], 2)
        self.assertEqual(len(helper_requests), 4)
        self.assertIn("shared_folder_list", helper_requests[0]["tools"])
        self.assertNotIn("subagent_run", helper_requests[0]["tools"])
        self.assertNotIn("shared_folder_write", helper_requests[0]["tools"])
        # The bot gets each helper's report as the call's result, in call order.
        replies = [m for m in parent_rounds[1]["messages"] if m.get("role") == "tool"]
        self.assertEqual([m["tool_call_id"] for m in replies], ["h1", "h2"])
        self.assertTrue(all("The folder holds hello.txt." in m["content"] for m in replies))
        # The helpers' own calls show as steps inside their subagent_run step, not as the bot's calls.
        steps = [e for e in events if e["type"] == "subagent.step"]
        self.assertEqual(sorted(e["requestId"] for e in steps), ["h1", "h2"])
        self.assertEqual({e["step"]["name"] for e in steps}, {"shared_folder_list"})
        self.assertFalse([e for e in events if e["type"] == "tool.started" and e.get("callName") == "shared_folder_list"])
        saved = self.storage.get_messages(bot["id"])[-1]
        records = saved["raw_payload"]["tool_calls"]
        self.assertEqual([(r["name"], r["status"]) for r in records], [("subagent_run", "completed"), ("subagent_run", "completed")])
        self.assertEqual(records[0]["steps"][0]["name"], "shared_folder_list")
        self.assertEqual(saved["text"], "Both helpers found hello.txt.")

    def test_muapi_provider_gets_no_tools(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "hi"}
        )
        muapi = LLMConfig(provider="muapi", api_key="k", base_url="https://api.muapi.ai/api/v1", reasoning_effort="", default_model="grok-4-5")
        recorder, _ = self._run_turn(bot["id"], config=muapi)
        self.assertIsNone(recorder["tools"])
        self.assertNotIn("## Tools", recorder["system_prompt"])

    def test_turn_runs_without_a_subscriber_and_can_be_replayed_by_a_late_one(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "hi"}
        )
        recorder = {}
        manager = TurnManager()
        patches = self._patches(recorder, manager=manager)
        for p in patches:
            p.start()
        try:
            async def scenario():
                started = await chat_router.start_turn(bot["id"], chat_router.StartTurnRequest())
                turn_id = started["turn"]["turn_id"]
                # Nobody is listening; the turn still runs to completion.
                await asyncio.wait_for(manager.get(turn_id).task, 2)
                status = await chat_router.turn_status(bot["id"])
                self.assertEqual(status["turn"]["status"], "completed")
                # A browser arriving afterwards (reload, other machine) replays everything.
                response = await chat_router.stream_turn(bot["id"], _fake_request(), turn=None, after=0)
                events = await _collect_sse(response)
                self.assertEqual(events[0]["type"], "turn.started")
                self.assertEqual(events[-1]["type"], "turn.completed")
                self.assertEqual("".join(e.get("delta", "") for e in events if e["type"] == "content.delta"), "Hello there")
                # Resuming from Last-Event-ID skips what was already seen.
                response = await chat_router.stream_turn(bot["id"], _fake_request(last_event_id=events[-2]["seq"]), turn=None, after=0)
                tail = await _collect_sse(response)
                self.assertEqual([e["type"] for e in tail], ["turn.completed"])
                # Starting again while one is running is refused with the running turn.
                gate = asyncio.Event()

                async def slow_stream(model, messages, system_prompt="", config=None, tools=None):
                    await gate.wait()
                    yield {"type": "content.delta", "delta": "late"}
                    yield {"type": "turn.completed", "ok": True}

                with mock.patch.object(chat_router.llm_service, "stream_chat_completion", slow_stream):
                    first = await chat_router.start_turn(bot["id"], chat_router.StartTurnRequest())
                    await asyncio.sleep(0.01)
                    second = await chat_router.start_turn(bot["id"], chat_router.StartTurnRequest())
                    self.assertEqual(second.status_code, 409)
                    self.assertEqual(json.loads(second.body)["turn"]["turn_id"], first["turn"]["turn_id"])
                    self.assertEqual((await chat_router.list_turns())["turns"][0]["turn_id"], first["turn"]["turn_id"])
                    gate.set()
                    await asyncio.wait_for(manager.get(first["turn"]["turn_id"]).task, 2)

            asyncio.run(scenario())
        finally:
            for p in reversed(patches):
                p.stop()

        saved = self.storage.get_messages(bot["id"])
        # The seeded bot starts with a greeting; both turns were persisted after it.
        self.assertEqual([m["text"] for m in saved if m["sender"] == "bot"][-2:], ["Hello there", "late"])

    def test_stop_keeps_what_the_turn_produced(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "hi"}
        )
        manager = TurnManager()
        gate = asyncio.Event()

        async def slow_stream(model, messages, system_prompt="", config=None, tools=None):
            yield {"type": "reasoning.delta", "delta": "Thinking."}
            yield {"type": "content.delta", "delta": "Half an "}
            yield {"type": "content.delta", "delta": "answer"}
            await gate.wait()  # never set: the user presses stop here
            yield {"type": "turn.completed", "ok": True}

        patches = self._patches({}, stream=slow_stream, manager=manager)
        for p in patches:
            p.start()
        try:
            async def scenario():
                started = await chat_router.start_turn(bot["id"], chat_router.StartTurnRequest())
                turn_id = started["turn"]["turn_id"]
                await asyncio.sleep(0.05)
                await chat_router.cancel_turn(bot["id"])
                task = manager.get(turn_id).task
                try:
                    await asyncio.wait_for(task, 2)
                except asyncio.CancelledError:
                    pass
                status = await chat_router.turn_status(bot["id"])
                self.assertEqual(status["turn"]["status"], "cancelled")
                events = manager.get(turn_id).events
                self.assertEqual([e["type"] for e in events if e["type"] == "turn.cancelled"], ["turn.cancelled"])
                self.assertEqual(events[-1]["botMsgId"], events[0]["botMsgId"])
                self.assertEqual(events[-2], {**events[-2], "type": "content.delta", "delta": "\n\n[Stopped by you.]"})

            asyncio.run(scenario())
        finally:
            for p in reversed(patches):
                p.stop()

        saved = self.storage.get_messages(bot["id"])[-1]
        self.assertEqual(saved["sender"], "bot")
        self.assertEqual(saved["text"], "Half an answer\n\n[Stopped by you.]")
        self.assertEqual(saved["raw_payload"]["reasoning"], "Thinking.")

    def test_stop_while_a_call_waits_for_approval_records_it_as_cancelled(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "what is in the workspace?"}
        )
        gateway, broker = self._gateway("allow")

        async def wait_forever(request_id):
            await asyncio.Event().wait()

        broker.wait = wait_forever  # the approval card stays open until the user stops the turn
        manager = TurnManager()
        stream = _scripted_stream(
            {},
            [[
                {"type": "content.delta", "delta": "Let me look."},
                {"type": "tool_calls", "calls": [{"id": "call_1", "name": "shared_folder_list", "arguments": "{}"}]},
                {"type": "turn.completed", "ok": True},
            ]],
        )
        patches = self._patches({}, stream=stream, gateway=gateway, manager=manager)
        for p in patches:
            p.start()
        try:
            async def scenario():
                started = await chat_router.start_turn(bot["id"], chat_router.StartTurnRequest())
                turn_id = started["turn"]["turn_id"]
                for _ in range(50):
                    await asyncio.sleep(0.01)
                    if manager.get(turn_id).pending_approval:
                        break
                self.assertIsNotNone(manager.get(turn_id).pending_approval)
                await chat_router.cancel_turn(bot["id"])
                try:
                    await asyncio.wait_for(manager.get(turn_id).task, 2)
                except asyncio.CancelledError:
                    pass
                self.assertEqual(manager.get(turn_id).status, "cancelled")
                self.assertIsNone(manager.get(turn_id).pending_approval)

            asyncio.run(scenario())
        finally:
            for p in reversed(patches):
                p.stop()

        saved = self.storage.get_messages(bot["id"])[-1]
        self.assertEqual(saved["text"], "Let me look.\n\n[Stopped by you.]")
        record = saved["raw_payload"]["tool_calls"][0]
        self.assertEqual((record["name"], record["status"]), ("shared_folder_list", "cancelled"))
        self.assertIn("Stopped by the user", record["error"])
        # The next turn replays a reply for the call, so the transcript stays valid.
        replay = build_history_messages(self.storage.get_messages(bot["id"]), replay_tools=True)
        self.assertEqual([m["role"] for m in replay[-3:]], ["assistant", "tool", "assistant"])
        self.assertEqual(replay[-2]["tool_call_id"], "call_1")
        self.assertIn("did not complete", replay[-2]["content"])

    def test_the_reply_records_how_fast_the_model_went(self):
        """Tokens per second over the streamed rounds, and the first round's wait for its first token."""
        bot = self.storage.get_bots()[0]
        self.storage.add_message({"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "hi"})
        recorder = {}

        async def stream(model, messages, system_prompt="", config=None, tools=None, one_shot=False):
            recorder.setdefault("rounds", []).append(model)
            await asyncio.sleep(0.15)  # reading the prompt
            yield {"type": "reasoning.delta", "delta": "Thinking."}
            await asyncio.sleep(0.2)  # generating
            yield {"type": "content.delta", "delta": "Hello."}
            yield {"type": "usage", "prompt_tokens": 1200, "completion_tokens": 40, "cached_tokens": 1000}
            yield {"type": "turn.completed", "ok": True}

        patches = self._patches(recorder, stream=stream)
        for p in patches:
            p.start()
        try:
            asyncio.run(_start_and_stream(bot["id"]))
            usage = [m for m in self.storage.get_messages(bot["id"]) if m["sender"] == "bot"][-1]["raw_payload"]["usage"]
            self.assertEqual((usage["timed_completion_tokens"], usage["first_prompt_tokens"], usage["first_cached_tokens"]), (40, 1200, 1000))
            self.assertGreaterEqual(usage["first_token_ms"], 120)
            self.assertLess(usage["first_token_ms"], 2000)
            self.assertGreaterEqual(usage["generation_ms"], 170)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_tool_results_persist_and_replay_on_the_next_turn(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message({"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "what is in the workspace?"})
        workspace_root = Path(self.temp_dir.name) / "workspace"
        workspace_root.mkdir(exist_ok=True)
        (workspace_root / "notes.txt").write_text("hi", encoding="utf-8")
        gateway = ActionGateway(workspace=WorkspaceService(workspace_root), approvals=DecidingApprovalBroker("allow"), audit=self.storage)
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                [{"type": "tool_calls", "calls": [{"id": "c1", "name": "shared_folder_list", "arguments": "{\"path\": \".\"}"}]},
                 {"type": "usage", "prompt_tokens": 300, "completion_tokens": 20},
                 {"type": "turn.completed", "ok": True}],
                [{"type": "content.delta", "delta": "There is notes.txt."},
                 {"type": "usage", "prompt_tokens": 420, "completion_tokens": 9},
                 {"type": "turn.completed", "ok": True}],
                [{"type": "content.delta", "delta": "Still just notes.txt."},
                 {"type": "usage", "prompt_tokens": 500, "completion_tokens": 8},
                 {"type": "turn.completed", "ok": True}],
            ],
        )
        patches = self._patches(recorder, stream=stream, gateway=gateway)
        for p in patches:
            p.start()
        try:
            _, events = asyncio.run(_start_and_stream(bot["id"]))
            usage_events = [e["usage"] for e in events if e["type"] == "turn.usage"]
            self.assertEqual([u["rounds"] for u in usage_events], [1, 2])
            last = usage_events[-1]
            self.assertEqual({k: last[k] for k in ("prompt_tokens", "completion_tokens", "last_completion_tokens", "rounds", "context_window")},
                             {"prompt_tokens": 420, "completion_tokens": 29, "last_completion_tokens": 9, "rounds": 2, "context_window": 32000})
            # The tool-call round streamed nothing, so it is not timed: the first timed round is the second.
            self.assertEqual(last["first_prompt_tokens"], 420)

            saved = [m for m in self.storage.get_messages(bot["id"]) if m["sender"] == "bot"][-1]
            record = saved["raw_payload"]["tool_calls"][0]
            self.assertEqual(record["raw_arguments"], "{\"path\": \".\"}")
            self.assertIn("notes.txt", record["result"])
            self.assertEqual(saved["raw_payload"]["usage"]["prompt_tokens"], 420)

            # Next turn: the model is shown the earlier call and its result.
            self.storage.add_message({"id": "m2", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "anything new?"})
            asyncio.run(_start_and_stream(bot["id"]))
            replayed = recorder["rounds"][-1]["messages"]
            # The seeded bot opens with a greeting; look at the tail.
            tail = replayed[-5:]
            self.assertEqual([m["role"] for m in tail], ["user", "assistant", "tool", "assistant", "user"])
            self.assertEqual(tail[1]["tool_calls"], [{"id": "c1", "name": "shared_folder_list", "arguments": "{\"path\": \".\"}"}])
            self.assertEqual(tail[2]["tool_call_id"], "c1")
            self.assertIn("notes.txt", tail[2]["content"])
            self.assertEqual(tail[3]["content"], "There is notes.txt.")
        finally:
            for p in reversed(patches):
                p.stop()

    def test_a_turn_that_outgrows_the_window_is_compacted_between_tool_rounds(self):
        from app.config import settings
        from app.services.context_builder import SUMMARY_LEAD
        from app.services.context_compactor import SUMMARY_INSTRUCTION

        bot = self.storage.get_bots()[0]
        thread = bot["id"]
        for message in [
            {"id": "u1", "thread_id": thread, "bot_id": thread, "sender": "user", "text": "first"},
            {"id": "b1", "thread_id": thread, "bot_id": thread, "sender": "bot", "text": "A", "raw_payload": {"usage": {"prompt_tokens": 1000}}},
            {"id": "u2", "thread_id": thread, "bot_id": thread, "sender": "user", "text": "second"},
            {"id": "b2", "thread_id": thread, "bot_id": thread, "sender": "bot", "text": "B", "raw_payload": {"usage": {"prompt_tokens": 2000}}},
            {"id": "u3", "thread_id": thread, "bot_id": thread, "sender": "user", "text": "third: list the workspace"},
        ]:
            self.storage.add_message(message)
        gateway, _ = self._gateway("allow")
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                # Round 1 calls a tool and reports a prompt past 70% of the 32k window.
                [{"type": "tool_calls", "calls": [{"id": "c1", "name": "shared_folder_list", "arguments": "{\"path\": \".\"}"}]},
                 {"type": "usage", "prompt_tokens": 30_000, "completion_tokens": 20},
                 {"type": "turn.completed", "ok": True}],
                # The summary request.
                [{"type": "content.delta", "delta": "SUMMARY OF THE OLD TURNS"},
                 {"type": "usage", "prompt_tokens": 2_500, "completion_tokens": 30},
                 {"type": "turn.completed", "ok": True}],
                # Round 2 answers on the rebuilt context.
                [{"type": "content.delta", "delta": "Done."},
                 {"type": "usage", "prompt_tokens": 900, "completion_tokens": 5},
                 {"type": "turn.completed", "ok": True}],
            ],
        )
        patches = self._patches(recorder, stream=stream, gateway=gateway)
        patches.append(mock.patch.object(settings, "CONTEXT_KEEP_RECENT_TOKENS", 10))
        for p in patches:
            p.start()
        try:
            _, events = asyncio.run(_start_and_stream(thread))
        finally:
            for p in reversed(patches):
                p.stop()

        kinds = [e["type"] for e in events]
        self.assertIn("context.compacting", kinds)
        self.assertIn("context.compacted", kinds)
        self.assertEqual(events[-1]["type"], "turn.completed")

        rounds = recorder["rounds"]
        self.assertEqual(len(rounds), 3)
        # The summary request: the old turns, then the instruction, no tools.
        summary_request = rounds[1]
        self.assertIsNone(summary_request["tools"])
        # The bot's stored greeting precedes the first user turn, so the old part is greeting, first, A.
        self.assertEqual([m["content"] for m in summary_request["messages"]][-3:-1], ["first", "A"])
        self.assertEqual(summary_request["messages"][-1]["content"], SUMMARY_INSTRUCTION)
        # Round 2: summary, the kept turns, then this turn's own tool round verbatim.
        second = rounds[2]["messages"]
        self.assertTrue(second[0]["content"].startswith(SUMMARY_LEAD))
        self.assertIn("SUMMARY OF THE OLD TURNS", second[0]["content"])
        self.assertEqual([m["content"] for m in second[2:5]], ["second", "B", "third: list the workspace"])
        self.assertEqual(second[-2]["tool_calls"][0]["id"], "c1")
        self.assertEqual(second[-1]["role"], "tool")
        self.assertEqual(second[-1]["tool_call_id"], "c1")

        stored = self.storage.get_messages(thread)
        compaction = [m for m in stored if m.get("item_type") == "compaction"]
        self.assertEqual(len(compaction), 1)
        self.assertEqual(compaction[0]["raw_payload"]["reason"], "auto")
        self.assertEqual(compaction[0]["raw_payload"]["covers_through"], "b1")
        self.assertEqual(stored[-1]["sender"], "bot")
        self.assertEqual(stored[-1]["text"], "Done.")

    def test_a_failed_mid_turn_compaction_lets_the_turn_continue(self):
        bot = self.storage.get_bots()[0]
        thread = bot["id"]
        for message in [
            {"id": "u1", "thread_id": thread, "bot_id": thread, "sender": "user", "text": "first"},
            {"id": "b1", "thread_id": thread, "bot_id": thread, "sender": "bot", "text": "A", "raw_payload": {"usage": {"prompt_tokens": 1000}}},
            {"id": "u2", "thread_id": thread, "bot_id": thread, "sender": "user", "text": "second"},
        ]:
            self.storage.add_message(message)
        gateway, _ = self._gateway("allow")
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                [{"type": "tool_calls", "calls": [{"id": "c1", "name": "shared_folder_list", "arguments": "{\"path\": \".\"}"}]},
                 {"type": "usage", "prompt_tokens": 30_000, "completion_tokens": 20},
                 {"type": "turn.completed", "ok": True}],
                [{"type": "turn.completed", "ok": False, "error": "summary model down"}],
                [{"type": "content.delta", "delta": "Carried on."},
                 {"type": "usage", "prompt_tokens": 31_000, "completion_tokens": 5},
                 {"type": "turn.completed", "ok": True}],
            ],
        )
        patches = self._patches(recorder, stream=stream, gateway=gateway)
        patches.append(mock.patch.object(chat_router.settings, "CONTEXT_KEEP_RECENT_TOKENS", 10))
        for p in patches:
            p.start()
        try:
            _, events = asyncio.run(_start_and_stream(thread))
        finally:
            for p in reversed(patches):
                p.stop()
        kinds = [e["type"] for e in events]
        self.assertIn("context.compaction_failed", kinds)
        self.assertNotIn("context.compacted", kinds)
        self.assertEqual((events[-1]["type"], events[-1]["ok"]), ("turn.completed", True))
        # Round 2 still carried the full history and the tool round.
        second = recorder["rounds"][2]["messages"]
        self.assertEqual([m["content"] for m in second[1:4]], ["first", "A", "second"])
        self.assertEqual(second[-1]["tool_call_id"], "c1")
        self.assertFalse(any(m.get("item_type") == "compaction" for m in self.storage.get_messages(thread)))

    def test_streaming_reports_no_turn_for_an_idle_bot_and_404_for_a_stranger(self):
        bot = self.storage.get_bots()[0]
        with mock.patch.object(chat_router, "turn_manager", TurnManager()), mock.patch.object(storage_module, "storage_service", self.storage):
            response = asyncio.run(chat_router.stream_turn(bot["id"], _fake_request(), turn=None, after=0))
            events = asyncio.run(_collect_sse(response))
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(chat_router.stream_turn("nope", _fake_request(), turn=None, after=0))
        self.assertEqual(events, [{"type": "turn.none"}])
        self.assertEqual(ctx.exception.status_code, 404)

    def test_pending_approval_is_visible_in_turn_status(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {"id": "m1", "thread_id": bot["id"], "bot_id": bot["id"], "sender": "user", "text": "write"}
        )

        class HoldingBroker(DecidingApprovalBroker):
            def __init__(self):
                super().__init__("allow")
                self.release = asyncio.Event()

            async def wait(self, request_id):
                await self.release.wait()
                return "allow"

        workspace_root = Path(self.temp_dir.name) / "workspace"
        workspace_root.mkdir(exist_ok=True)
        broker = HoldingBroker()
        gateway = ActionGateway(workspace=WorkspaceService(workspace_root), approvals=broker, audit=self.storage)
        recorder = {}
        stream = _scripted_stream(
            recorder,
            [
                [{"type": "tool_calls", "calls": [{"id": "c1", "name": "shared_folder_write", "arguments": "{\"path\": \"a.txt\", \"content\": \"x\"}"}]},
                 {"type": "turn.completed", "ok": True}],
                [{"type": "content.delta", "delta": "Written."}, {"type": "turn.completed", "ok": True}],
            ],
        )
        manager = TurnManager()
        patches = self._patches(recorder, stream=stream, gateway=gateway, manager=manager)
        for p in patches:
            p.start()
        try:
            async def scenario():
                started = await chat_router.start_turn(bot["id"], chat_router.StartTurnRequest())
                await asyncio.sleep(0.05)
                status = (await chat_router.turn_status(bot["id"]))["turn"]
                self.assertEqual(status["status"], "running")
                self.assertEqual(status["pending_approval"]["call_name"], "shared_folder_write")
                self.assertIn("a.txt", status["pending_approval"]["summary"])
                overview = (await chat_router.list_turns())["turns"]
                self.assertEqual(overview[0]["pending_approval"]["request_id"], status["pending_approval"]["request_id"])
                broker.release.set()
                await asyncio.wait_for(manager.get(started["turn"]["turn_id"]).task, 2)
                self.assertIsNone((await chat_router.turn_status(bot["id"]))["turn"]["pending_approval"])

            asyncio.run(scenario())
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertTrue((workspace_root / "a.txt").exists())

    def test_rejected_tool_command_is_reported_and_added_to_the_prompt(self):
        bot = self.storage.get_bots()[0]
        self.storage.add_message(
            {
                "id": "m1",
                "thread_id": bot["id"],
                "bot_id": bot["id"],
                "sender": "user",
                "text": "/shared burn everything",
            }
        )

        recorder, events = self._run_turn(bot["id"])

        failed = [e for e in events if e["type"] == "tool.failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["tool"], "workspace")
        self.assertIn("rejected before execution", recorder["system_prompt"])
        self.assertEqual(events[-1]["type"], "turn.completed")


if __name__ == "__main__":
    unittest.main()
