"""SDK read, permission and precondition checks on a synthetic vault."""
import hashlib
from unittest.mock import AsyncMock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

import src.mcp_server.tools as tools
from src.auth.session import current_user_id
from src.mcp_server.auth import current_permission
from src.mcp_server.server import mcp
from src.services import vault as vault_service


@pytest.fixture
def vault(monkeypatch, tmp_path):
    # Run real tool bodies only against synthetic files. Telemetry is the only
    # database write on these paths and is replaced; admission stays active.
    monkeypatch.setattr(tools, "_log_usage", AsyncMock())
    monkeypatch.setattr(tools.settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(tools.settings, "multi_user_mode", False)
    monkeypatch.setattr(tools.settings, "write_precondition_required", False)
    vault_service.clear_user_vault_cache()
    uid = current_user_id.set(None)
    try:
        yield tmp_path
    finally:
        current_user_id.reset(uid)
        vault_service.clear_user_vault_cache()


def _text(result):
    assert result.isError is not True
    return "\n".join(block.text for block in result.content if block.type == "text")


async def test_protocol_reads_and_write_permission_guards_are_preserved(vault):
    note = vault / "sample.md"
    original = "# Sample\noriginal body\n"
    note.write_text(original)
    permission = current_permission.set("read")
    try:
        async with create_connected_server_and_client_session(mcp) as session:
            read = await session.call_tool("read_file", {"path": "sample.md", "encoding": "text"})
            assert _text(read) == original
            structured = await session.call_tool("read_note", {"path": "sample.md"})
            assert structured.isError is not True
            assert structured.structuredContent["content"] == original
            for name, arguments in [
                ("create_note", {"path": "new.md", "content": "new"}),
                ("edit_note", {"path": "sample.md", "content": "changed"}),
                ("request_upload", {"path": "sample.md", "overwrite": True}),
                ("import_from_url", {"url": "https://example.com/file", "path": "new.bin"}),
            ]:
                refused = await session.call_tool(name, arguments)
                assert "Permission denied" in _text(refused), name
            invalid = await session.call_tool("read_file", {"path": "sample.md", "bogus_arg": True})
            assert invalid.isError is True
            assert "bogus_arg" in invalid.content[0].text
    finally:
        current_permission.reset(permission)
    assert note.read_text() == original
    assert sorted(path.name for path in vault.iterdir()) == ["sample.md"]


async def test_protocol_write_preconditions_are_preserved(vault):
    note = vault / "sample.md"
    original = b"# Sample\noriginal body\n"
    note.write_bytes(original)
    stale = "sha256:" + "0" * 64
    permission = current_permission.set("readwrite")
    try:
        async with create_connected_server_and_client_session(mcp) as session:
            for name, arguments in [
                ("edit_note", {"path": "sample.md", "content": "changed", "expected_hash": stale}),
                ("write_file", {"path": "sample.md", "content": "changed", "encoding": "text", "overwrite": True, "expected_hash": stale}),
            ]:
                refused = await session.call_tool(name, arguments)
                assert '"code":"stale_precondition"' in _text(refused).replace(" ", ""), name
                assert note.read_bytes() == original
            current = "sha256:" + hashlib.sha256(original).hexdigest()
            edited = await session.call_tool("edit_note", {
                "path": "sample.md", "content": "changed", "expected_hash": current,
            })
            assert "content_hash:" in _text(edited)
            assert note.read_bytes() == b"changed"
    finally:
        current_permission.reset(permission)
