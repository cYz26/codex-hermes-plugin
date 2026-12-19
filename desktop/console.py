#!/usr/bin/env python3
"""Persistent loopback web workbench for Hermes self-evolution observability and approvals.

Runs strictly on 127.0.0.1 and reuses either the local LaunchAgent / settings or
the existing Mac SSH receiver configuration. Never calls models or writes to Codex.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import plistlib
import re
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

LOCAL_AGENT = "com.cy.hermes-codex-learning.pilot"
DEFAULT_PORT = 18765
DEFAULT_SSH_CONFIG = Path.home() / "Library/Application Support/HermesLearningSSH/config.json"
HEX64 = re.compile(r"^[a-f0-9]{64}$")
HEX8 = re.compile(r"^[a-f0-9]{8}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ATTEMPT_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
TIMELINE_KINDS = frozenset({"all", "review", "publication", "retry", "update", "recall"})
PUBLICATION_ACTIONS = frozenset({"approve_generic", "approve_similar", "keep_project", "restrict_similar", "rollback", "comment"})
POLICY_MODES = frozenset({"manual", "smart", "autonomous", "tiered", "tiered_dual"})
SESSION_COOKIE = "hermes_console_session"
SESSION_TTL = 30 * 86400
TICKET_TTL = 60


def _validate_abs_path(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value or not Path(value).is_absolute():
        raise ValueError(f"{label} 必须是有效的绝对路径")
    return value


def _validate_skill_name(name: str) -> str:
    if not isinstance(name, str) or not 0 < len(name) <= 4000 or "\x00" in name:
        raise ValueError("请刷新候选列表并核对技能名称")
    return name


class BridgeConsole:
    connection_error = "无法连接学习服务，请检查 Hermes 学习后台是否正常运行"
    mode_label = "本机学习服务"

    def __init__(self, python: str, bridge: str, settings: str):
        self.python = _validate_abs_path(python, "Python")
        self.bridge = _validate_abs_path(bridge, "桥接脚本")
        self.settings = _validate_abs_path(settings, "学习配置")
        self.publication_enabled = True
        self._projects_lock = threading.Lock()
        self._known_projects: set[str] = set()
        self._projects_loaded_at = 0.0

    def command(self, args: list[str]) -> list[str]:
        return [self.python, "-I", "-B", *args]

    def _client(self) -> str:
        return self.bridge

    def _parse_json_stdout(self, stdout: str, returncode: int) -> dict | None:
        text = (stdout or "").strip()
        if not text:
            return None
        try:
            value = json.loads(text)
            return value if isinstance(value, dict) else None
        except ValueError:
            if returncode != 0:
                return None
            # Ignore benign remote shell MOTD lines printed before the JSON object.
            idx = text.find("{")
            while idx != -1:
                try:
                    value = json.loads(text[idx:])
                    if isinstance(value, dict):
                        return value
                except ValueError:
                    pass
                idx = text.find("{", idx + 1)
            return None

    def _format_failure(self, returncode: int, stderr: str) -> str:
        detail = " ".join((stderr or "").strip().splitlines()[:2]).strip()
        detail = re.sub(r"(?i)(Bearer\s+)[\w.\-]+", r"\1[REDACTED]", detail)
        detail = re.sub(r"\b(?:sk-[a-zA-Z0-9_-]{12,}|gh[pousr]_[a-zA-Z0-9_]{16,})", "[REDACTED]", detail)
        if len(detail) > 200:
            detail = detail[:197] + "..."
        if detail:
            return f"{self.connection_error}（exit {returncode}: {detail}）"
        if returncode:
            return f"{self.connection_error}（exit {returncode}）"
        return self.connection_error

    def _run(self, args: list[str], bridge: str | None = None, *, timeout: float = 60, retryable: bool = True,
             stdin: str | None = None) -> dict:
        command = self.command([bridge or self._client(), *args, "--settings", self.settings])
        result = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=timeout)
        value = self._parse_json_stdout(result.stdout, result.returncode)
        if value is None:
            message = self._format_failure(result.returncode, result.stderr)
            print(f"[console] command failed: {message}", file=sys.stderr, flush=True)
            raise RuntimeError(message)
        if result.returncode or value.get("state") == "failed":
            raise RuntimeError(value.get("error") or value.get("reason") or "学习服务未完成本次操作")
        return value

    def _remember_projects(self, projects: list[dict]) -> None:
        paths = {item["path"] for item in projects if isinstance(item, dict) and isinstance(item.get("path"), str)}
        with self._projects_lock:
            self._known_projects = paths
            self._projects_loaded_at = time.monotonic()

    def ensure_authorized_project(self, project: str) -> str:
        _validate_abs_path(project, "项目路径")
        with self._projects_lock:
            known = set(self._known_projects)
            age = time.monotonic() - self._projects_loaded_at
        if project not in known or age > 120:
            data = self.overview()
            known = {item["path"] for item in data.get("projects") or [] if isinstance(item, dict)}
        if project not in known:
            raise ValueError("所选项目不在当前学习服务授权范围内")
        return project

    def overview(self, project: str | None = None) -> dict:
        args = ["console", "overview"]
        if project:
            args.extend(["--project", _validate_abs_path(project, "项目路径")])
        data = self._run(args)
        if isinstance(data.get("projects"), list):
            self._remember_projects(data["projects"])
        return data

    def timeline(self, project: str | None = None, kind: str = "all", limit: int = 30, before: int | None = None) -> dict:
        if kind not in TIMELINE_KINDS:
            raise ValueError("不支持的时间线筛选类型")
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit 必须在 1 到 100 之间")
        args = ["console", "timeline", "--kind", kind, "--limit", str(limit)]
        if project:
            args.extend(["--project", _validate_abs_path(project, "项目路径")])
        if before is not None:
            if not isinstance(before, int) or before < 0:
                raise ValueError("分页游标无效")
            args.extend(["--before", str(before)])
        return self._run(args)

    def _codex_skill_hints(self) -> bool | None:
        try:
            settings = json.loads(Path(self.settings).read_text(encoding="utf-8"))
            enabled = settings.get("learning", {}).get("codex_skill_hints")
        except (OSError, ValueError, AttributeError):
            return None
        return enabled if isinstance(enabled, bool) else None

    def turns(self, project: str | None = None, limit: int = 25) -> dict:
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit 必须在 1 到 100 之间")
        args = ["console", "turns", "--limit", str(limit)]
        if project:
            args.extend(["--project", _validate_abs_path(project, "项目路径")])
        data = self._run(args)
        data["codex_skill_hints"] = self._codex_skill_hints()
        return data

    def knowledge(self, project: str | None = None) -> dict:
        args = ["console", "knowledge"]
        if project:
            args.extend(["--project", _validate_abs_path(project, "项目路径")])
        return self._run(args)

    def digest(self, day: str | None = None) -> dict:
        args = ["console", "digest"]
        if day:
            if not DATE_RE.fullmatch(day):
                raise ValueError("日报日期需为 YYYY-MM-DD 格式")
            args.extend(["--date", day])
        return self._run(args)

    def approvals_list(self, project: str, *, omit_shared_status: bool = False) -> dict:
        args = ["approvals", "list", "--cwd", _validate_abs_path(project, "项目路径")]
        if omit_shared_status:
            args.append("--omit-shared-status")
        return self._run(args)

    def approvals_decide(self, project: str, identifier: str, revision: str, decision: str) -> dict:
        project = self.ensure_authorized_project(project)
        if decision not in {"approve", "reject"} or not HEX8.fullmatch(identifier) or not HEX64.fullmatch(revision):
            raise ValueError("请先查看提案差异，再提交带精确版本的决定")
        return self._run(["approvals", decision, "--cwd", project, "--id", identifier, "--revision", revision], retryable=False)

    def _memory_action_args(self, action, project, identifier, revision, operation):
        project = self.ensure_authorized_project(project)
        if (not HEX8.fullmatch(identifier) or not HEX64.fullmatch(revision)
                or type(operation) is not int or not 0 <= operation < 100):
            raise ValueError("请先核对要讨论的待审条目和版本。")
        return ["approvals", action, "--cwd", project, "--id", identifier, "--revision", revision,
                "--operation", str(operation)]

    def memory_comment(self, project, identifier, revision, operation, comment, request_id):
        args = self._memory_action_args("comment", project, identifier, revision, operation)
        if (not isinstance(comment, str) or not comment.strip() or len(comment) > 2000
                or not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", request_id)):
            raise ValueError("请输入 1 至 2000 字的审批意见，然后重试。")
        return self._run([*args, "--request-id", request_id], retryable=False, stdin=comment)

    def memory_adopt(self, project, identifier, revision, operation, message_id):
        args = self._memory_action_args("adopt", project, identifier, revision, operation)
        if not HEX64.fullmatch(message_id):
            raise ValueError("请选择这条记忆下的一项改写建议。")
        return self._run([*args, "--message-id", message_id], retryable=False)

    def approve_memory_item(self, project, identifier, revision, operation):
        args = self._memory_action_args("approve", project, identifier, revision, operation)
        return self._run(args, retryable=False)

    def approval_history(self, project: str, request_ids: list[str]) -> dict:
        project = self.ensure_authorized_project(project)
        if not 1 <= len(request_ids) <= 20 or any(not HEX64.fullmatch(identifier) for identifier in request_ids):
            raise ValueError("审批请求编号无效")
        args = ["approvals", "history", "--cwd", project]
        for identifier in request_ids:
            args.extend(["--request-id", identifier])
        return self._run(args)

    def approvals_prune(self, project: str, revision: str) -> dict:
        project = self.ensure_authorized_project(project)
        if not HEX64.fullmatch(revision):
            raise ValueError("请先刷新待审队列，再执行重复与过期清理")
        return self._run(["approvals", "prune", "--cwd", project, "--revision", revision, "--apply"], retryable=False)

    def approvals_self_test(self) -> dict:
        return self._run(["approvals", "self-test"], timeout=120, retryable=False)

    def publications_list(self, project: str) -> dict:
        if not self.publication_enabled:
            return {"candidates": [], "decisions": []}
        return self._run(["publication-review", "list", "--cwd", _validate_abs_path(project, "项目路径")])

    def publication_file(self, project: str, name: str, revision: str, file_path: str) -> dict:
        project = self.ensure_authorized_project(project)
        _validate_skill_name(name)
        if not HEX64.fullmatch(revision) or not isinstance(file_path, str) or not file_path or "\x00" in file_path:
            raise ValueError("请选择待审版本清单中的有效文件")
        if not self.publication_enabled:
            raise RuntimeError("当前学习服务未启用通用技能审批")
        return self._run([
            "publication-review", "file", "--cwd", project,
            "--name=" + name, "--revision", revision, "--file=" + file_path,
        ])

    def publication_action(self, project: str, action: str, name: str, revision: str, *, comment=None, request_id=None) -> dict:
        project = self.ensure_authorized_project(project)
        _validate_skill_name(name)
        if action not in PUBLICATION_ACTIONS or not HEX64.fullmatch(revision):
            raise ValueError("请刷新共享候选并核对精确版本")
        if not self.publication_enabled:
            raise RuntimeError("当前学习服务未启用通用技能审批")
        args = ["publication-review", action, "--cwd", project, "--name=" + name, "--revision", revision]
        if comment is not None:
            if action in {"rollback", "restrict_similar"} or not isinstance(comment, str) or not comment.strip() or len(comment) > 2000:
                raise ValueError("审批意见应为 1 至 2000 字。")
            if not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", request_id):
                raise ValueError("审批意见请求标识无效。")
            return self._run([*args, "--comment-stdin", "--request-id", request_id], retryable=False, stdin=comment)
        return self._run(args, retryable=False)

    def publication_policy(self, mode: str | None = None) -> dict:
        args = ["publication-policy"]
        if mode is not None:
            if mode not in POLICY_MODES:
                raise ValueError("共享策略仅支持 manual、smart、autonomous、tiered 或 tiered_dual")
            args.append(mode)
        return self._run(args, retryable=mode is None)

    def retry_preview(self, attempt: str) -> dict:
        if not isinstance(attempt, str) or not ATTEMPT_RE.fullmatch(attempt):
            raise ValueError("重试尝试编号格式无效")
        return self._run(["review-retry", "--attempt", attempt])

    def retry_apply(self, attempt: str) -> dict:
        if not isinstance(attempt, str) or not ATTEMPT_RE.fullmatch(attempt):
            raise ValueError("重试尝试编号格式无效")
        return self._run(["review-retry", "--attempt", attempt, "--apply"], retryable=False)

    def retry_close(self, attempt: str, note: str, evidence: str) -> dict:
        if not isinstance(attempt, str) or not ATTEMPT_RE.fullmatch(attempt):
            raise ValueError("重试尝试编号格式无效")
        for value, message in ((note, "关闭重试记录需要填写简短说明"), (evidence, "关闭重试记录需要填写核对依据")):
            if not isinstance(value, str) or not 1 <= len(value.strip()) <= 500 or "\x00" in value:
                raise ValueError(message)
        return self._run(["review-retry", "--attempt", attempt, "--close-without-retry", "--note", note.strip(),
                          "--evidence", evidence.strip(), "--apply"], retryable=False)

    def approvals_inbox(self, project: str | None = None) -> dict:
        ov = self.overview(project)
        all_projects = ov.get("projects") or []
        if project:
            target_projects = [p for p in all_projects if p["path"] == ov.get("selected_project")]
            if not target_projects and ov.get("selected_project"):
                target_projects = [{"path": ov["selected_project"], "name": Path(ov["selected_project"]).name}]
        else:
            target_projects = [
                p for p in all_projects
                if p.get("pending_memory_count") or p.get("background_memory_count") or p.get("pending_publication_count") or p.get("rollback_count")
            ][:12]
            target_projects.extend(p for p in all_projects if p.get("awaiting_evidence_count") and p not in target_projects)
            # If nothing is pending globally, still show the top active project's recent decisions.
            if not target_projects and all_projects:
                target_projects = all_projects[:1]

        omit_shared_status = (ov.get("capabilities") or {}).get("compact_approvals") is True
        groups = []
        for proj in target_projects:
            path = proj["path"]
            memory_view = self.approvals_list(path, omit_shared_status=omit_shared_status)
            pub_view = self.publications_list(path)
            groups.append({
                "project": path,
                "name": proj.get("name") or Path(path).name or path,
                "memory": memory_view,
                "publication": pub_view,
            })
        return {
            "selected_project": ov.get("selected_project"),
            "publication_policy": ov.get("runtime", {}).get("publication_policy"),
            "publication_policy_enabled": ov.get("runtime", {}).get("publication_policy_enabled", False),
            "groups": groups,
            "projects": all_projects,
        }


class RemoteConsole(BridgeConsole):
    connection_error = "无法通过 SSH 连接学习服务，请检查本机 SSH 别名与网络连通性"

    def __init__(self, config: dict):
        host = config.get("host")
        if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", host):
            raise ValueError("请使用桌面接收器中已配置的 SSH host 别名")
        super().__init__(config.get("remote_python", "/usr/bin/python3"), config.get("bridge", ""), config.get("settings", ""))
        self.host = host
        self.mode_label = f"SSH ({host})"
        self._client_lock = threading.Lock()
        self._resolved_client: str | None = None
        self._remote_codex_skill_hints: bool | None = None
        self.publication_enabled = False
        self._control_path = self._prepare_control_path(host)

    def _prepare_control_path(self, host: str) -> Path | None:
        try:
            uid = os.getuid()
            directory = Path(tempfile.gettempdir()) / f"hlc-{uid}"
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if directory.is_symlink() or directory.stat().st_uid != uid:
                return None
            os.chmod(directory, 0o700)
            token = hashlib.sha256(f"{host}:{self.settings}".encode("utf-8")).hexdigest()[:12]
            path = directory / f"{token}.sock"
            return path if len(str(path).encode("utf-8")) < 96 else None
        except OSError:
            return None

    def _clear_control_socket(self) -> None:
        if self._control_path is None:
            return
        try:
            if self._control_path.exists() and not self._control_path.is_dir():
                self._control_path.unlink()
        except OSError:
            pass

    def command(self, args: list[str]) -> list[str]:
        opts = [
            "ssh", "-T",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "LogLevel=ERROR",
        ]
        if self._control_path is not None:
            opts.extend([
                "-o", "ControlMaster=auto",
                "-o", "ControlPersist=120",
                "-o", f"ControlPath={self._control_path}",
            ])
        return [
            *opts,
            self.host, shlex.join([self.python, *args]),
        ]

    def _run(self, args: list[str], bridge: str | None = None, *, timeout: float = 60, retryable: bool = True,
             stdin: str | None = None) -> dict:
        command = self.command([bridge or self._client(), *args, "--settings", self.settings])
        attempts = 2 if retryable else 1
        last_result = None
        for attempt in range(attempts):
            result = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=timeout)
            value = self._parse_json_stdout(result.stdout, result.returncode)
            if value is not None:
                if result.returncode or value.get("state") == "failed":
                    raise RuntimeError(value.get("error") or value.get("reason") or "学习服务未完成本次操作")
                return value
            last_result = result
            if attempt + 1 < attempts and result.returncode == 255:
                self._clear_control_socket()
                time.sleep(0.3)
                continue
            break
        message = self._format_failure(last_result.returncode if last_result else 1, last_result.stderr if last_result else "")
        print(f"[console] ssh failed: {message}", file=sys.stderr, flush=True)
        raise RuntimeError(message)

    def _codex_skill_hints(self) -> bool | None:
        return self._remote_codex_skill_hints

    def _client(self) -> str:
        with self._client_lock:
            if self._resolved_client is None:
                status = self._run(["status"], self.bridge)
                root = status.get("plugin_root")
                approvals = status.get("approval_capabilities") or {}
                console_caps = status.get("console_capabilities") or {}
                if not isinstance(root, str) or not Path(root).is_absolute():
                    raise RuntimeError("远端学习服务未返回有效插件路径，请先更新开发机学习插件")
                if approvals.get("revision_checked_decisions") is not True:
                    raise RuntimeError("远端学习服务未启用版本校验审批，请先更新开发机学习插件")
                if console_caps.get("overview") is not True:
                    raise RuntimeError("远端学习服务尚未包含自进化控制台接口，请先更新并重启开发机学习服务")
                self.publication_enabled = approvals.get("publication_reviews") is True
                enabled = (status.get("effective_policy") or {}).get("codex_skill_hints")
                self._remote_codex_skill_hints = enabled if isinstance(enabled, bool) else None
                self._resolved_client = str(Path(root) / "scripts/bridge")
            return self._resolved_client


def local_console(home: Path) -> BridgeConsole:
    agent_path = home / "Library/LaunchAgents" / (LOCAL_AGENT + ".plist")
    if not agent_path.is_file():
        raise ValueError("本机学习后台尚未安装，请指定 --config（SSH 接收器）或 --settings")
    agent = plistlib.loads(agent_path.read_bytes())
    arguments = agent.get("ProgramArguments") if isinstance(agent, dict) and agent.get("Label") == LOCAL_AGENT else None
    if (not isinstance(arguments, list) or len(arguments) < 3
            or not isinstance(arguments[-2], str) or Path(arguments[-2]).name != "serve.py"):
        raise ValueError("无法从本机 LaunchAgent 读取学习服务入口")
    python, supervisor, settings = arguments[0], Path(arguments[-2]), arguments[-1]
    return BridgeConsole(python, str(supervisor.with_name("bridge")), settings)


def load_or_create_token(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_file() and not path.is_symlink():
        existing = path.read_text(encoding="utf-8").strip()
        if len(existing) >= 24:
            return existing
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    return token


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, backend: BridgeConsole, *, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                 token: str | None = None):
        if host != "127.0.0.1":
            raise ValueError("Hermes 自进化工作台只允许监听本机回环地址 127.0.0.1")
        self.backend = backend
        self.token = token or secrets.token_urlsafe(32)
        self.template = Path(__file__).with_name("console.html").read_text(encoding="utf-8")
        self._tickets: dict[str, float] = {}
        self._tickets_lock = threading.Lock()
        super().__init__((host, port), ConsoleHandler)
        self.base_url = f"http://127.0.0.1:{self.server_address[1]}"

    @property
    def access_url(self) -> str:
        return self.issue_ticket_url()

    def issue_ticket_url(self) -> str:
        ticket = secrets.token_urlsafe(24)
        now = time.time()
        with self._tickets_lock:
            self._tickets = {key: expiry for key, expiry in self._tickets.items() if expiry > now}
            self._tickets[ticket] = now + TICKET_TTL
        return self.base_url + "/?" + urlencode({"ticket": ticket})

    def redeem_ticket(self, ticket: str) -> bool:
        now = time.time()
        with self._tickets_lock:
            expiry = self._tickets.pop(ticket, None)
        return expiry is not None and expiry > now

    def _sign(self, body: str) -> str:
        return hmac.new(self.token.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()

    def issue_session(self) -> str:
        body = f"s1.{int(time.time())}.{secrets.token_urlsafe(12)}"
        return body + "." + self._sign(body)

    def session_valid(self, value: str) -> bool:
        parts = value.split(".")
        if len(parts) != 4 or parts[0] != "s1" or not parts[1].isdigit():
            return False
        body, signature = ".".join(parts[:3]), parts[3]
        if not secrets.compare_digest(signature, self._sign(body)):
            return False
        age = time.time() - int(parts[1])
        return -60 <= age <= SESSION_TTL

    def credential_valid(self, value: str) -> bool:
        if not value:
            return False
        return secrets.compare_digest(value, self.token) or self.session_valid(value)

    def render_page(self, session: str) -> tuple[bytes, str]:
        nonce = secrets.token_urlsafe(24)
        def literal(value):
            return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c")
        bootstrap = {
            "mode": getattr(self.backend, "mode_label", "学习服务"),
            "base_url": self.base_url,
        }
        html = (
            self.template
            .replace("__TOKEN_JSON__", literal(session))
            .replace("__BOOTSTRAP_JSON__", literal(bootstrap))
            .replace("__CSP_NONCE__", nonce)
        )
        return html.encode("utf-8"), nonce


class ConsoleHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        # Never log tokens, project paths, or memory/skill contents.
        return

    def host_allowed(self) -> bool:
        return self.headers.get("Host") == urlsplit(self.server.base_url).netloc

    def api_allowed(self, *, writing: bool = False) -> bool:
        token = self.headers.get("X-Hermes-Console-Token", "")
        return (
            self.host_allowed()
            and self.server.credential_valid(token)
            and (not writing or self.headers.get("Origin") == self.server.base_url)
        )

    def session_cookie(self) -> str:
        for part in self.headers.get("Cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == SESSION_COOKIE and self.server.session_valid(value):
                return value
        return ""

    def redirect_with_session(self) -> None:
        session = self.server.issue_session()
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header(
            "Set-Cookie",
            f"{SESSION_COOKIE}={session}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_TTL}",
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def reply(self, status: int, value, content_type: str = "application/json; charset=utf-8", *, nonce: str = ""):
        body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        csp_script = f"script-src 'nonce-{nonce}'" if nonce else "script-src 'none'"
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; connect-src 'self'; {csp_script}; style-src 'unsafe-inline'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _param(self, query: dict[str, list[str]], key: str) -> str | None:
        values = query.get(key)
        if not values:
            return None
        if len(values) != 1:
            raise ValueError(f"参数 {key} 不能重复提供")
        value = values[0].strip()
        return value or None

    def do_GET(self):
        parsed = urlsplit(self.path)
        if not self.host_allowed():
            return self.reply(403, {"error": "本地工作台 Host 校验失败"})
        query = parse_qs(parsed.query)
        if parsed.path == "/":
            ticket = query.get("ticket")
            legacy = query.get("token")
            if ticket is not None or legacy is not None:
                if ticket is not None and len(ticket) == 1 and self.server.redeem_ticket(ticket[0]):
                    return self.redirect_with_session()
                if legacy is not None and len(legacy) == 1 and secrets.compare_digest(legacy[0], self.server.token):
                    return self.redirect_with_session()
                return self.reply(403, {"error": "入口链接已失效，请重新从“Hermes 自进化工作台”应用打开"})
            session = self.session_cookie()
            if not session:
                return self.reply(403, {"error": "请从“Hermes 自进化工作台”应用或 open-console 命令打开页面"})
            body, nonce = self.server.render_page(session)
            return self.reply(200, body, "text/html; charset=utf-8", nonce=nonce)
        if not self.api_allowed():
            return self.reply(403, {"error": "工作台访问令牌无效"})
        try:
            backend = self.server.backend
            project = self._param(query, "project")
            if parsed.path == "/api/overview":
                return self.reply(200, backend.overview(project=project))
            if parsed.path == "/api/timeline":
                kind = self._param(query, "kind") or "all"
                limit_raw = self._param(query, "limit")
                before_raw = self._param(query, "before")
                limit = int(limit_raw) if limit_raw is not None else 30
                before = int(before_raw) if before_raw is not None else None
                return self.reply(200, backend.timeline(project=project, kind=kind, limit=limit, before=before))
            if parsed.path == "/api/turns":
                limit_raw = self._param(query, "limit")
                limit = int(limit_raw) if limit_raw is not None else 25
                return self.reply(200, backend.turns(project=project, limit=limit))
            if parsed.path == "/api/knowledge":
                return self.reply(200, backend.knowledge(project=project))
            if parsed.path == "/api/digest":
                return self.reply(200, backend.digest(day=self._param(query, "date")))
            if parsed.path == "/api/approvals":
                return self.reply(200, backend.approvals_inbox(project=project))
            if parsed.path == "/api/memory-decisions":
                if not project:
                    raise ValueError("请提供审批请求所属的项目")
                return self.reply(200, backend.approval_history(project, query.get("request_id", [])))
            if parsed.path == "/api/publication-file":
                name = self._param(query, "name") or ""
                revision = self._param(query, "revision") or ""
                file_path = self._param(query, "file") or ""
                if not project or not name or not revision or not file_path:
                    return self.reply(400, {"error": "请提供项目、技能名、版本与文件路径"})
                return self.reply(200, backend.publication_file(project, name, revision, file_path))
            if parsed.path == "/api/retry-preview":
                attempt = self._param(query, "attempt") or ""
                if not attempt:
                    return self.reply(400, {"error": "请提供重试尝试编号"})
                return self.reply(200, backend.retry_preview(attempt))
            return self.reply(404, {"error": "工作台接口不存在"})
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            return self.reply(502, {"error": str(error)})

    def do_POST(self):
        if urlsplit(self.path).path == "/api/launch-ticket":
            supplied = self.headers.get("X-Hermes-Console-Token", "")
            if not self.host_allowed() or not supplied or not secrets.compare_digest(supplied, self.server.token):
                return self.reply(403, {"error": "工作台访问令牌无效"})
            return self.reply(200, {"url": self.server.issue_ticket_url()})
        if not self.api_allowed(writing=True):
            return self.reply(403, {"error": "请在当前工作台页面中提交操作"})
        if urlsplit(self.path).path != "/api/action":
            return self.reply(404, {"error": "不支持的提交路径"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 65536:
                return self.reply(413, {"error": "请求体积超出限制"})
            self.connection.settimeout(15)
            payload = json.loads(self.rfile.read(length) or "{}")
            if not isinstance(payload, dict):
                raise ValueError("请求正文必须是 JSON 对象")
            action = payload.get("action")
            backend = self.server.backend
            if action in {"memory_approve", "memory_reject"} and set(payload) == {"action", "project", "id", "revision"}:
                decision = "approve" if action == "memory_approve" else "reject"
                result = backend.approvals_decide(payload["project"], payload["id"], payload["revision"], decision)
            elif action == "memory_comment" and set(payload) == {
                    "action", "project", "id", "revision", "operation", "comment", "request_id"}:
                result = backend.memory_comment(payload["project"], payload["id"], payload["revision"],
                                                payload["operation"], payload["comment"], payload["request_id"])
            elif action == "memory_adopt" and set(payload) == {
                    "action", "project", "id", "revision", "operation", "message_id"}:
                result = backend.memory_adopt(payload["project"], payload["id"], payload["revision"],
                                              payload["operation"], payload["message_id"])
            elif action == "memory_approve_item" and set(payload) == {"action", "project", "id", "revision", "operation"}:
                result = backend.approve_memory_item(payload["project"], payload["id"], payload["revision"], payload["operation"])
            elif action == "memory_prune" and set(payload) == {"action", "project", "revision"}:
                result = backend.approvals_prune(payload["project"], payload["revision"])
            elif action in {"publication_approve", "publication_delegate", "publication_keep", "publication_restrict", "publication_rollback"} and set(payload) == {
                "action", "project", "name", "revision"
            }:
                mapping = {
                    "publication_approve": "approve_generic", "publication_delegate": "approve_similar",
                    "publication_keep": "keep_project",
                    "publication_restrict": "restrict_similar",
                    "publication_rollback": "rollback",
                }
                result = backend.publication_action(payload["project"], mapping[action], payload["name"], payload["revision"])
            elif action in {"publication_comment", "publication_approve", "publication_delegate", "publication_keep"} and set(payload) == {
                    "action", "project", "name", "revision", "comment", "request_id"}:
                mapping = {"publication_comment": "comment", "publication_approve": "approve_generic", "publication_delegate": "approve_similar",
                           "publication_keep": "keep_project"}
                result = backend.publication_action(payload["project"], mapping[action], payload["name"], payload["revision"],
                                                    comment=payload["comment"], request_id=payload["request_id"])
            elif action == "publication_policy" and set(payload) == {"action", "mode"}:
                result = backend.publication_policy(payload["mode"])
            elif action == "retry_apply" and set(payload) == {"action", "attempt"}:
                result = backend.retry_apply(payload["attempt"])
            elif action == "retry_close" and set(payload) == {"action", "attempt", "note", "evidence"}:
                result = backend.retry_close(payload["attempt"], payload["note"], payload["evidence"])
            elif action == "self_test" and set(payload) == {"action"}:
                result = backend.approvals_self_test()
            else:
                raise ValueError("操作参数不合法或不被支持")
            return self.reply(200, result)
        except (ValueError, TypeError) as error:
            return self.reply(400, {"error": str(error)})
        except RuntimeError as error:
            return self.reply(409, {"error": str(error)})
        except (OSError, subprocess.SubprocessError):
            return self.reply(502, {"error": "操作结果尚未确认；请刷新页面状态后再决定是否重试"})


def build_backend(args) -> BridgeConsole:
    if args.config:
        return RemoteConsole(json.loads(args.config.read_text(encoding="utf-8")))
    if args.settings:
        bridge = args.bridge or (Path(__file__).resolve().parents[1] / "scripts/bridge")
        return BridgeConsole(args.python or sys.executable, str(Path(bridge).resolve()), str(args.settings.resolve()))
    if DEFAULT_SSH_CONFIG.is_file():
        return RemoteConsole(json.loads(DEFAULT_SSH_CONFIG.read_text(encoding="utf-8")))
    return local_console(Path.home())


def main() -> int:
    parser = argparse.ArgumentParser(description="Persistent local Hermes self-evolution web console")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--config", type=Path, help="Mac SSH receiver config.json")
    source.add_argument("--settings", type=Path, help="Local learning bridge.json (for direct local run)")
    parser.add_argument("--bridge", type=Path, help="Local scripts/bridge path when using --settings")
    parser.add_argument("--python", help="Python interpreter for local --settings")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Loopback port on 127.0.0.1")
    parser.add_argument("--token-file", type=Path, help="Private 0600 file to persist the local access token")
    parser.add_argument("--state-file", type=Path, help="Optional JSON file recording port and PID (no token)")
    parser.add_argument("--open", action="store_true", help="Open the authenticated workbench URL in the default browser")
    parser.add_argument("--print-url", action="store_true", help="Print the authenticated URL to stdout")
    args = parser.parse_args()
    try:
        backend = build_backend(args)
        token = load_or_create_token(args.token_file) if args.token_file else None
        server = ConsoleServer(backend, port=args.port, token=token)
        if args.state_file:
            args.state_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            args.state_file.write_text(json.dumps({
                "pid": os.getpid(),
                "port": server.server_address[1],
                "base_url": server.base_url,
                "mode": backend.mode_label,
                "started_at": time.time(),
            }, ensure_ascii=False, indent=2), encoding="utf-8")

        def _stop(*_):
            threading.Thread(target=server.shutdown, daemon=True).start()

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, _stop)
        if args.print_url:
            print(server.access_url, flush=True)
        else:
            print(f"Hermes 自进化工作台已启动：{server.base_url}（{backend.mode_label}）", flush=True)
        if args.open:
            webbrowser.open(server.access_url)
        try:
            server.serve_forever()
        finally:
            server.server_close()
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
