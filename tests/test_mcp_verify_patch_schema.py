from __future__ import annotations

from invaris.mcp_server import handle_message


def test_verify_patch_advertises_only_the_arguments_it_reads() -> None:
    reply = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})

    assert reply is not None
    tools = {tool["name"]: tool for tool in reply["result"]["tools"]}
    properties = tools["verify_patch"]["inputSchema"]["properties"]
    assert sorted(properties) == [
        "base_ref",
        "max_gate",
        "phase",
        "repo_root",
        "staged",
        "target_paths",
    ]
