from __future__ import annotations

import pytest

from tests.platform.app import GuardHarness

pytestmark = pytest.mark.core


async def test_default_tool_surface(tmp_path):
    async with GuardHarness(tmp_path) as h:
        schemas = h.toolset.tool_schemas()
        names = [schema["name"] for schema in schemas]
        assert len(names) == 12
        assert set(names) == {
            "read_file", "write_file", "edit_file", "run_command",
            "find_files", "grep_search", "context",
            "task_begin", "task_report", "task_context", "console_say", "manage_task",
        }
        assert "manage_todo_list" not in names
        assert all(h.toolset.spec_for(name) is not None for name in names)
        assert h.toolset.spec_for("write_file").action == "edit"


async def test_read_only_and_disabled_modes(tmp_path):
    async with GuardHarness(tmp_path, mode="strict_readonly") as h:
        names = [schema["name"] for schema in h.toolset.tool_schemas()]
        assert len(names) == 8
        assert "write_file" not in names and "manage_task" not in names
    async with GuardHarness(tmp_path / "a", task_tools=False) as h:
        names = [schema["name"] for schema in h.toolset.tool_schemas()]
        assert len(names) == 8
        assert "manage_task" in names and "task_begin" not in names
    async with GuardHarness(tmp_path / "b", console=False) as h:
        names = [schema["name"] for schema in h.toolset.tool_schemas()]
        assert len(names) == 11
        assert "console_say" not in names


async def test_instructions_follow_enabled_surface(tmp_path):
    async with GuardHarness(tmp_path, mode="strict_readonly") as h:
        text = h.toolset.instructions()
        assert "run_command" not in text
        assert "task_begin" in text
    async with GuardHarness(tmp_path / "a", task_tools=False) as h:
        text = h.toolset.instructions()
        assert "task_begin" not in text
        assert "manage_task" in text
    async with GuardHarness(tmp_path / "b", console=False) as h:
        assert "console_say" not in h.toolset.instructions()


async def test_schema_is_gemini_safe(tmp_path):
    banned = {"$schema", "additionalProperties", "$defs", "definitions", "$id", "propertyNames", "const"}
    def walk(node):
        if isinstance(node, dict):
            assert not (banned & set(node))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, int):
            assert -(2**31) <= node <= 2**31 - 1
    async with GuardHarness(tmp_path) as h:
        for schema in h.toolset.tool_schemas():
            assert "inputSchema" in schema
            assert "input_schema" not in schema
            assert "outputSchema" not in schema
            assert schema["inputSchema"]["type"] == "object"
            walk(schema)
        annotations = {item["name"]: item["annotations"] for item in h.toolset.tool_schemas()}
        assert annotations["read_file"]["readOnlyHint"] is True
        assert annotations["write_file"]["destructiveHint"] is True
        assert annotations["run_command"]["openWorldHint"] is True
        assert annotations["manage_task"]["readOnlyHint"] is False


def test_sanitize_schema_converts_nested_json_schema():
    from win_mcp_guard.tool_schemas import sanitize_schema

    result = sanitize_schema({
        "type": "OBJECT",
        "additionalProperties": False,
        "properties": {
            "value": {"const": 3, "exclusiveMinimum": 0, "$defs": {}, "maximum": 2**40},
        },
    })
    assert result["type"] == "object"
    assert "additionalProperties" not in result
    assert "const" not in str(result)
    assert "$defs" not in str(result)
    assert "maximum" not in str(result)
    assert result["properties"]["value"]["enum"] == [3]
