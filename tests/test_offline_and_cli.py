import json

from mcp_testbench.cli import main
from mcp_testbench.schema import load_definition

DEFINITION = {
    "tools": [
        {
            "name": "echo",
            "description": "Echo text.",
            "inputSchema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        }
    ],
    "prompts": [],
    "resources": [],
}


def _write(tmp_path, name, data):
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_load_definition_normalizes_and_sorts(tmp_path):
    data = {"tools": [{"name": "b"}, {"name": "a"}]}
    snap = load_definition(_write(tmp_path, "def.json", data))
    assert [t["name"] for t in snap["tools"]] == ["a", "b"]
    assert snap["format"] == 1


def test_cli_snapshot_and_check_from_offline_definition(tmp_path, capsys):
    definition = _write(tmp_path, "def.json", DEFINITION)
    snap = str(tmp_path / "snap.json")
    assert main(["snapshot", "-o", snap, "--definition", definition]) == 0
    assert main(["check", snap, "--definition", definition]) == 0
    out = capsys.readouterr().out
    assert "1 tool(s)" in out
    assert "no changes" in out


def test_cli_check_detects_breaking_change_from_offline_definition(tmp_path):
    definition = _write(tmp_path, "def.json", DEFINITION)
    snap = str(tmp_path / "snap.json")
    assert main(["snapshot", "-o", snap, "--definition", definition]) == 0
    mutated = {"tools": [], "prompts": [], "resources": []}
    mutated_path = _write(tmp_path, "mutated.json", mutated)
    assert main(["check", snap, "--definition", mutated_path]) == 1
