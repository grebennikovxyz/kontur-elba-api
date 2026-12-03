"""Durable handles for searches already running in Elba. No background worker."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
import hmac
import json
import time
from uuid import uuid4

from mcp import types
from mcp.shared.exceptions import MCPError
from pydantic import Field

from api import Client, HttpError
from ledger import connect

TASKS = "io.modelcontextprotocol/tasks"
TTL = 86400


def negotiated(ctx, key):
    caps = (ctx.meta or {}).get("io.modelcontextprotocol/clientCapabilities", {})
    return ctx.protocol_version == "2026-07-28" and key in caps.get("extensions", {})


class TaskParams(types.RequestParams):
    task_id: str = Field(alias="taskId", min_length=1, max_length=128)


class UpdateParams(TaskParams):
    input_responses: dict = Field(alias="inputResponses")


def database():
    conn = connect()
    conn.execute("""CREATE TABLE IF NOT EXISTS search_tasks (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, remote TEXT NOT NULL, started REAL NOT NULL,
        updated REAL NOT NULL, status TEXT NOT NULL, payload TEXT)""")
    with conn:
        conn.execute("DELETE FROM search_tasks WHERE started < ?", (time.time() - TTL,))
    return conn


def owner(client, task_id):
    return hmac.new(client.key.encode(), task_id.encode(), sha256).hexdigest()


def shape(task_id, started, updated, status):
    def stamp(t):
        return datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds")
    return {"taskId":task_id, "createdAt":stamp(started), "lastUpdatedAt":stamp(updated),
            "status":status, "ttlMs":TTL*1000, "pollIntervalMs":1000}


def start(client, remote):
    task_id, now = str(uuid4()), time.time()
    with closing(database()) as conn, conn:
        conn.execute("INSERT INTO search_tasks VALUES (?,?,?,?,?,'working',NULL)",
                     (task_id, owner(client, task_id), remote, now, now))
    return dict(shape(task_id, now, now, "working"), resultType="task")


def access(client, task_id, method):
    with closing(database()) as conn:
        def row():
            data = conn.execute("SELECT remote,started,updated,status,payload FROM search_tasks WHERE id=? AND owner=?",
                                (task_id, owner(client, task_id))).fetchone()
            if data is None:
                raise MCPError(-32602, "Задача не найдена или срок истёк.")
            return data
        remote, started, updated, status, payload = row()
        change = None
        if status == "working" and method == "tasks/cancel":
            change = ("cancelled", None)
        if status == "working" and method == "tasks/get":
            try:
                state = client.call("get_long_running_tasks", taskId=remote)
            except HttpError as exc:
                if exc.status != 404:
                    raise
                state = {"status":"failed"}
            if state["status"] == "completed":
                value = {"content":[{"type":"text","text":json.dumps(state["result"], ensure_ascii=False)}],
                         "resultType":"complete","isError":False}
                change = ("completed", json.dumps(value,ensure_ascii=False))
            elif state["status"] == "failed":
                change = ("failed", json.dumps({"code":-32603,"message":"Эльба не завершила поиск."},ensure_ascii=False))
        if change:
            with conn:
                conn.execute("UPDATE search_tasks SET status=?,payload=?,updated=? WHERE id=? AND status='working'",
                             (*change,time.time(),task_id))
            remote, started, updated, status, payload = row()
        if method != "tasks/get":
            return {"resultType":"complete"}
        result = dict(shape(task_id, started, updated, status), resultType="complete")
        if payload is not None:
            result["error" if status=="failed" else "result"] = json.loads(payload)
        return result


async def handle(ctx, params):
    if not negotiated(ctx, TASKS):
        raise MCPError(-32021, "Клиент должен объявить MCP Tasks.", {"requiredCapabilities":{"extensions":{TASKS:{}}}})
    return await asyncio.to_thread(access, Client(), params.task_id, ctx.method)


def register(server):
    server.extensions[TASKS] = {}
    for method in ("tasks/get", "tasks/update", "tasks/cancel"):
        server.add_request_handler(method, UpdateParams if method=="tasks/update" else TaskParams, handle)
