"""How the exporter talks to AWS Context.

Every read goes through one method, ``call(op, params)``, where ``op`` is the Context API operation name
(``SearchAgentContext``, ``TraverseAgentContext``, ...) and ``params`` its documented arguments. Three transports:

- ``ApiTransport``: the signed Context API through boto3 (``boto3.client("context")``). Default.
- ``McpTransport``: Context's remote MCP server through ``mcp-proxy-for-aws`` (the local proxy AWS documents; it signs
  each request with SigV4 from your AWS profile). Tools are named ``context___<Operation>`` and take the API's
  arguments. ``tools/list`` is paged with ``nextCursor``; the first page holds only a few tools.
- ``ReplayTransport``: answers from recorded calls (tests, offline runs).

``CachedTransport`` wraps any of them: a call it has seen before is answered from the cache file and costs nothing,
a new one goes to the inner transport and is appended to the cache. That makes a crawl resumable, and the cache file is
also how fixtures are recorded.

Credentials never pass through this module: boto3 and the proxy read them from the AWS profile.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

READ_ONLY_OPS = {
    "ListAgentContexts", "GetAgentContext", "SearchAgentContext", "TraverseAgentContext",
    "ListCurationProposals", "GetCurationProposal", "ListChangeSets", "GetChangeSet", "ListChangeSetOperations",
    "ListOntologies", "GetOntology", "ListConnections", "GetConnection",
}
MCP_PROXY_VERSION = "2.0.0"


class TransportError(RuntimeError):
    """A call failed. ``code`` is the AWS error code when there is one (e.g. ``ValidationException``)."""

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


class FixtureMiss(TransportError):
    """Replay was asked for a call it has no recording of."""


def plain(obj: Any) -> Any:
    """A JSON-safe copy of a boto3 response: datetimes as ISO strings, ResponseMetadata dropped."""
    if isinstance(obj, dict):
        return {k: plain(v) for k, v in obj.items() if k != "ResponseMetadata"}
    if isinstance(obj, list):
        return [plain(v) for v in obj]
    if isinstance(obj, (dt.datetime, dt.date)):
        return obj.isoformat()
    return obj


def call_key(op: str, params: dict) -> str:
    return op + " " + json.dumps(params, sort_keys=True, separators=(",", ":"))


class Transport:
    name = "base"

    def call(self, op: str, params: dict) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    def list_tools(self) -> dict | None:
        """MCP only: every tool, all pages. None on transports without a tool list."""
        return None

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _snake(op: str) -> str:
    out = ""
    for i, ch in enumerate(op):
        if ch.isupper() and i:
            out += "_"
        out += ch.lower()
    return out


class ApiTransport(Transport):
    name = "api"

    def __init__(self, profile: str | None, region: str):
        import boto3  # imported here so offline use needs no AWS SDK
        from botocore.config import Config

        self.session = boto3.Session(profile_name=profile, region_name=region) if profile else boto3.Session(
            region_name=region)
        self.client = self.session.client("context", config=Config(retries={"max_attempts": 6, "mode": "adaptive"}))
        self.region = region

    def call(self, op: str, params: dict) -> dict:
        if op not in READ_ONLY_OPS:
            raise TransportError(f"{op} is not a read; the exporter never calls it")
        from botocore.exceptions import ClientError

        try:
            return plain(getattr(self.client, _snake(op))(**params))
        except ClientError as exc:
            err = exc.response.get("Error", {})
            raise TransportError(f"{op}: {err.get('Code')}: {err.get('Message')}", err.get("Code")) from None


class McpTransport(Transport):
    """A minimal MCP client over stdio (newline-delimited JSON-RPC) to ``mcp-proxy-for-aws``, run with --read-only."""

    name = "mcp"

    def __init__(self, profile: str | None, region: str, endpoint: str | None = None, timeout: int = 300,
                 proxy_cmd: list[str] | None = None):
        self.region = region
        self.endpoint = endpoint or f"https://context-mcp.{region}.api.aws/mcp"
        exe = shutil.which("mcp-proxy-for-aws", path=str(Path(sys.executable).parent) + os.pathsep +
                           os.environ.get("PATH", ""))
        base = proxy_cmd or ([exe] if exe else ["uvx", f"mcp-proxy-for-aws=={MCP_PROXY_VERSION}"])
        cmd = base + [self.endpoint, "--service", "context-mcp", "--region", region, "--read-only",
                      "--disable-telemetry", "--log-level", "WARNING", "--tool-timeout", str(timeout),
                      "--read-timeout", str(timeout)]
        if profile:
            cmd += ["--profile", profile]
        env = {**os.environ, "AWS_REGION": region}
        if profile:
            env["AWS_PROFILE"] = profile
        self._id = 0
        self.stderr: list[str] = []
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, bufsize=1, env=env)
        threading.Thread(target=self._drain, daemon=True).start()
        init = self._request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "aws-context-export", "version": "0.1.0"}})
        self.server_info = init.get("serverInfo", {})
        self._notify("notifications/initialized", {})
        self._tools: dict | None = None

    def _drain(self) -> None:
        for line in self.proc.stderr:
            self.stderr.append(line.rstrip())

    def _notify(self, method: str, params: dict) -> None:
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()

    def _request(self, method: str, params: dict) -> dict:
        self._id += 1
        rid = self._id
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise TransportError("MCP proxy closed the stream: " + " | ".join(self.stderr[-5:]))
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") != rid:
                continue  # a notification
            if "error" in msg:
                raise TransportError(f"{method}: {json.dumps(msg['error'])[:400]}")
            return msg["result"]

    def list_tools(self) -> dict:
        if self._tools is None:
            tools, cursor, pages = [], None, 0
            while True:
                res = self._request("tools/list", {"cursor": cursor} if cursor else {})
                pages += 1
                tools.extend(res.get("tools", []))
                cursor = res.get("nextCursor")
                if not cursor or pages > 100:
                    break
            self._tools = {"pages": pages, "tools": tools}
        return self._tools

    def call(self, op: str, params: dict) -> dict:
        if op not in READ_ONLY_OPS:
            raise TransportError(f"{op} is not a read; the exporter never calls it")
        names = {t["name"] for t in self.list_tools()["tools"]}
        tool = f"context___{op}"
        if tool not in names:
            raise TransportError(f"{op}: the MCP server has no tool {tool}", "ToolNotExposed")
        res = self._request("tools/call", {"name": tool, "arguments": params})
        if res.get("structuredContent") is not None and not res.get("isError"):
            return res["structuredContent"]
        texts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
        text = "\n".join(texts)
        if res.get("isError"):
            raise TransportError(f"{op}: {text[:400]}", "ToolError")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise TransportError(f"{op}: answer was not JSON: {text[:200]}") from None

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                self.proc.terminate()


class ReplayTransport(Transport):
    """Answers from a recording: a JSONL file of {"op", "params", "response"} or {"op", "params", "error"}."""

    name = "replay"

    def __init__(self, path: Path):
        self.path = Path(path)
        self.calls: dict[str, dict] = {}
        self.tools: dict | None = None
        for rec in read_jsonl(self.path):
            if rec.get("op") == "tools/list":
                self.tools = rec["response"]
            else:
                self.calls[call_key(rec["op"], rec["params"])] = rec

    def call(self, op: str, params: dict) -> dict:
        rec = self.calls.get(call_key(op, params))
        if rec is None:
            raise FixtureMiss(f"no recording of {op} {json.dumps(params, sort_keys=True)[:200]}", "FixtureMiss")
        if "error" in rec:
            raise TransportError(rec["error"]["message"], rec["error"].get("code"))
        return rec["response"]

    def list_tools(self) -> dict | None:
        return self.tools


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # a torn last line from an interrupted run
    return out


class CachedTransport(Transport):
    """Serve repeat calls from a JSONL cache; send new ones to ``inner`` and append them. Errors are cached too
    (a call that failed with a validation error will fail the same way), except throttling and auth errors."""

    RETRYABLE = {"ThrottlingException", "ExpiredTokenException", "UnrecognizedClientException",
                 "InternalServerException", "ServiceUnavailableException", None}

    def __init__(self, inner: Transport | None, path: Path, refresh: bool = False):
        self.inner = inner
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.replay = ReplayTransport(self.path) if not refresh else ReplayTransport(Path("/nonexistent"))
        if refresh and self.path.exists():
            self.path.rename(self.path.with_suffix(f".{int(time.time())}.old.jsonl"))
        self.name = f"{inner.name if inner else 'replay'}+cache"
        self.hits = 0
        self.misses = 0

    def _append(self, rec: dict) -> None:
        with self.path.open("a") as fh:
            fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")

    def call(self, op: str, params: dict) -> dict:
        try:
            out = self.replay.call(op, params)
            self.hits += 1
            return out
        except FixtureMiss:
            if self.inner is None:
                raise
        self.misses += 1
        try:
            res = self.inner.call(op, params)
        except TransportError as exc:
            if exc.code not in self.RETRYABLE:
                rec = {"op": op, "params": params, "error": {"message": str(exc), "code": exc.code}}
                self._append(rec)
                self.replay.calls[call_key(op, params)] = rec
            raise
        rec = {"op": op, "params": params, "response": res}
        self._append(rec)
        self.replay.calls[call_key(op, params)] = rec
        return res

    def was_cached(self, op: str, params: dict) -> bool:
        return call_key(op, params) in self.replay.calls

    def list_tools(self) -> dict | None:
        if self.replay.tools is not None:
            return self.replay.tools
        tools = self.inner.list_tools() if self.inner else None
        if tools is not None:
            self._append({"op": "tools/list", "params": {}, "response": tools})
            self.replay.tools = tools
        return tools

    def close(self) -> None:
        if self.inner:
            self.inner.close()
