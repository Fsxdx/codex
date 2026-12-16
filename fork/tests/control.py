"""Round trip the real Fleet MCP through stdio into disposable app-server storage."""

import asyncio
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "operation-wait"))
import test_restart as fixture


async def run(binary):
    fixture.BINARY = Path(binary).resolve()
    with fixture.isolated() as (home, calls, _daemon, env):
        tid = fixture.start(home, historyMode="paginated")
        path = home / "fleet"
        shutil.copytree(
            ROOT / "fleet",
            path,
            ignore=shutil.ignore_patterns(
                "hosts.json", ".venv", "*.sqlite", "*.log", "__pycache__"
            ),
        )
        (path / "hosts.json").write_text(json.dumps({"roots": {"local": [str(home)]}}))
        params = StdioServerParameters(
            command=sys.executable,
            args=["-E", "-s", "-B", str(path / "server.py")],
            cwd=path,
            env=env,
        )
        async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as m:
            await m.initialize()
            print("advertised", len((await m.list_tools()).tools), flush=True)

            async def tool(op, **kw):
                result = await m.call_tool(op, dict(host="local", **kw))
                if result.isError:
                    raise RuntimeError(result.content[0].text)
                print("ok", op, flush=True)
                return (
                    result.structuredContent
                    if result.structuredContent
                    and "result" not in result.structuredContent
                    else json.loads(result.content[0].text)
                )

            assert "test" in str(await tool("read_thread", thread_id=tid))
            await tool("set_thread_title", thread_id=tid, title="fleet test")
            assert (await tool("read_thread", thread_id=tid))["title"] == "fleet test"
            await tool("read_thread_terminal", thread_id=tid)
            state = (await tool("read_thread", thread_id=tid))["read_state"]
            if state:
                result = await tool(
                    "set_thread_read_state",
                    thread_id=tid,
                    read=False,
                    revision=state["revision"],
                )
                assert result["readState"]["firstUnread"]
            fork = (await tool("fork_thread", thread_id=tid))["thread_id"]
            assert fork != tid and "test" in str(
                await tool("read_thread", thread_id=fork)
            )

            async def fail(op, **kw):
                result = await m.call_tool(op, dict(host="local", **kw))
                assert result.isError, op
                print("blocked", op, flush=True)

            listed = {t.name: t for t in (await m.list_tools()).tools}
            assert listed["delete_thread"].annotations.destructiveHint
            turn = (await tool("read_thread", thread_id=tid))["turns"][0]["turn_id"]
            share = await tool("prepare_thread_share", thread_id=tid, turn_ids=[turn])
            assert share == {
                "published": False,
                "text_only": True,
                "exchanges": [{"user": "test", "assistant": "done"}],
            }, share
            await fail("prepare_thread_share", thread_id=tid, turn_ids=[tid])
            side = await tool(
                "create_side_chat", thread_id=tid, title="side", last_turn_id=turn
            )
            child = side["thread_id"]
            assert side["released"] and child != tid and side["parent_id"] == tid, side
            children = (await tool("list_side_chats", thread_id=tid))["threads"]
            assert (
                len(children) == 1
                and children[0]["thread_id"] == child
                and children[0]["title"] == "side"
            ), children
            assert child not in str(await tool("list_threads"))
            await fail("preview_thread_deletion", thread_id=tid)
            # A wait can start between preview and confirmation.
            initial = await tool("preview_thread_deletion", thread_id=child)
            db = home / ".local/state/codex-operation-wait/watches.sqlite3"
            db.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE watches(tid TEXT, state TEXT)")
                conn.execute("INSERT INTO watches VALUES (?, 'running')", (child,))
                conn.commit()
                await fail(
                    "delete_thread", thread_id=child, preview_id=initial["preview_id"]
                )
                await fail("preview_thread_deletion", thread_id=child)
                conn.execute(
                    "UPDATE watches SET state='delivered' WHERE tid=?", (child,)
                )
                conn.commit()
            preview = await tool("preview_thread_deletion", thread_id=child)
            await fail("delete_thread", thread_id=tid, preview_id=preview["preview_id"])
            await fail(
                "delete_thread", thread_id=child, preview_id=preview["preview_id"]
            )
            preview = await tool("preview_thread_deletion", thread_id=child)
            result = await tool(
                "delete_thread", thread_id=child, preview_id=preview["preview_id"]
            )
            assert (
                result["deleted"]
                and not (await tool("list_side_chats", thread_id=tid))["threads"]
            )
            await fail("read_thread", thread_id=child)
            assert "test" in str(await tool("read_thread", thread_id=tid))
            await tool("set_thread_speed", thread_id=tid, fast=False)
            sec = (await tool("create_sidebar_section", title="section"))["section"][
                "id"
            ]
            await tool("rename_sidebar_section", section_id=sec, title="edited")
            assert "edited" in str(await tool("list_sidebar_sections"))
            await tool("move_thread_to_sidebar_section", thread_id=tid, section_id=sec)
            assert (await tool("read_thread", thread_id=tid))["section_id"] == sec
            await tool("move_thread_to_sidebar_section", thread_id=tid, section_id=None)
            await tool("delete_sidebar_section", section_id=sec)
            proj = (await tool("create_project", title="project"))["project"]["id"]
            await tool("rename_project", project_id=proj, title="after")
            assert "after" in str(await tool("list_projects"))
            await tool("reorder_sidebar_projects", project_id=proj)
            await tool("move_thread_to_project", thread_id=tid, project_id=proj)
            assert (await tool("read_thread", thread_id=tid))["project_id"] == proj
            await tool(
                "attach_pull_request",
                thread_id=tid,
                url="https://github.com/example/project/pull/42",
            )
            await tool("attach_worktree", thread_id=tid, path=str(home))
            rows = (await tool("list_attachments", thread_id=tid))["data"]
            assert {r["attachmentType"] for r in rows} == {"worktree", "pull_request"}
            for a in rows:
                await tool(
                    "remove_attachment",
                    thread_id=tid,
                    kind=a["attachmentType"],
                    identity_key=a["identityKey"],
                )
            assert not (await tool("list_attachments", thread_id=tid))["data"]
            await tool("set_thread_archived", thread_id=fork, archived=True)
            assert fork in str(await tool("list_threads", archived=True))
            await tool("set_thread_archived", thread_id=fork, archived=False)
            assert fork in str(await tool("list_threads"))
            await tool("set_thread_archived", thread_id=fork, archived=True)
            preview = await tool("preview_thread_deletion", thread_id=fork)
            assert preview["archived"]
            result = await tool(
                "delete_thread", thread_id=fork, preview_id=preview["preview_id"]
            )
            assert result["deleted"] and fork not in str(
                await tool("list_threads", archived=True)
            )
            assert len(calls) == 1, "control ops started an unexpected model turn"
            row = await tool(
                "create_thread",
                title="workspace",
                message="reply once",
                writable=True,
                wait_seconds=12,
            )
            assert row["status"] == "completed" and row["agent"] == "done", row
            print("PASS isolated MCP, new workspace and one reply")


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1]))
