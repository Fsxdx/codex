"""Curated app-server operations for the owner's local controller."""

import json
import re
import uuid
from pathlib import Path
from typing import Literal

import fleet
from mcp.types import ToolAnnotations


def name(s):
    if not 1 <= len(s.strip()) <= 160 or not s.isprintable():
        raise ValueError("Invalid name")
    return s.strip()


def rpc(host, method, **params):
    with fleet.connect(host) as client:
        return client.request(method, **params)


def checked_thread(host, method, thread_id, **params):
    return rpc(host, method, threadId=fleet.check_id(thread_id), **params)


def available(host, tid):
    with fleet.connect(host) as c:
        t = fleet.meta(c, tid)
        if t["status"]["type"] not in ("idle", "notLoaded") or fleet.other_writer(
            host, t
        ):
            raise ValueError("Thread is busy or open elsewhere")


def register(mcp, read, write):
    remove = ToolAnnotations(readOnlyHint=False, destructiveHint=True)

    @mcp.tool(annotations=read)
    def get_usage_limits(host: str = "local") -> dict:
        """Read rate limits from this account. Excludes user identity."""
        r = rpc(host, "account/rateLimits/read")
        return {
            k: r[k]
            for k in ("rateLimits", "rateLimitsByLimitId", "ordinaryUsageAllowed")
            if k in r
        }

    @mcp.tool(annotations=write)
    def fork_thread(host: str, thread_id: str, last_turn_id: str | None = None) -> dict:
        """Fork a persisted chat, optionally through a completed turn, without starting a turn."""
        options = {"lastTurnId": fleet.check_id(last_turn_id)} if last_turn_id else {}
        t = checked_thread(host, "thread/fork", thread_id, **options)["thread"]
        if t["id"] == thread_id:
            raise RuntimeError("Unexpected fork identity")
        return fleet.brief(t)

    @mcp.tool(annotations=write)
    def set_thread_title(host: str, thread_id: str, title: str) -> dict:
        """Rename a specific chat."""
        return checked_thread(host, "thread/name/set", thread_id, name=name(title))

    @mcp.tool(annotations=remove)
    def set_thread_archived(host: str, thread_id: str, archived: bool) -> dict:
        """Archive an inactive chat or restore an archived chat."""
        if archived:
            available(host, thread_id)
        checked_thread(
            host, "thread/archive" if archived else "thread/unarchive", thread_id
        )
        return {"thread_id": thread_id, "archived": archived}

    @mcp.tool(annotations=write)
    def set_thread_speed(host: str, thread_id: str, fast: bool) -> dict:
        """Set priority or default service for subsequent turns only at the user's request."""
        checked_thread(
            host,
            "thread/settings/update",
            thread_id,
            serviceTier="fast" if fast else None,
        )
        return {"thread_id": thread_id, "fast": fast}

    @mcp.tool(annotations=write)
    def set_thread_read_state(
        host: str, thread_id: str, read: bool, revision: str
    ) -> dict:
        """Mark read/unread using the revision observed by the user. Do not retry conflicts."""
        return checked_thread(
            host,
            "thread/readState/update",
            thread_id,
            operation={"type": "read" if read else "unread"},
            expectedRevision=revision,
        )

    @mcp.tool(annotations=read)
    def read_thread_terminal(
        host: str, thread_id: str, cursor: str | None = None
    ) -> dict:
        """Read recorded command output and background process metadata. No stdin or private reasoning."""
        with fleet.connect(host) as c:
            turns = fleet.page(c, thread_id, 5, cursor, "full")
            commands = []
            for t in turns["data"]:
                for item in reversed(t.get("items", [])):
                    if item["type"] == "commandExecution" and len(commands) < 12:
                        commands.append(
                            {
                                "turn_id": t["id"],
                                "item_id": item["id"],
                                "command": fleet.clip(item.get("command", ""), 1024),
                                "output": fleet.clip(
                                    item.get("aggregatedOutput") or "", 4096
                                ),
                                "exit_code": item.get("exitCode"),
                                "status": item.get("status"),
                            }
                        )
            try:
                background = c.request(
                    "thread/backgroundTerminals/list", threadId=thread_id, limit=20
                )
            except fleet.RPCError as e:
                background = {"unavailable": str(e)}
        return {
            "commands": commands,
            "background": background,
            "next_cursor": turns.get("nextCursor"),
        }

    @mcp.tool(annotations=read)
    def list_projects(host: str, cursor: str | None = None) -> dict:
        """List app-server projects."""
        return rpc(host, "project/list", cursor=cursor, limit=50)

    @mcp.tool(annotations=write)
    def create_project(host: str, title: str, workspace_index: int = 0) -> dict:
        """Create a project for one configured workspace."""
        path = fleet.workspace(host, workspace_index)
        return rpc(
            host,
            "project/create",
            name=name(title),
            roots=[{"path": path}],
            idempotencyKey=str(
                uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([host, path, title]))
            ),
        )

    @mcp.tool(annotations=write)
    def rename_project(host: str, project_id: str, title: str) -> dict:
        """Rename a project."""
        return rpc(host, "project/update", projectId=project_id, name=name(title))

    @mcp.tool(annotations=write)
    def reorder_sidebar_projects(
        host: str, project_id: str, before_id: str | None = None
    ) -> dict:
        """Move a project before another project or append to the end."""
        return rpc(
            host, "project/move", projectId=project_id, beforeProjectId=before_id
        )

    @mcp.tool(annotations=write)
    def move_thread_to_project(host: str, thread_id: str, project_id: str) -> dict:
        """Assign a project to a thread. Pass an empty project ID to clear."""
        r = checked_thread(
            host, "thread/metadata/update", thread_id, projectId=project_id
        )
        return fleet.brief(r["thread"])

    @mcp.tool(annotations=read)
    def list_sidebar_sections(host: str, cursor: str | None = None) -> dict:
        """List server-owned thread sections."""
        return rpc(host, "threadSection/list", limit=50, cursor=cursor)

    @mcp.tool(annotations=write)
    def create_sidebar_section(host: str, title: str) -> dict:
        """Create a thread section."""
        return rpc(host, "threadSection/create", name=name(title))

    @mcp.tool(annotations=write)
    def rename_sidebar_section(host: str, section_id: str, title: str) -> dict:
        """Rename an existing section."""
        return rpc(host, "threadSection/update", sectionId=section_id, name=name(title))

    @mcp.tool(annotations=remove)
    def delete_sidebar_section(host: str, section_id: str) -> dict:
        """Remove a thread section only on explicit request."""
        return rpc(host, "threadSection/delete", sectionId=section_id)

    @mcp.tool(annotations=write)
    def move_thread_to_sidebar_section(
        host: str,
        thread_id: str,
        section_id: str | None,
        before_thread_id: str | None = None,
    ) -> dict:
        """Place a chat within a section. A null section clears membership."""
        return checked_thread(
            host,
            "thread/section/move",
            thread_id,
            sectionId=section_id,
            beforeThreadId=before_thread_id,
        )

    @mcp.tool(annotations=read)
    def list_attachments(host: str, thread_id: str, cursor: str | None = None) -> dict:
        """Read this chat's persisted attachment records."""
        return checked_thread(
            host, "thread/attachment/list", thread_id, limit=50, cursor=cursor
        )

    @mcp.tool(annotations=write)
    def attach_pull_request(host: str, thread_id: str, url: str) -> dict:
        """Associate a GitHub pull request with a chat."""
        m = re.fullmatch(
            r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/([1-9][0-9]*)/?", url
        )
        if not m or any(k in (".", "..") for k in m.groups()[:2]):
            raise ValueError("Expected GitHub pull request URL")
        key = json.dumps(
            ["github.com", m[1].lower(), m[2].lower(), int(m[3])], separators=(",", ":")
        )
        return checked_thread(
            host,
            "thread/attachment/add",
            thread_id,
            attachmentType="pull_request",
            identityKey=key,
            payload={"url": url},
        )

    @mcp.tool(annotations=write)
    def attach_worktree(host: str, thread_id: str, path: str) -> dict:
        """Link an existing absolute worktree path as metadata. Does not change checkout or cwd."""
        p = Path(path)
        if not p.is_absolute() or ".." in p.parts:
            raise ValueError("Expected an absolute path")
        return checked_thread(
            host,
            "thread/attachment/add",
            thread_id,
            attachmentType="worktree",
            identityKey=str(p),
            payload={"path": str(p)},
        )

    @mcp.tool(annotations=remove)
    def remove_attachment(
        host: str,
        thread_id: str,
        kind: Literal["pull_request", "worktree"],
        identity_key: str,
    ) -> dict:
        """Unlink one record selected from list_attachments. Files are untouched."""
        return checked_thread(
            host,
            "thread/attachment/remove",
            thread_id,
            attachmentType=kind,
            identityKey=identity_key,
        )

    @mcp.tool(annotations=write)
    def handoff_thread(
        source: str,
        thread_id: str,
        destination: str,
        title: str,
        handoff: str,
        workspace_index: int = 0,
    ) -> dict:
        """Launch a continuation from an explicit non-sensitive summary. No transcript or process migration.
        Check status with wait_for_turn using the returned host, thread_id and turn_id."""
        if source == destination or not handoff.strip():
            raise ValueError("Specify a different machine and a summary")
        with fleet.connect(source) as c:
            fleet.meta(c, thread_id)
        return fleet.dispatch(
            destination,
            None,
            f"Continuation from {source} / {thread_id}. Summary from another session:\n{handoff}",
            0,
            name(title),
            workspace_index,
        )
