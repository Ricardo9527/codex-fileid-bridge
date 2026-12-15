"""Loopback Codex transport: upload inline images once, forward file_id references.

Only the fixed ChatGPT Codex backend is proxied. Credentials and image bytes are
never persisted. Cache stores account-scoped content hashes and remote file IDs.
"""
import argparse
import asyncio
import base64
import hashlib
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sqlite3
import sys
if sys.platform != 'win32':
    import resource
import time
import weakref
import uuid
from collections import Counter
from datetime import datetime
from urllib.parse import parse_qs, quote, urljoin, urlparse

import aiohttp
import msgspec
from aiohttp import web, WSMsgType
import zstandard
from system_proxy import system_proxy

ROOT = "https://chatgpt.com"
PREFIX = "/backend-api/codex"
LIMIT = 0  # No fixed request/message/queue size cap.
HANDSHAKE_LOG_LIMIT = 16 * 1024
HTTP_CONNECTION_LIMIT = 0
WEBSOCKET_CONNECTION_LIMIT = 0
CONNECT_TIMEOUT = 10
# Match Codex's five-minute stream-idle budget; active streams have no total deadline.
HTTP_HEADER_TIMEOUT = 300
HTTP_READ_IDLE_TIMEOUT = 300
WS_CLOSE_TIMEOUT = 2
WS_HEARTBEAT_INTERVAL = 15
FILE_TTL_SECONDS = 7 * 24 * 60 * 60
REVISION = "0.4.0"
HOP = {"host", "connection", "upgrade", "keep-alive", "transfer-encoding",
       "proxy-authorization", "proxy-authenticate", "te", "trailer", "content-length"}


def emit(event, **fields):
    # Restrict console logs to operational metadata. Never echo upstream bodies,
    # headers, proxy credentials, signed URLs or user/session identifiers.
    allowed = {"port", "proxied", "proxy_mode", "transport", "status", "stage", "error_type",
               "incident_id", "images", "cached", "before_bytes", "after_bytes",
               "bytes", "preparation_seconds", "elapsed_seconds", "seconds",
               "continuation", "checked", "present", "missing", "unknown",
               "completed_image_references", "image_references_total", "entries",
               "total", "completed", "failed", "slots_used", "os_errno", "os_error_type"}
    fields = {key: value for key, value in fields.items() if key in allowed}
    print(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                      "event": event, **fields}, ensure_ascii=False), flush=True)


def safe_error(value):
    # Upstream upload errors can contain signed URLs. Never write those to disk.
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    text = re.sub(r"(?i)Bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [redacted]", text)
    return re.sub(r"https?://[^\s\"<>]+", "[URL redacted]", text)[:600]


def connection_failure_message(error, proxy, target=ROOT):
    """Describe the observed network boundary, without blaming an untested hop."""
    connector_error = isinstance(error, aiohttp.ClientConnectorError)
    proxy_response = isinstance(error, aiohttp.ClientHttpProxyError)
    connection_timeout = type(error) is TimeoutError or isinstance(error, aiohttp.ConnectionTimeoutError)
    if not (connector_error or proxy_response or connection_timeout):
        return None
    upstream = urlparse(target)
    host = getattr(error, "host", None) or upstream.hostname
    port = getattr(error, "port", None) or upstream.port or 443
    endpoint = f"{host}:{port}"
    if proxy:
        parsed = urlparse(proxy)
        # Never include credentials, signed paths or query parameters.
        proxy_name = f"{parsed.hostname}:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"
        route = f"经代理 {proxy_name}"
        action = "请检查或切换当前代理节点后重试。"
    else:
        proxy_name = endpoint
        route = "直连"
        action = "请检查网络连接后重试。"
    cause = getattr(error, "os_error", None)
    if isinstance(error, aiohttp.ClientProxyConnectionError):
        reason = "连接被拒绝" if isinstance(cause, ConnectionRefusedError) else "无法建立连接"
        return f"代理连接失败（{proxy_name}）：{reason}。请检查代理软件是否运行及代理端口设置。"
    if proxy_response:
        action = "请检查代理认证配置。" if error.status == 407 else action
        return f"代理隧道建立失败（{proxy_name} 返回 HTTP {error.status}），目标 {upstream.hostname}。{action}"
    if isinstance(error, aiohttp.ClientConnectorCertificateError):
        reason = "TLS证书校验失败"
        action = "请检查TLS证书配置。"
    elif isinstance(error, aiohttp.ClientConnectorSSLError):
        reason = "TLS握手失败"
    elif isinstance(error, aiohttp.ClientConnectorDNSError):
        reason = "DNS解析失败"
    elif isinstance(cause, ConnectionResetError):
        reason = "连接被重置"
    elif isinstance(cause, ConnectionRefusedError):
        reason = "连接被拒绝"
    elif connection_timeout or isinstance(cause, TimeoutError):
        reason = "连接超时"
    else:
        reason = "无法建立连接"
    return f"上游网络连接失败：{route}连接 {endpoint} 时{reason}。{action}"


def forward_headers(headers, *, body_changed=False):
    blocked = HOP | {part.strip().lower() for part in headers.get("Connection", "").split(",")}
    if body_changed:
        blocked |= {"content-encoding"}
    return {k: v for k, v in headers.items()
            if k.lower() not in blocked and not k.lower().startswith("sec-websocket-")}


class UploadError(Exception):
    def __init__(self, message, status=502, headers=None):
        super().__init__(message)
        self.status = status
        self.headers = {k: v for k, v in (headers or {}).items()
                        if k.lower() in {"retry-after", "www-authenticate", "x-request-id"}}


class ProtocolMismatch(UploadError):
    """A confirmed mismatch with the format the bridge implements."""


class FileReferenceError(UploadError):
    def __init__(self, message):
        super().__init__(message, 400)


def terminal_file_event(message):
    # Codex 0.166 recognizes invalid_prompt on response.failed. A top-level
    # error with the same code is ignored by that version's SSE parser.
    return {"type": "response.failed", "response": {"status": "failed", "error": {
        "type": "invalid_request_error", "code": "invalid_prompt", "message": message}}}


class FileReferences(set):
    """Image references retained by this upstream conversation, not all sockets."""
    def __init__(self):
        super().__init__()
        self.prediction = False

    def observe(self, obj, headers):
        if (obj.get("type") == "response.create" or "input" in obj) and not obj.get("previous_response_id"):
            self.clear()
        for metadata in (obj.get("client_metadata"),
                         {"x-codex-turn-metadata": headers.get("x-codex-turn-metadata")}):
            if not isinstance(metadata, dict):
                continue
            candidates = [metadata]
            canonical = metadata.get("x-codex-turn-metadata")
            if isinstance(canonical, str):
                try:
                    canonical = json.loads(canonical)
                except ValueError:
                    canonical = None
            if isinstance(canonical, dict):
                candidates.append(canonical)
            for candidate in candidates:
                if (candidate.get("thread_source") == "composer_predictions" or
                    trace_id(candidate.get("prediction_source_thread_id")) != "unknown"):
                    self.prediction = True


class HttpUpstreamTimeout(TimeoutError):
    def __init__(self, stage):
        self.stage = stage
        super().__init__(f"Upstream HTTP {stage} timed out")


class DownstreamWriteTimeout(TimeoutError):
    pass


class QuietTraceHandler(RotatingFileHandler):
    def handleError(self, record):
        # Diagnostics must never print a record/exception or affect forwarding.
        pass


def trace_call(trace, method, *args):
    if trace is not None:
        try:
            getattr(trace, method)(*args)
        except Exception:
            # This boundary deliberately isolates optional diagnostic failures.
            pass


def trace_id(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
        return value.lower()
    return "unknown"


class ConnectionDiagnostics:
    def __init__(self, path, *, max_bytes=5 * 1024 * 1024, backup_count=3):
        self.logger = logging.Logger("codex-connection-trace")
        self.logger.propagate = False
        self.handler = QuietTraceHandler(path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
        self.handler.setFormatter(logging.Formatter("%(message)s"))
        self.logger.addHandler(self.handler)
        self.counter = 0

    def start(self, headers):
        self.counter += 1
        trace = ConnectionTrace(self.logger, f"{os.getpid()}:{self.counter}", headers)
        trace.record("accepted")
        return trace


class ConnectionTrace:
    ID_FIELDS = ("thread_id", "session_id", "parent_thread_id", "forked_from_thread_id",
                 "prediction_source_thread_id", "prediction_source_turn_id")

    def __init__(self, logger, connection_id, headers):
        self.logger = logger
        self.connection_id = connection_id
        self.started = time.monotonic()
        self.ids = {key: "unknown" for key in self.ID_FIELDS}
        self.ids["thread_id"] = trace_id(headers.get("thread-id"))
        self.ids["session_id"] = trace_id(headers.get("session_id"))
        self.ids["parent_thread_id"] = trace_id(headers.get("x-codex-parent-thread-id"))
        guardian = headers.get("x-codex-guardian")
        self.role = {"classifier": "guardian_classifier", "reviewer": "guardian_reviewer"}.get(guardian, "unknown")
        if self.role == "unknown" and headers.get("x-openai-subagent") == "guardian":
            self.role = "guardian"
        self.request_kind = "unknown"
        self.thread_source = "unknown"
        self.counts = {"client_to_upstream": 0, "upstream_to_client": 0}
        self.upstream = self.downstream = None
        self.outcome = "released"
        self.error_type = "unknown"
        self.observe_metadata({"x-codex-turn-metadata": headers.get("x-codex-turn-metadata")})

    def observe_metadata(self, metadata):
        if not isinstance(metadata, dict):
            return
        candidates = [metadata]
        canonical = metadata.get("x-codex-turn-metadata")
        if isinstance(canonical, str) and len(canonical) <= 65536:
            try:
                canonical = json.loads(canonical)
            except (ValueError, RecursionError):
                canonical = None
        if isinstance(canonical, dict):
            candidates.append(canonical)
        for candidate in candidates:
            for key in self.ID_FIELDS:
                value = trace_id(candidate.get(key))
                if value != "unknown":
                    self.ids[key] = value
            kind = candidate.get("request_kind")
            if kind in ("prewarm", "sampling", "inference"):
                self.request_kind = kind
            source = candidate.get("thread_source")
            if source in ("composer_predictions", "guardian_review", "user"):
                self.thread_source = source

    def observe(self, message):
        if isinstance(message, dict):
            self.observe_metadata(message.get("client_metadata"))
            self.record("metadata")

    def opened(self, direction, socket):
        if direction == "upstream":
            self.upstream = socket
        else:
            self.downstream = socket
        self.record(direction + "_opened")

    def message(self, direction):
        self.counts[direction] += 1
        count = self.counts[direction]
        # First activity and exponentially spaced snapshots bound per-message logging.
        if count & (count - 1) == 0:
            self.record("activity")

    def failed(self, error):
        self.outcome = "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
        name = type(error).__name__
        self.error_type = name if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,80}", name) else "unknown"

    def closed(self):
        self.record("closed")

    def record(self, event):
        category = self.role
        if self.thread_source == "composer_predictions" or self.ids["prediction_source_thread_id"] != "unknown":
            category = "prediction"
        elif category == "unknown" and self.request_kind == "prewarm":
            category = "prewarm"
        row = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event,
               "connection_id": self.connection_id, **self.ids, "category": category,
               "role": self.role, "request_kind": self.request_kind, "thread_source": self.thread_source,
               "elapsed_seconds": round(time.monotonic() - self.started, 3), **self.counts}
        if event == "closed":
            row.update(outcome=self.outcome, error_type=self.error_type)
            for direction, socket in (("upstream", self.upstream), ("downstream", self.downstream)):
                code = socket.close_code if socket is not None else None
                row[direction + "_close_code"] = code if type(code) is int and 0 <= code <= 65535 else "unknown"
        self.logger.info(json.dumps(row, ensure_ascii=True))



class Bridge:
    def __init__(self, state, proxy):
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(state / "cache.sqlite3")
        self.db.execute("CREATE TABLE IF NOT EXISTS files (account TEXT, digest TEXT, file_id TEXT, created REAL, PRIMARY KEY(account,digest))")
        # Keep the four-column cache compatible with the previous rollback build.
        self.db.execute("CREATE TABLE IF NOT EXISTS file_expiry (file_id TEXT PRIMARY KEY, expires_at REAL NOT NULL)")
        self.db.commit()
        self.proxy = proxy
        self.locks = weakref.WeakValueDictionary()
        self.upload_slots = asyncio.Semaphore(3)
        self.file_check_slots = asyncio.Semaphore(3)
        self.session = None
        self.websocket_session = None
        self.websocket_slots_used = 0
        self.connection_diagnostics = None

    def proxy_for(self, target):
        return system_proxy(target) if self.proxy == 'system' else self.proxy

    def diagnostic_proxy(self, target=ROOT):
        try:
            return self.proxy_for(target)
        except (ValueError, OSError):
            return None

    async def lifecycle(self, app):
        trace = aiohttp.TraceConfig()
        trace.on_request_end.append(self.log_handshake_response)
        self.session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=HTTP_CONNECTION_LIMIT),
            timeout=aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT, sock_connect=CONNECT_TIMEOUT),
            auto_decompress=False, trust_env=False,
            skip_auto_headers={"Accept-Encoding"})
        self.websocket_session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=WEBSOCKET_CONNECTION_LIMIT),
            timeout=aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT, sock_connect=CONNECT_TIMEOUT),
            auto_decompress=False, trust_env=False,
            skip_auto_headers={"Accept-Encoding"}, trace_configs=[trace])
        try:
            yield
        finally:
            await self.websocket_session.close()
            await self.session.close()
            self.db.close()

    async def log_handshake_response(self, session, context, params):
        response = params.response
        request_headers = response.request_info.headers
        if request_headers.get("Upgrade", "").lower() != "websocket" or response.status == 101:
            return
        raw = bytearray()
        read_error = None
        try:
            async with asyncio.timeout(5):
                while len(raw) <= HANDSHAKE_LOG_LIMIT:
                    chunk = await response.content.read(HANDSHAKE_LOG_LIMIT + 1 - len(raw))
                    if not chunk:
                        break
                    raw.extend(chunk)
        except (TimeoutError, aiohttp.ClientError) as error:
            read_error = type(error).__name__
        text = raw[:HANDSHAKE_LOG_LIMIT].decode("utf-8", errors="replace")
        for name in ("Authorization", "Cookie", "ChatGPT-Account-Id", "Sec-WebSocket-Key"):
            value = request_headers.get(name)
            if value:
                text = text.replace(value, "[redacted]")
                if name == "Authorization":
                    text = text.replace(value.removeprefix("Bearer "), "[redacted]")
        text = re.sub(r"(?i)Bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [redacted]", text)
        text = re.sub(r"https?://[^\s\"<>]+", "[URL redacted]", text)
        headers = {k: v for k, v in response.headers.items() if k.lower() in {
            "server", "date", "content-type", "content-encoding", "cf-ray", "cf-mitigated",
            "x-request-id", "openai-request-id", "retry-after", "www-authenticate"}}
        emit("websocket_handshake_response", status=response.status, headers=headers,
             body=text, body_truncated=len(raw) > HANDSHAKE_LOG_LIMIT, body_read_error=read_error)

    def repair_message(self, stage, reason, status=None):
        # Keep only bridge-defined labels. Remote strings may contain credentials
        # or instructions and must never enter the copyable repair prompt.
        incident = uuid.uuid4().hex[:12]
        try:
            with self.db:
                self.db.execute("CREATE TABLE IF NOT EXISTS repair_incidents ("
                                "id TEXT PRIMARY KEY, created REAL, revision TEXT, "
                                "stage TEXT, reason TEXT, http_status INTEGER)")
                self.db.execute("INSERT INTO repair_incidents VALUES (?,?,?,?,?,?)",
                                (incident, time.time(), REVISION, stage, reason, status))
        except sqlite3.Error as exc:
            emit("repair_record_failed", incident_id=incident, error_type=type(exc).__name__)
        emit("protocol_mismatch", incident_id=incident, stage=stage, reason=reason, status=status)
        return (f"图片桥接可能与当前接口不兼容（{stage}，{reason}）。\n"
                "请复制以下指令，在新聊天中发送给 Codex：\n"
                "请根据 https://github.com/Ricardo9527/codex-fileid-bridge 的 MAINTENANCE.md "
                f"诊断并修复本机图片桥接（诊断编号 {incident}，版本 {REVISION}，{stage}，{reason}）。"
                "保留已有缓存及个人网络配置，先备份，隔离验证通过后恢复服务。")

    async def api_json(self, stage, url, headers, body):
        try:
            async with self.session.post(url, headers=headers, json=body,
                                         proxy=self.proxy_for(url), allow_redirects=False,
                                         timeout=aiohttp.ClientTimeout(total=90, connect=CONNECT_TIMEOUT,
                                                                      sock_connect=CONNECT_TIMEOUT)) as response:
                raw = await response.read()
                if response.status != 200:
                    raise UploadError(f"{stage}: HTTP {response.status}: {safe_error(raw.decode(errors='replace'))}",
                                      response.status, response.headers)
                try:
                    result = json.loads(raw)
                except ValueError as exc:
                    raise UploadError(f"{stage}: expected JSON, received an unreadable response") from exc
                if not isinstance(result, dict):
                    raise ProtocolMismatch(self.repair_message(stage, "响应结构应为 JSON 对象", 200), 400)
                if result.get("error") or result.get("status") in ("failed", "error", "failure"):
                    raise UploadError(f"{stage}: file service reported a failure")
                return result
        except (aiohttp.ClientError, TimeoutError, OSError) as error:
            raise self.upload_transport_error(stage, error, target=url) from error

    def upload_transport_error(self, stage, error, *, target=ROOT):
        cause = getattr(error, "os_error", None)
        emit("upload_stage_failed", stage=stage, error_type=type(error).__name__,
             os_error_type=type(cause).__name__ if cause is not None else None,
             os_errno=getattr(cause, "errno", None))
        detail = connection_failure_message(error, self.diagnostic_proxy(target), target) or safe_error(str(error)) or type(error).__name__
        return UploadError(f"图片上传失败（{stage}）：{detail}", 504 if isinstance(error, TimeoutError) else 502)

    def remember_expiration(self, file_id, metadata):
        value = metadata.get("expiration_time")
        if value is None:
            return
        expiration = datetime.fromisoformat(value)
        if expiration.tzinfo is None:
            raise ValueError("File expiration_time must include a timezone")
        self.db.execute("INSERT INTO file_expiry VALUES (?,?) ON CONFLICT(file_id) DO UPDATE SET expires_at=excluded.expires_at",
                        (file_id, expiration.timestamp()))
        self.db.commit()

    def cached_reference(self, key):
        return self.db.execute(
            "SELECT f.file_id, COALESCE(e.expires_at, f.created + ?) "
            "FROM files f LEFT JOIN file_expiry e ON e.file_id=f.file_id "
            "WHERE f.account=? AND f.digest=?", (FILE_TTL_SECONDS, *key)).fetchone()

    async def upload(self, data, mime, headers, digest):
        auth = {k: v for k, v in headers.items()
                if k.lower() in {"authorization", "chatgpt-account-id", "originator"}}
        auth["User-Agent"] = "Mozilla/5.0"
        auth["Accept-Encoding"] = "identity"
        extension = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}.get(mime, "img")
        name = f"codex-image-{digest[:16]}.{extension}"
        result = await self.api_json("create_file", ROOT + "/backend-api/files", auth,
                                    {"file_name": name, "file_size": len(data), "use_case": "codex",
                                     "timezone_offset_min": int(time.localtime().tm_gmtoff / -60),
                                     "reset_rate_limits": False})
        for field in ("file_id", "upload_url"):
            if not isinstance(result.get(field), str) or not result[field].strip():
                raise ProtocolMismatch(self.repair_message("create_file", f"缺少或无法识别 {field}", 200), 400)
        file_id = result["file_id"]
        try:
            url = urljoin(ROOT, result["upload_url"])
            parsed = urlparse(url)
            if "estuary" in parsed.path and not parsed.path.endswith("/estuary/upload_content_bytes"):
                url = parse_qs(parsed.query)["upload_url"][0]
                parsed = urlparse(url)
        except (KeyError, ValueError) as exc:
            raise ProtocolMismatch(self.repair_message("create_file", "上传地址结构异常", 200), 400) from exc
        if parsed.scheme != "https" or not (parsed.hostname == "chatgpt.com" or (parsed.hostname or "").endswith(".oaiusercontent.com")):
            raise UploadError("create_file returned an unrecognized upload destination")
        started = time.monotonic()
        if parsed.path.endswith("/estuary/upload_content_bytes"):
            if parsed.hostname != "chatgpt.com":
                raise UploadError("Authenticated upload must stay on chatgpt.com")
            form = aiohttp.FormData()
            form.add_field("file", data, filename=name, content_type=mime)
            method, upload_headers, body = "POST", auth, form
        else:
            method, upload_headers, body = "PUT", {
                "User-Agent": "Mozilla/5.0", "Content-Type": mime,
                "x-ms-blob-type": "BlockBlob", "x-ms-version": "2020-04-08",
                "x-ms-blob-content-type": mime}, data
        try:
            async with self.session.request(method, url, data=body, headers=upload_headers,
                                            proxy=self.proxy_for(url), allow_redirects=False,
                                            timeout=aiohttp.ClientTimeout(total=600, connect=CONNECT_TIMEOUT,
                                                                         sock_connect=CONNECT_TIMEOUT)) as response:
                raw = await response.read()
                if not 200 <= response.status < 300:
                    raise UploadError(f"upload_bytes: HTTP {response.status}: {safe_error(raw.decode(errors='replace'))}",
                                      response.status, response.headers)
        except (aiohttp.ClientError, TimeoutError, OSError) as error:
            raise self.upload_transport_error("upload_bytes", error, target=url) from error
        finalized = await self.api_json("finalize_file", ROOT + "/backend-api/files/" + quote(file_id, safe="") + "/uploaded", auth, {})
        # Prefer the final response if it provides a newer server deadline.
        self.remember_expiration(file_id, finalized if finalized.get("expiration_time") is not None else result)
        emit("uploaded", bytes=len(data), seconds=round(time.monotonic()-started, 3), host=parsed.hostname)
        return file_id

    async def reference(self, data, mime, headers, *, cache_only=False):
        account_id = headers.get("ChatGPT-Account-Id", "")
        if not account_id or not headers.get("Authorization", "").startswith("Bearer "):
            raise UploadError("ChatGPT account authentication is required for file upload")
        account = hashlib.sha256(account_id.encode()).hexdigest()
        digest = hashlib.sha256(data).hexdigest()
        key = (account, digest)
        if cache_only:
            row = self.cached_reference(key)
            if row and time.time() < row[1]:
                return row[0], True
            raise FileReferenceError("图片桥接：预测所需图片缓存缺失或已到期，本次预测已停止；正式消息可正常上传。")
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            row = self.cached_reference(key)
            if row and time.time() < row[1]:
                return row[0], True
            async with self.upload_slots:
                # New uploads use the pre-create timestamp for the seven-day
                # fallback so transfer time cannot extend the server lifetime.
                created = time.time()
                file_id = await self.upload(data, mime, headers, digest)
            self.db.execute("INSERT INTO files VALUES (?,?,?,?) ON CONFLICT(account,digest) "
                            "DO UPDATE SET file_id=excluded.file_id, created=excluded.created", (*key, file_id, created))
            if row and row[0] != file_id:
                self.db.execute("DELETE FROM file_expiry WHERE file_id=?", (row[0],))
            self.db.commit()
            if row:
                emit("file_cache_refreshed", reason="expired_before_request")
            return file_id, False

    async def rewrite(self, raw, headers, transport, *, diagnostic=None, references=None, on_progress=None):
        obj = msgspec.json.decode(raw)
        if not isinstance(obj, dict):
            raise UploadError("Model request must be a JSON object", 400)
        trace_call(diagnostic, "observe", obj)
        if references is None:
            references = FileReferences()
        references.observe(obj, headers)
        images = []
        # Only model-visible image slots; tool schemas and arbitrary metadata are data.
        model_input = obj.get("input", [])
        for item in model_input if isinstance(model_input, list) else []:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == "input_image":
                content = [item]
            elif kind == "message" or "role" in item:
                content = item.get("content", [])
            elif kind in ("function_call_output", "custom_tool_call_output"):
                content = item.get("output", [])
            else:
                continue
            for value in content if isinstance(content, list) else []:
                if isinstance(value, dict):
                    if value.get("type") == "input_image" and isinstance(value.get("file_id"), str):
                        references.add(value["file_id"])
                    url = value.get("image_url")
                    if value.get("type") == "input_image" and isinstance(url, str) and url.startswith("data:image/"):
                        images.append(value)
        started = time.monotonic()
        async def replace(value):
            metadata, encoded = value["image_url"].split(",", 1)
            if not metadata.endswith(";base64"):
                raise UploadError("Unsupported image data URL encoding")
            mime = metadata[5:-7]
            data = base64.b64decode(encoded, validate=True)
            file_id, cached = await self.reference(data, mime, headers, cache_only=references.prediction)
            del value["image_url"]
            value["file_id"] = file_id
            return file_id, cached

        tasks = [asyncio.create_task(replace(value)) for value in images]
        batch = asyncio.gather(*tasks)
        try:
            if on_progress is not None and tasks:
                # Ping/Pong is consumed below the native client's idle timer.
                # An honest, namespaced progress event resets that timer without
                # inventing a model response, response ID, or assistant output.
                while not batch.done():
                    done, _ = await asyncio.wait([batch], timeout=WS_HEARTBEAT_INTERVAL)
                    if not done and any(not task.done() for task in tasks):
                        progress = {"type": "codex.file_upload.progress", "stage": "preparing_images",
                                    "image_references_total": len(tasks),
                                    "completed_image_references": sum(t.done() and not t.cancelled() and t.exception() is None for t in tasks),
                                    "elapsed_seconds": round(time.monotonic() - started, 1)}
                        await on_progress(progress)
                        emit("upload_preparation_progress", **{k: v for k, v in progress.items() if k != "type"})
            results = await batch
        except BaseException:
            # A rejected/cancelled batch must not leave uploads running after
            # its request has ended. Preserve the original error for Codex.
            for task in tasks:
                task.cancel()
            batch.cancel()
            await asyncio.gather(batch, return_exceptions=True)
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
        references.update(file_id for file_id, _ in results)
        emit("request", transport=transport, before_bytes=len(raw), after_bytes=len(body),
             images=len(images), cached=sum(cached for _, cached in results),
             preparation_seconds=round(time.monotonic()-started, 3),
             continuation=bool(obj.get("previous_response_id")))
        return body, references

    def file_error(self, event):
        # Inspect structured errors only, never assistant text or tool output.
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "response.failed":
            response = event.get("response")
            if not isinstance(response, dict):
                return
            error = response.get("error")
        elif kind in (None, "error"):
            error = event.get("error")
        else:
            return
        if not isinstance(error, dict):
            return
        if (error.get("code") in ("unknown_parameter", "unsupported_parameter")
                and re.fullmatch(r"(?:input(?:\[\d+\]|\.\d+)(?:\.(?:content|output)(?:\[\d+\]|\.\d+))?\.)?file_id",
                                 str(error.get("param", "")))):
            return error, "unsupported_image_reference"
        message = error.get("message")
        if not isinstance(message, str):
            return
        normalized = message.lower().replace("`", "").replace('"', "").replace("'", "")
        if "unknown file_id" in normalized:
            reason = "upstream_unknown_file_id"
        elif "failed to download file" in normalized:
            reason = "upstream_file_download_failed"
        else:
            return
        return error, reason

    def invalidation_targets(self, error, ids):
        # Whole tokens only: file_1 must not match file_10. A named foreign ID
        # must never be replaced by an arbitrary ID from this request.
        named = set(re.findall(r"(?<![\w-])file[-_][A-Za-z0-9_-]+(?![\w-])", error["message"])) - {"file_id"}
        if isinstance(error.get("file_id"), str):
            named.add(error["file_id"])
        if named:
            return ids.intersection(named)
        return set()

    def invalidate_ids(self, ids, targets, reason):
        for file_id in targets:
            self.db.execute("DELETE FROM files WHERE file_id=?", (file_id,))
            self.db.execute("DELETE FROM file_expiry WHERE file_id=?", (file_id,))
        self.db.commit()
        emit("file_cache_invalidated", entries=len(targets), reason=reason)
        ids.difference_update(targets)
        return True

    def invalidate_error(self, event, ids):
        parsed = self.file_error(event)
        if not parsed or not ids or getattr(ids, "prediction", False):
            return
        error, reason = parsed
        targets = self.invalidation_targets(error, ids)
        if targets:
            return self.invalidate_ids(ids, targets, reason)

    async def file_presence(self, file_id, headers, *, diagnostic=None):
        context = diagnostic or {}
        auth = {k: v for k, v in headers.items()
                if k.lower() in {"authorization", "chatgpt-account-id", "originator"}}
        auth.update({"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"})
        # Retain three concurrent checks, separately from long-running uploads.
        # The timeout below starts only once this individual query gets a slot.
        async with self.file_check_slots:
            try:
                async with self.session.get(ROOT + "/backend-api/files/" + quote(file_id, safe=""),
                        headers=auth, proxy=self.proxy_for(ROOT), allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=CONNECT_TIMEOUT)) as response:
                    raw = await response.read()
                    if response.status not in (200, 404):
                        emit("file_reference_check_failed", **context, status=response.status,
                             upstream_request_id=response.headers.get("x-request-id"))
                        return f"http_{response.status}"
                    obj = msgspec.json.decode(raw)
                    if response.status == 404 and isinstance(obj, dict) and obj.get("detail") == "File not found":
                        return "missing"
                    if response.status == 200 and isinstance(obj, dict) and obj.get("id") == file_id:
                        self.remember_expiration(file_id, obj)
                        return "present"
                    emit("file_reference_check_failed", **context, status=response.status,
                         upstream_request_id=response.headers.get("x-request-id"))
                    return "http_404" if response.status == 404 else "invalid_response"
            except TimeoutError as error:
                emit("file_reference_check_failed", **context, error_type=type(error).__name__)
                return "timeout"
            except aiohttp.ClientError as error:
                cause = getattr(error, "os_error", None)
                emit("file_reference_check_failed", **context, error_type=type(error).__name__,
                     os_error_type=type(cause).__name__ if cause is not None else None,
                     os_errno=getattr(cause, "errno", None))
                return "network_" + type(error).__name__
            except ValueError as error:
                emit("file_reference_check_failed", **context, error_type=type(error).__name__)
                return "invalid_response"

    async def handle_file_error(self, event, ids, headers, *, on_progress=None, http_status=None):
        parsed = self.file_error(event)
        if not parsed or not ids:
            return event
        error, reason = parsed
        if reason == "unsupported_image_reference":
            if http_status not in (None, 400, 422) or getattr(ids, "prediction", False):
                return event
            return terminal_file_event(self.repair_message("input_image", "模型接口明确拒绝 file_id 参数", http_status))
        diagnostic = {"incident_id": uuid.uuid4().hex[:12],
                      "thread_id": trace_id(headers.get("thread-id")),
                      "upstream_error": {"message": safe_error(error["message"]),
                                         "code": error.get("code"), "type": error.get("type")}}
        if getattr(ids, "prediction", False):
            detail = "预测图片引用失效，本次预测已停止；共享缓存保持不变。"
            diagnostic.update(stage="prediction_reference", checked=0, total=len(ids))
        elif self.invalidate_error(event, ids):
            return event
        else:
            candidates = sorted(ids)
            emit("file_reference_check_started", images=len(candidates))
            tasks = [asyncio.create_task(self.file_presence(fid, headers, diagnostic={
                "incident_id": diagnostic["incident_id"],
                "reference_hash": hashlib.sha256(fid.encode()).hexdigest()[:12]})) for fid in candidates]
            batch = asyncio.gather(*tasks)
            started = time.monotonic()
            try:
                while not batch.done():
                    done, _ = await asyncio.wait([batch], timeout=WS_HEARTBEAT_INTERVAL)
                    if not done:
                        progress = {"type": "codex.file_reference_check.progress",
                                    "stage": "checking_file_references", "total": len(tasks),
                                    "completed": sum(t.done() and not t.cancelled() for t in tasks),
                                    "elapsed_seconds": round(time.monotonic() - started, 1)}
                        if on_progress is not None:
                            await on_progress(progress)
                        emit("file_reference_check_progress", **{k: v for k, v in progress.items() if k != "type"})
                results = await batch
            except BaseException:
                for task in tasks:
                    task.cancel()
                batch.cancel()
                await asyncio.gather(batch, return_exceptions=True)
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            missing = {fid for fid, status in zip(candidates, results) if status == "missing"}
            failures = Counter(status for status in results if status not in ("present", "missing"))
            unknown = sum(failures.values())
            emit("file_reference_check_finished", checked=len(candidates), present=results.count("present"),
                 missing=len(missing), unknown=unknown)
            if missing:
                self.invalidate_ids(ids, missing, "confirmed_file_not_found")
                if not unknown:
                    return event
            diagnostic.update(stage="metadata_query" if unknown else "model_reference_rejection",
                              total=len(candidates), checked=len(results), present=results.count("present"),
                              missing=len(missing), failed=unknown, failure_reasons=dict(failures),
                              failed_references=[{"reference_hash": hashlib.sha256(fid.encode()).hexdigest()[:12],
                                                  "reason": status}
                                  for fid, status in zip(candidates, results) if status not in ("present", "missing")])
            if unknown:
                reasons = []
                for status, count in sorted(failures.items()):
                    if status.startswith("http_"):
                        label = "查询接口返回 HTTP " + status.removeprefix("http_")
                    elif status.startswith("network_"):
                        label = "经代理查询连接失败" if self.diagnostic_proxy() else "查询连接失败"
                    else:
                        label = {"timeout": "查询超时", "invalid_response": "查询返回格式异常",
                                 "unknown": "查询未取得结论"}[status]
                    reasons.append(f"{count} 项{label}")
                action = ("请检查登录状态后重试。" if "http_401" in failures else
                          "查询接口限流，请稍后重试。" if "http_429" in failures else
                          "请检查或切换当前代理节点后重试。" if self.diagnostic_proxy() and any(k.startswith('network_') for k in failures)
                          else "请重试当前消息。")
                detail = (f"文件状态查询失败：{'; '.join(reasons)}。\n"
                          f"已检查 {len(results)}/{len(candidates)} 项：{results.count('present')} 项可查询，"
                          f"{len(missing)} 项确认不存在。已保留成功结果和可查询项缓存。{action}")
            else:
                detail = (f"模型接口拒绝图片引用；文件状态查询已完成，{len(candidates)}/{len(candidates)} 项文件均可查询。\n"
                          "具体拒绝原因尚未由上游返回，缓存已保留。请重试当前消息；持续失败可凭诊断编号继续定位。")
        emit("file_reference_resolution_failed", **diagnostic)
        # The shipped Codex client treats invalid_prompt as terminal on HTTP/SSE
        # and WebSocket, instead of hiding this behind repeated disconnects.
        return terminal_file_event("图片桥接：" + detail + "\n诊断编号：" + diagnostic["incident_id"])

    async def health(self, request):
        return web.json_response({"status": "ok", "version": 2,
                                  "proxy_mode": "system" if self.proxy == "system" else "manual" if self.proxy else "direct",
                                  "proxy_active": bool(self.diagnostic_proxy()), "revision": REVISION, "image_transport": "file_id",
                                  "json_parser": "msgspec", "json_parser_version": msgspec.__version__,
                                  "input_limit_bytes": LIMIT, "websocket_text_storage": "utf8_bytes",
                                  "aiohttp_version": aiohttp.__version__,
                                  "http_connection_limit": HTTP_CONNECTION_LIMIT,
                                  "websocket_connection_limit": WEBSOCKET_CONNECTION_LIMIT,
                                  "http_header_timeout_seconds": HTTP_HEADER_TIMEOUT,
                                  "http_read_idle_timeout_seconds": HTTP_READ_IDLE_TIMEOUT,
                                  "upload_activity_interval_seconds": WS_HEARTBEAT_INTERVAL,
                                  "file_ttl_seconds": FILE_TTL_SECONDS,
                                  "websocket_slots_used": self.websocket_slots_used,
                                  "cached_files": self.db.execute("SELECT COUNT(*) FROM files").fetchone()[0]})

    async def route(self, request):
        if request.headers.get("Origin") is not None:
            raise web.HTTPForbidden(text="Browser requests are not supported")
        if not request.path.startswith(PREFIX + "/"):
            raise web.HTTPNotFound()
        try:
            if request.headers.get("Upgrade", "").lower() == "websocket":
                return await self.websocket(request)
            return await self.http(request)
        except asyncio.CancelledError:
            emit("request_cancelled", transport="websocket" if request.headers.get("Upgrade", "").lower() == "websocket" else "http")
            raise
        except aiohttp.WSServerHandshakeError as error:
            # Preserve 401/403/429/426 so Codex can refresh auth, back off, or
            # select HTTP using its own transport policy.
            headers = {k: v for k, v in error.headers.items()
                       if k.lower() in {"www-authenticate", "retry-after", "x-request-id"}}
            emit("websocket_handshake_rejected", status=error.status)
            return web.json_response({"error": {"message": error.message}}, status=error.status, headers=headers)
        except ProtocolMismatch as error:
            return web.json_response(terminal_file_event(str(error))["response"], status=400)
        except UploadError as error:
            emit("upload_failed", status=error.status, detail=safe_error(str(error)))
            detail = {"type": "file_id_bridge_error", "message": safe_error(str(error))}
            if isinstance(error, FileReferenceError):
                detail["code"] = "invalid_prompt"
            return web.json_response({"error": detail},
                                     status=error.status, headers=error.headers)
        except HttpUpstreamTimeout as error:
            emit("upstream_http_timeout", stage=error.stage)
            return web.json_response({"error": {"type": "file_id_bridge_error", "message": str(error)}}, status=504)
        except TimeoutError as error:
            emit("upstream_connect_timeout")
            message = connection_failure_message(error, self.diagnostic_proxy()) or "Upstream connection timed out"
            return web.json_response({"error": {"type": "upstream_network_error", "message": message}}, status=504)
        except (ValueError, aiohttp.ClientError, OSError) as error:
            # aiohttp exceptions may include a signed upload URL.
            network_message = connection_failure_message(error, self.diagnostic_proxy())
            message = network_message or safe_error(str(error))
            emit("request_failed", error_type=type(error).__name__, detail=message)
            return web.json_response({"error": {"type": "upstream_network_error" if network_message else "file_id_bridge_error", "message": message}}, status=502)

    async def http(self, request):
        raw = await request.read()
        ids = set()
        changed = False
        original_raw = None
        if raw and request.content_type == "application/json":
            encoding = request.headers.get("Content-Encoding", "identity")
            if encoding == "zstd":
                with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw)) as reader:
                    raw = reader.read(LIMIT + 1 if LIMIT else -1)
                if LIMIT and len(raw) > LIMIT:
                    raise UploadError("Decompressed request exceeds local size limit", 413)
            elif encoding != "identity":
                raise UploadError("Unsupported content encoding: " + encoding)
            original_raw = raw
            raw, ids = await self.rewrite(raw, request.headers, "http")
            changed = True
        headers = forward_headers(request.headers, body_changed=changed)
        headers["Accept-Encoding"] = "identity"
        for attempt in range(2):
            try:
                async with asyncio.timeout(HTTP_HEADER_TIMEOUT):
                    upstream = await self.session.request(
                        request.method, ROOT + request.raw_path, headers=headers,
                        data=raw or None, proxy=self.proxy_for(ROOT), allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT,
                            sock_connect=CONNECT_TIMEOUT, sock_read=HTTP_READ_IDLE_TIMEOUT))
            except aiohttp.ConnectionTimeoutError:
                raise
            except TimeoutError as error:
                raise HttpUpstreamTimeout("response headers") from error
            async with upstream:
                if upstream.status >= 400:
                    try:
                        error_body = await upstream.read()
                    except TimeoutError as error:
                        raise HttpUpstreamTimeout("error response body") from error
                    # The backend also labels JSON errors application/octet-stream
                    # and returns plain-text Unknown file_id errors. Parse the body
                    # of failed HTTP responses independently of its Content-Type.
                    try:
                        event = json.loads(error_body)
                    except ValueError:
                        event = {"error": {"message": error_body.decode(errors="replace")}}
                    before = set(ids)
                    handled = await self.handle_file_error(event, ids, request.headers, http_status=upstream.status)
                    if handled is not event:
                        return web.json_response(handled["response"], status=400)
                    invalidated = before != ids
                    if invalidated and upstream.status in (400, 404) and attempt == 0:
                        # This input was explicitly rejected before a response
                        # stream started. Retry it once with newly uploaded IDs.
                        emit("file_reference_retry", status=upstream.status, attempt=1)
                        raw, ids = await self.rewrite(original_raw, request.headers, "http")
                        continue
                    return web.Response(status=upstream.status, body=error_body, headers=forward_headers(upstream.headers))
                if ids and upstream.content_type == "application/json":
                    try:
                        body = await upstream.read()
                    except TimeoutError as error:
                        raise HttpUpstreamTimeout("JSON response body") from error
                    try:
                        event = msgspec.json.decode(body)
                    except ValueError:
                        emit("upstream_json_error_unparsed")
                    else:
                        handled = await self.handle_file_error(event, ids, request.headers)
                        if handled is not event:
                            return web.json_response(handled["response"], status=400)
                    return web.Response(status=upstream.status, body=body, headers=forward_headers(upstream.headers))
                response = web.StreamResponse(status=upstream.status, headers=forward_headers(upstream.headers))
                await response.prepare(request)
                async def check_progress(event):
                    try:
                        async with asyncio.timeout(WS_CLOSE_TIMEOUT):
                            await response.write(b"data: " + msgspec.json.encode(event) + b"\n\n")
                    except TimeoutError as error:
                        raise DownstreamWriteTimeout("Timed out writing file-reference progress to client") from error
                pending = b""
                first_sse_frame = True
                received_body = False
                try:
                    async for chunk in upstream.content.iter_chunked(65536):
                        received_body = True
                        # The backend also sends HTTP-200 SSE errors without a
                        # Content-Type header (aiohttp reports octet-stream).
                        # Inspect event data by framing, not the MIME label.
                        if ids or pending:
                            pending += chunk
                            while True:
                                # CRLF is one terminator, including mixed/fragmented line endings.
                                separator = re.search(rb"(?:\r\n|\r(?!\n)|\n){2}", pending)
                                if separator is None:
                                    break
                                original_frame = pending[:separator.end()]
                                event_bytes, pending = pending[:separator.start()], pending[separator.end():]
                                if first_sse_frame:
                                    event_bytes = event_bytes.removeprefix(b"\xef\xbb\xbf")
                                    first_sse_frame = False
                                data = b"\n".join(line[5:].lstrip(b" ") for line in event_bytes.splitlines() if line.startswith(b"data:"))
                                if data and data != b"[DONE]":
                                    try:
                                        event = json.loads(data)
                                    except ValueError:
                                        emit("upstream_sse_event_unparsed")
                                    else:
                                        handled = await self.handle_file_error(event, ids, request.headers,
                                                                              on_progress=check_progress)
                                        if handled is not event:
                                            await response.write(b"data: " + msgspec.json.encode(handled) + b"\n\n")
                                            await response.write_eof()
                                            return response
                                await response.write(original_frame)
                        else:
                            await response.write(chunk)
                    if pending:
                        await response.write(pending)
                    await response.write_eof()
                except DownstreamWriteTimeout as error:
                    emit("downstream_write_timeout", stage="file_reference_progress", detail=str(error))
                    if request.transport is not None:
                        request.transport.close()
                except TimeoutError:
                    emit("upstream_http_timeout", stage="body idle" if received_body else "first body byte")
                    # The HTTP status is already on the wire; terminate this stream.
                    if request.transport is not None:
                        request.transport.close()
                except aiohttp.ClientConnectionResetError as error:
                    emit("downstream_closed", transport="http", detail=str(error))
                except (aiohttp.ClientError, OSError) as error:
                    # Headers have already been sent. A second HTTP response would
                    # corrupt the stream; terminate it and let Codex handle retry.
                    emit("upstream_stream_failed", error_type=type(error).__name__, detail=safe_error(str(error)))
                    if request.transport is not None:
                        request.transport.close()
                return response

    async def websocket(self, request):
        self.websocket_slots_used += 1
        diagnostic = None
        if self.connection_diagnostics is not None:
            try:
                diagnostic = self.connection_diagnostics.start(request.headers)
            except Exception:
                pass
        try:
            return await self.relay_websocket(request, diagnostic=diagnostic)
        except BaseException as error:
            trace_call(diagnostic, "failed", error)
            raise
        finally:
            trace_call(diagnostic, "closed")
            self.websocket_slots_used -= 1
            emit("websocket_slot_released", slots_used=self.websocket_slots_used)

    async def relay_websocket(self, request, *, diagnostic=None):
        headers = forward_headers(request.headers)
        # Keep rejected handshake bodies readable for bounded diagnostic logging.
        headers["Accept-Encoding"] = "identity"
        async def connect():
            # Bound the complete upgrade, including waiting for response headers.
            async with asyncio.timeout(CONNECT_TIMEOUT):
                return await self.websocket_session.ws_connect(ROOT + request.raw_path,
                                                               headers=headers, proxy=self.proxy_for(ROOT),
                                                               timeout=aiohttp.ClientWSTimeout(ws_close=WS_CLOSE_TIMEOUT),
                                                               compress=15, heartbeat=WS_HEARTBEAT_INTERVAL,
                                                               max_msg_size=LIMIT, autoclose=False)
        async with await connect() as upstream:
            emit("websocket_opened", slots_used=self.websocket_slots_used)
            trace_call(diagnostic, "opened", "upstream", upstream)
            downstream = web.WebSocketResponse(max_msg_size=LIMIT, compress=True, autoclose=False,
                                               timeout=WS_CLOSE_TIMEOUT, decode_text=False)
            # Session routing metadata needs to survive the reverse proxy.
            for key, value in upstream._response.headers.items():
                if key.lower().startswith(("x-", "openai-")):
                    downstream.headers[key] = value
                if key.lower() == "x-codex-turn-state":
                    headers[key] = value
            await downstream.prepare(request)
            trace_call(diagnostic, "opened", "downstream", downstream)
            ids = FileReferences()
            upstream_close = {}
            downstream_close = {}
            queued = asyncio.Queue()
            replies = asyncio.Queue()
            pending_bytes = 0
            relay_error = None
            reference_checks_running = False

            async def read_client():
                nonlocal pending_bytes
                while True:
                    msg = await downstream.receive()
                    if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                        trace_call(diagnostic, "message", "client_to_upstream")
                    if msg.type == WSMsgType.TEXT:
                        # Native UTF-8 bytes avoid widening the entire Base64
                        # history when a text message contains non-BMP characters.
                        data = msg.data
                        del msg
                        size = sys.getsizeof(data)
                        if LIMIT and pending_bytes + size > LIMIT:
                            raise UploadError("Pending WebSocket input exceeds buffer limit", 413)
                        pending_bytes += size
                        queued.put_nowait((data, size))
                        del data
                    elif msg.type == WSMsgType.BINARY:
                        raise UploadError("Unexpected binary Codex request")
                    elif msg.type == WSMsgType.ERROR:
                        raise msg.data
                    elif msg.type == WSMsgType.CLOSE:
                        upstream_close.update(code=msg.data, message=msg.extra.encode())
                        return
                    elif msg.type in (WSMsgType.CLOSED, WSMsgType.CLOSING):
                        return

            async def outgoing():
                nonlocal pending_bytes
                async def progress(event):
                    replies.put_nowait((WSMsgType.TEXT, msgspec.json.encode(event).decode()))
                while True:
                    data, size = await queued.get()
                    try:
                        body, _ = await self.rewrite(data, request.headers, "websocket", diagnostic=diagnostic,
                                                     references=ids, on_progress=progress)
                        await upstream.send_str(body.decode())
                    finally:
                        pending_bytes -= size
                        del data

            async def read_upstream():
                while True:
                    msg = await upstream.receive()
                    if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                        trace_call(diagnostic, "message", "upstream_to_client")
                    if msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
                        if msg.type == WSMsgType.ERROR:
                            raise msg.data
                        code = msg.data if msg.type == WSMsgType.CLOSE else upstream.close_code
                        code = code if code not in (None, 1005, 1006, 1015) else 1011
                        reason = msg.extra if msg.type == WSMsgType.CLOSE else "upstream disconnected"
                        downstream_close.update(code=code, message=reason.encode())
                        emit("websocket_closed", code=code, reason=safe_error(reason))
                        replies.put_nowait(None)
                        return
                    if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                        replies.put_nowait((msg.type, msg.data))

            async def write_downstream():
                nonlocal reference_checks_running
                async def check_progress(event):
                    try:
                        async with asyncio.timeout(WS_CLOSE_TIMEOUT):
                            await downstream.send_json(event)
                    except TimeoutError as error:
                        raise DownstreamWriteTimeout("Timed out writing file-reference progress to client") from error
                while True:
                    reply = await replies.get()
                    if reply is None:
                        return
                    kind, data = reply
                    if kind == WSMsgType.TEXT:
                        event = json.loads(data)
                        reference_checks_running = bool(self.file_error(event))
                        try:
                            handled = await self.handle_file_error(event, ids, request.headers,
                                                                  on_progress=check_progress)
                        finally:
                            reference_checks_running = False
                        if handled is not event:
                            async with asyncio.timeout(WS_CLOSE_TIMEOUT):
                                await downstream.send_json(handled)
                            downstream_close.update(code=1000, message=b"file reference error")
                            return
                        await downstream.send_str(data)
                        if self.file_error(event):
                            downstream_close.update(code=1000, message=b"file reference rejected")
                            return
                    else:
                        await downstream.send_bytes(data)
                    del reply, data

            client_reader = asyncio.create_task(read_client())
            request_writer = asyncio.create_task(outgoing())
            upstream_reader = asyncio.create_task(read_upstream())
            response_writer = asyncio.create_task(write_downstream())
            tasks = [client_reader, request_writer, upstream_reader, response_writer]
            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                if upstream_reader in done and client_reader not in done:
                    # Stop uploads immediately, even if the client isn't reading.
                    request_writer.cancel()
                    await asyncio.gather(request_writer, return_exceptions=True)
                    # Preserve frames received before CLOSE, including completed.
                    # A stalled client gets the existing close-handshake budget.
                    try:
                        while True:
                            finished, _ = await asyncio.wait(
                                [response_writer, client_reader],
                                timeout=WS_CLOSE_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
                            for task in finished:
                                task.result()
                            if finished:
                                break
                            # Confirmed EOF may arrive with the file error.
                            # Let finite per-file checks finish; client cancel
                            # and bounded progress writes still stop the work.
                            if not reference_checks_running:
                                raise TimeoutError
                    except TimeoutError:
                        emit("downstream_drain_timeout", transport="websocket")
                        downstream_close.update(code=1011, message=b"downstream drain timed out")
            except (UploadError, ValueError, aiohttp.ClientError, aiohttp.WebSocketError, OSError) as error:
                trace_call(diagnostic, "failed", error)
                network_message = connection_failure_message(error, self.diagnostic_proxy())
                message = str(error) if isinstance(error, ProtocolMismatch) else network_message or safe_error(str(error))
                emit("websocket_failed", error_type=type(error).__name__, detail=message)
                relay_error = {"type": "error", "status": getattr(error, "status", 502),
                    "error": {"type": "file_id_bridge_error", "message": message}}
                if isinstance(error, (FileReferenceError, ProtocolMismatch)):
                    relay_error = terminal_file_event(message)
                elif isinstance(error, UploadError):
                    relay_error = {"type": "response.failed", "status": error.status, "response": {"status": "failed", "error": {
                        "type": "file_id_bridge_error", "code": "file_upload_failed", "message": message}}}
                elif network_message:
                    relay_error = {"type": "response.failed", "status": 502, "response": {"status": "failed", "error": {
                        "type": "upstream_network_error", "code": "upstream_connection_failed", "message": message}}}
                downstream_close.update(code=1009 if getattr(error, "status", None) == 413 else 1011,
                                        message=b"file ID bridge failed")
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await upstream.close(**upstream_close)
                try:
                    async with asyncio.timeout(WS_CLOSE_TIMEOUT):
                        if relay_error is not None and not downstream.closed:
                            await downstream.send_json(relay_error)
                        await downstream.close(**downstream_close)
                except TimeoutError:
                    emit("downstream_close_timeout", transport="websocket")
                    if request.transport is not None:
                        request.transport.close()
            return downstream



def configure_file_limit():
    # Raise this process to its inherited hard limit; leave global OS limits alone.
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    emit("file_descriptor_limit", soft="unlimited" if hard == resource.RLIM_INFINITY else hard,
         hard="unlimited" if hard == resource.RLIM_INFINITY else hard)


def make_app(state, proxy, *, diagnostics=None):
    bridge = Bridge(state, proxy)
    bridge.connection_diagnostics = diagnostics
    # Cancel pending pool waits, handshakes and uploads when the caller leaves.
    # Applying this at the factory also covers AppRunner/TestServer users.
    app = web.Application(client_max_size=LIMIT, handler_args={"handler_cancellation": True})
    app.cleanup_ctx.append(bridge.lifecycle)
    app.router.add_get("/health", bridge.health)
    app.router.add_route("*", PREFIX + "/{path:.*}", bridge.route)
    return app


def main(on_listening=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18766)
    network = parser.add_mutually_exclusive_group()
    network.add_argument("--proxy", help="Override the system proxy with an HTTP CONNECT proxy URL")
    network.add_argument("--direct", action="store_true", help="Ignore system proxies")
    parser.add_argument("--state", type=Path, default=Path.home() / ".codex-fileid-bridge")
    parser.add_argument("--trace", action="store_true", help="Record connection IDs and timing in the state directory")
    args = parser.parse_args()
    os.umask(0o077)
    if sys.platform != "win32":
        configure_file_limit()
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    diagnostics = ConnectionDiagnostics(args.state / "connections.jsonl") if args.trace else None
    if not args.direct and args.proxy is None and sys.platform in ("darwin", "win32"):
        args.proxy = "system"
    emit("starting", port=args.port, proxy_mode="system" if args.proxy == "system" else "manual" if args.proxy else "direct")
    web.run_app(make_app(args.state, args.proxy, diagnostics=diagnostics),
                host="127.0.0.1", port=args.port, access_log=None, auto_decompress=False, print=on_listening)


if __name__ == "__main__":
    main()
