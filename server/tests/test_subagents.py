import asyncio
import json
import unittest

from app.services import subagents
from app.services.llm_tools import ToolSpec, available_tools


class ReadOnlyCommandTests(unittest.TestCase):
    def test_reading_commands_run(self):
        for command in [
            "grep -n 'writeFlash' renderer/app.js | head -40",
            "cd /workspace/scaffold && ls -la",
            "sed -n '120,180p' renderer/app.js",
            "find . -name '*.js' 2>/dev/null | wc -l",
            "git log --oneline -5 && git status -sb",
            "strings -n 8 HIDUsb.dll | grep -i report",
            "cat notes.md 2>&1 | head",
            "readelf -h firmware.elf; xxd -l 64 firmware.bin",
            "for f in *.json; do jq '.name' \"$f\"; done",
            "unzip -l bundle.zip",
            "tar -tf archive.tar",
            "git branch -a",
            "ls $(dirname /workspace/a/b.txt)",
            "pdftotext manual.pdf - | head -50",
            "grep -c x a.txt > /dev/null && echo yes",
        ]:
            with self.subTest(command=command):
                self.assertIsNone(subagents.command_refusal(command))

    def test_anything_that_writes_or_runs_code_is_refused(self):
        for command in [
            "cat a > b",
            "echo hi >> notes.md",
            "grep x a.txt>out.txt",
            "ls 2> errors.log",
            "sed -i 's/a/b/' app.js",
            "sed -n 's/a/b/w out.txt' app.js",
            "python3 parse.py",
            "rm -rf build",
            "find . -name '*.o' -delete",
            "find . -exec rm {} \\;",
            "git commit -m wip",
            "git checkout main",
            "git branch topic",
            "cat a | tee b",
            "ls $(rm x)",
            "echo \"$(touch y)\"",
            "echo `cp a b`",
            "sort -o out.txt in.txt",
            "xxd -r dump.hex out.bin",
            "unzip bundle.zip",
            "tar xf archive.tar",
            "curl https://example.com",
            "cat <<EOF\nx\nEOF",
            "diff a b >(cat)",
            "PATH=/tmp ls",
            "node -e 'require(\"fs\").writeFileSync(\"x\",\"y\")'",
            "",
        ]:
            with self.subTest(command=command):
                self.assertIsNotNone(subagents.command_refusal(command))


class ChildToolTests(unittest.TestCase):
    def test_helpers_get_readers_only(self):
        specs = available_tools(computer=True, web="exa", orchestrator=True, subagents=True)
        app_read = ToolSpec(name="rea_search_instructions", description="", parameters={}, group="connector", needs_approval=False,
                            connector={"toolkit": "mcp:x", "read_only": False})
        app_marked = ToolSpec(name="rea_decompile", description="", parameters={}, group="connector", needs_approval=False,
                              connector={"toolkit": "mcp:x", "read_only": True})
        app_write = ToolSpec(name="rea_rename_function", description="", parameters={}, group="connector", needs_approval=True,
                             connector={"toolkit": "mcp:x", "read_only": False})
        trusted_read = ToolSpec(name="shared_folder_read", description="", parameters={}, group="workspace", needs_approval=False, trusted=True)
        names = {spec.name for spec in subagents.child_specs(specs + [app_read, app_marked, app_write, trusted_read])}

        for name in ("read_file", "list_files", "view_image", "web_fetch", "computer_terminal_execute", "rea_search_instructions", "rea_decompile", "shared_folder_read"):
            self.assertIn(name, names)
        for name in ("write_file", "edit_file", "computer_install_packages", "computer_send_input", "ask_user", "bots_send", "bots_reply",
                     "memory_write", "todo_add", "schedule_create", "subagent_run", "rea_rename_function", "computer_request_takeover"):
            self.assertNotIn(name, names)

    def test_the_helper_prompt_is_fixed_for_a_bot(self):
        specs = subagents.child_specs(available_tools(computer=True, subagents=True))
        first = subagents.child_system_prompt("SW Analyst", specs)
        self.assertEqual(first, subagents.child_system_prompt("SW Analyst", specs))
        self.assertIn("sed -n", first)
        self.assertNotIn("python,", first.split("Only read-only programs run:")[1].split(".")[0])


def _helper_stream(script):
    """Each request takes the next scripted list of events; requests are recorded."""
    seen = []

    async def stream(model, messages, system_prompt="", config=None, tools=None, one_shot=False):
        seen.append({"messages": [dict(m) for m in messages], "system_prompt": system_prompt, "tools": tools})
        for event in script[min(len(seen) - 1, len(script) - 1)]:
            yield event

    return stream, seen


def _call(call_id, name, arguments):
    return {"type": "tool_calls", "calls": [{"id": call_id, "name": name, "arguments": json.dumps(arguments)}]}


class RunHelperTests(unittest.TestCase):
    def _run(self, script, execute, **kwargs):
        stream, seen = _helper_stream(script)
        specs = subagents.child_specs(available_tools(computer=True, subagents=True))
        steps = []
        report = asyncio.run(subagents.run_helper(
            "Find where writeFlash is called.", context="The app is in /workspace/app.", stream=stream, model="m", config=None,
            specs=specs, system_prompt="helper prompt", execute=execute, emit=steps.append, **kwargs,
        ))
        return report, seen, steps

    def test_a_helper_reads_refuses_a_write_and_reports(self):
        ran = []

        async def execute(name, arguments):
            ran.append((name, arguments))
            return {"status": "completed", "summary": arguments.get("command") or name, "text": '{"stdout": "app.js:88: writeFlash(0x0c)"}'}

        script = [
            [_call("c1", "computer_terminal_execute", {"command": "grep -rn writeFlash . > hits.txt"}), {"type": "turn.completed", "ok": True}],
            [_call("c2", "computer_terminal_execute", {"command": "grep -rn writeFlash ."}), {"type": "turn.completed", "ok": True}],
            [_call("c3", "write_file", {"path": "x", "content": "y"}), {"type": "turn.completed", "ok": True}],
            [{"type": "content.delta", "delta": "writeFlash is called at app.js:88."}, {"type": "turn.completed", "ok": True}],
        ]
        report, seen, steps = self._run(script, execute)

        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["answer"], "writeFlash is called at app.js:88.")
        self.assertEqual(ran, [("computer_terminal_execute", {"command": "grep -rn writeFlash ."})])  # only the read ran
        self.assertEqual([s["step"]["status"] for s in steps], ["refused", "completed", "failed"])
        self.assertIn("writes to a file", seen[1]["messages"][2]["content"])
        self.assertIn("not available to a helper", seen[3]["messages"][-1]["content"])
        # The helper's context is its own: the task and what the bot said it knows.
        self.assertEqual(seen[0]["messages"], [{"role": "user", "content": "Find where writeFlash is called.\n\nWhat the bot already knows:\nThe app is in /workspace/app."}])

    def test_a_helper_that_repeats_itself_is_asked_for_its_report(self):
        async def execute(name, arguments):
            return {"status": "completed", "summary": "ls", "text": '{"stdout": "a b"}'}

        same = [_call("c", "computer_terminal_execute", {"command": "ls"}), {"type": "turn.completed", "ok": True}]
        answer = [{"type": "content.delta", "delta": "Two files: a and b."}, {"type": "turn.completed", "ok": True}]
        report, seen, _ = self._run([same, same, same, answer], execute, stall_limit=2)

        self.assertEqual(report["status"], "stopped")
        self.assertEqual(report["answer"], "Two files: a and b.")
        # The report request keeps the system prompt and tools (the model server's cache);
        # the request not to call tools is the last message.
        self.assertIsNotNone(seen[-1]["tools"])
        self.assertEqual(seen[-1]["system_prompt"], "helper prompt")
        self.assertIn("no more tool calls (repeating calls", seen[-1]["messages"][-1]["content"])

    def _read_rounds(self, count, text=""):
        return [
            [*([{"type": "content.delta", "delta": text.format(i=i)}] if text else []),
             _call(f"c{i}", "read_file", {"path": f"f{i}.txt"}), {"type": "turn.completed", "ok": True}]
            for i in range(count)
        ]

    async def _read(self, name, arguments):
        return {"status": "completed", "summary": f"Read {arguments['path']}", "text": json.dumps({"content": arguments["path"]})}

    def test_a_helper_is_warned_before_its_step_limit(self):
        answer = [{"type": "content.delta", "delta": "Report."}, {"type": "turn.completed", "ok": True}]
        report, seen, _ = self._run(self._read_rounds(6) + [answer], self._read, max_rounds=6)
        self.assertEqual(report["answer"], "Report.")
        # After round 4 of 6 the next request carries the warning.
        self.assertIn("You have 2 tool steps left", seen[4]["messages"][-1]["content"])
        self.assertEqual(sum("tool steps left" in str(m.get("content")) for m in seen[-1]["messages"]), 1)

    def test_a_helper_that_calls_a_tool_instead_of_reporting_is_asked_again_without_tools(self):
        another = [{"type": "content.delta", "delta": "Let me check one more."}, _call("x", "read_file", {"path": "z"}),
                   {"type": "turn.completed", "ok": True}]
        answer = [{"type": "content.delta", "delta": "The frame ends 0x45 0x0d."}, {"type": "turn.completed", "ok": True}]
        report, seen, steps = self._run(self._read_rounds(3) + [another, answer], self._read, max_rounds=3)
        self.assertEqual((report["status"], report["answer"], report["stopped_by"]), ("stopped", "The frame ends 0x45 0x0d.", "its step limit"))
        self.assertIsNotNone(seen[3]["tools"])
        self.assertIsNone(seen[4]["tools"])
        self.assertEqual(len(steps), 3)  # the call in the report request did not run

    def test_a_helper_that_never_reports_leaves_its_notes_thinking_and_steps(self):
        silent = [{"type": "reasoning.delta", "delta": "So the checksum is a XOR over bytes 2..n."},
                  {"type": "content.delta", "delta": "<tool_call>\n{\"name\": \"read_file\", \"arguments\": {\"path\": \"q\"}}\n</tool_call>"},
                  {"type": "turn.completed", "ok": True}]
        rounds = self._read_rounds(3, text="f{i}.txt holds part {i}.")
        report, seen, _ = self._run(rounds + [silent, silent], self._read, max_rounds=3)
        self.assertEqual(len(seen), 5)
        answer = report["answer"]
        self.assertIn("without writing a report, after 3 tool calls", answer)
        self.assertIn("- f2.txt holds part 2.", answer)
        self.assertIn("XOR over bytes 2..n", answer)
        self.assertIn("- Read f1.txt", answer)
        self.assertNotIn("tool_call", answer)

    def test_calls_are_counted_past_the_steps_kept(self):
        many = {"type": "tool_calls", "calls": [
            {"id": f"c{i}", "name": "read_file", "arguments": json.dumps({"path": f"f{i}"})} for i in range(subagents.MAX_STEPS_KEPT + 5)
        ]}
        answer = [{"type": "content.delta", "delta": "Done."}, {"type": "turn.completed", "ok": True}]
        report, _, steps = self._run([[many, {"type": "turn.completed", "ok": True}], answer], self._read)
        self.assertEqual(report["calls"], subagents.MAX_STEPS_KEPT + 5)
        self.assertEqual(len(report["steps"]), subagents.MAX_STEPS_KEPT)
        self.assertEqual([s["index"] for s in steps][-2:], [subagents.MAX_STEPS_KEPT + 3, subagents.MAX_STEPS_KEPT + 4])

    def test_a_round_cap_ends_with_a_report(self):
        async def execute(name, arguments):
            return {"status": "completed", "summary": "ls", "text": json.dumps({"stdout": name + str(len(arguments))})}

        rounds = [[_call(f"c{i}", "read_file", {"path": f"f{i}.txt"}), {"type": "turn.completed", "ok": True}] for i in range(3)]
        answer = [{"type": "content.delta", "delta": "Read three files."}, {"type": "turn.completed", "ok": True}]
        report, seen, _ = self._run(rounds + [answer], execute, max_rounds=3)

        self.assertEqual((report["status"], report["answer"], report["calls"]), ("stopped", "Read three files.", 3))
        self.assertEqual(len(seen), 4)

    def test_several_calls_in_one_round_each_get_their_result(self):
        async def execute(name, arguments):
            return {"status": "completed", "summary": name, "text": json.dumps({"read": arguments["path"]})}

        both = {"type": "tool_calls", "calls": [
            {"id": "a", "name": "read_file", "arguments": json.dumps({"path": "one.txt"})},
            {"id": "b", "name": "read_file", "arguments": json.dumps({"path": "two.txt"})},
            {"name": "read_file", "arguments": json.dumps({"path": "three.txt"})},  # no id from the server
        ]}
        answer = [{"type": "content.delta", "delta": "Read all three."}, {"type": "turn.completed", "ok": True}]
        report, seen, steps = self._run([[both, {"type": "turn.completed", "ok": True}], answer], execute)

        self.assertEqual((report["status"], report["answer"], report["calls"]), ("completed", "Read all three.", 3))
        sent = seen[1]["messages"]
        ids = [entry["id"] for entry in sent[1]["tool_calls"]]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual([(m["tool_call_id"], json.loads(m["content"])["read"]) for m in sent[2:5]],
                         list(zip(ids, ["one.txt", "two.txt", "three.txt"])))

    def test_a_failed_model_request_is_reported(self):
        async def execute(name, arguments):  # pragma: no cover - never reached
            raise AssertionError

        report, _, _ = self._run([[{"type": "turn.completed", "ok": False, "error": "slot timeout"}]], execute)
        self.assertEqual(report["status"], "failed")
        self.assertIn("slot timeout", report["answer"])


if __name__ == "__main__":
    unittest.main()
