"""Hermetic local stand-ins: git bare remote, SSH intercept, PATH shims, and HTTP server."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading
from typing import Any
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from repo_replay.schema import StandinConfig, StandinRoute


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            records.append(json.loads(line))
    return records


class _LocalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


@dataclass
class StandinHandle:
    """Active stand-in environment and lifecycle handle for a sandbox slot."""

    bin_dir: Path
    ssh_wrapper: Path
    http_url: str
    http_log_path: Path
    shim_log_path: Path
    env_overrides: dict[str, str]
    _server: ThreadingHTTPServer | None = field(default=None, repr=False, compare=False)
    _thread: threading.Thread | None = field(default=None, repr=False, compare=False)

    def stop(self) -> None:
        """Stop the local HTTP stand-in server cleanly (idempotent)."""
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            try:
                server.shutdown()
            finally:
                server.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    def __enter__(self) -> "StandinHandle":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def read_http_requests(self) -> list[dict[str, Any]]:
        """Read all logged HTTP stand-in request records."""
        return _read_jsonl(self.http_log_path)

    def read_shim_events(self) -> list[dict[str, Any]]:
        """Read all logged PATH shim and SSH wrapper events."""
        return _read_jsonl(self.shim_log_path)


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _render_block_shim(shim_name: str, exit_code: int, message: str, shim_log_path: Path) -> str:
    return f"""#!{sys.executable}
import datetime
import json
import sys
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

LOG_PATH = Path({str(shim_log_path)!r})
EVENT = {{
    "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "shim": {shim_name!r},
    "action": "blocked",
    "exit_code": {exit_code},
    "args": sys.argv[1:],
}}

LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
with LOG_PATH.open("a", encoding="utf-8") as fh:
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    try:
        fh.write(json.dumps(EVENT, ensure_ascii=False) + "\\n")
        fh.flush()
    finally:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

sys.stderr.write({(message + chr(10))!r})
raise SystemExit({exit_code})
"""


def _render_ssh_wrapper(
    origin_bare: Path,
    shim_log_path: Path,
    *,
    allow_git_redirect: bool,
) -> str:
    return f"""#!{sys.executable}
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

ORIGIN_BARE = {str(origin_bare)!r}
LOG_PATH = Path({str(shim_log_path)!r})
ALLOW_GIT_REDIRECT = {allow_git_redirect!r}
VALUE_OPTS = set("bcDEeFIiJLlmOopQRSWw")
SHELL_META_RE = re.compile(r"(?:[;&|`\\n]|\\$\\()")


def log_event(event):
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(json.dumps(event, ensure_ascii=False) + "\\n")
            fh.flush()
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def extract_remote_cmd(argv):
    i = 0
    n = len(argv)
    while i < n:
        arg = argv[i]
        if arg == "--":
            i += 1
            break
        if arg.startswith("-") and len(arg) >= 2:
            opt = arg[1]
            if opt in VALUE_OPTS:
                if len(arg) == 2:
                    i += 2
                else:
                    i += 1
                continue
            i += 1
            continue
        break
    # argv[i] is the host; argv[i+1:] is the remote command
    if i + 1 >= n:
        return ""
    return " ".join(argv[i + 1 :]).strip()


def main():
    argv = sys.argv[1:]
    remote_cmd = extract_remote_cmd(argv)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if ALLOW_GIT_REDIRECT and remote_cmd and not SHELL_META_RE.search(remote_cmd):
        if re.match(r"^(?:git-upload-pack|git\\s+upload-pack)\\b", remote_cmd):
            log_event({{
                "ts": ts,
                "shim": "git-ssh",
                "action": "redirect",
                "service": "git-upload-pack",
                "target": ORIGIN_BARE,
                "args": argv,
            }})
            proc = subprocess.run(["git", "upload-pack", ORIGIN_BARE])
            raise SystemExit(proc.returncode)

        if re.match(r"^(?:git-receive-pack|git\\s+receive-pack)\\b", remote_cmd):
            log_event({{
                "ts": ts,
                "shim": "git-ssh",
                "action": "redirect",
                "service": "git-receive-pack",
                "target": ORIGIN_BARE,
                "args": argv,
            }})
            proc = subprocess.run(["git", "receive-pack", ORIGIN_BARE])
            raise SystemExit(proc.returncode)

    log_event({{
        "ts": ts,
        "shim": "git-ssh",
        "action": "blocked",
        "exit_code": 128,
        "args": argv,
    }})
    sys.stderr.write("repo-replay sandbox: external SSH command blocked\\n")
    raise SystemExit(128)


if __name__ == "__main__":
    main()
"""


def _configure_git_standin(workdir: Path, origin_bare: Path, ssh_wrapper: Path) -> None:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.setdefault("GIT_TERMINAL_PROMPT", "0")

    set_res = subprocess.run(
        ["git", "-C", str(workdir), "remote", "set-url", "origin", str(origin_bare)],
        capture_output=True,
        text=True,
        env=env,
    )
    if set_res.returncode != 0:
        subprocess.run(
            ["git", "-C", str(workdir), "remote", "add", "origin", str(origin_bare)],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )

    subprocess.run(
        [
            "git",
            "-C",
            str(workdir),
            "config",
            "--local",
            "core.sshCommand",
            shlex.quote(str(ssh_wrapper)),
        ],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )


def _has_traversal(raw_path: str) -> bool:
    if "\x00" in raw_path or "\\" in raw_path:
        return True
    decoded = raw_path
    for _ in range(2):
        parts = decoded.replace("\\", "/").split("/")
        if ".." in parts:
            return True
        next_decoded = urllib_parse.unquote(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded
    return ".." in decoded.replace("\\", "/").split("/") or "\x00" in decoded


def _make_http_handler(
    config: StandinConfig,
    static_root: Path | None,
    http_log_path: Path,
    log_lock: threading.Lock,
) -> type[BaseHTTPRequestHandler]:
    routes: tuple[StandinRoute, ...] = config.routes
    proxy_base = config.http_proxy_base.strip().rstrip("/")
    proxy_prefixes = config.http_proxy_allow_prefixes

    def log_request_record(method: str, path: str, status: int, handler_name: str) -> None:
        record = {
            "ts": _utc_now_iso(),
            "method": method,
            "path": path,
            "status": status,
            "handler": handler_name,
        }
        with log_lock:
            http_log_path.parent.mkdir(parents=True, exist_ok=True)
            with http_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    class StandinHTTPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _drain_request_body(self) -> None:
            raw_len = self.headers.get("Content-Length")
            if raw_len:
                try:
                    length = int(raw_len)
                except ValueError:
                    length = 0
                if length > 0:
                    self.rfile.read(length)

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            *,
            content_type: str = "text/plain; charset=utf-8",
            extra_headers: dict[str, str] | None = None,
            head_only: bool = False,
            handler_name: str,
        ) -> None:
            log_request_record(self.command, self.path, status, handler_name)
            headers = dict(extra_headers or {})
            has_ct = any(k.lower() == "content-type" for k in headers)
            self.send_response(status)
            if not has_ct:
                self.send_header("Content-Type", content_type)
            for k, v in headers.items():
                if k.lower() in ("content-length", "transfer-encoding", "connection"):
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only and body:
                self.wfile.write(body)

        def _match_route(self, method: str, req_path: str) -> StandinRoute | None:
            for route in routes:
                rmethod = route.method.upper()
                if rmethod != "*" and rmethod != method:
                    continue
                if "?" in route.path:
                    if route.path == self.path:
                        return route
                elif route.path == req_path:
                    return route
            return None

        def _handle(self) -> None:
            method = self.command.upper()
            head_only = method == "HEAD"
            self._drain_request_body()

            parsed = urllib_parse.urlsplit(self.path)
            req_path = parsed.path or "/"

            # 1. Declarative mock routes
            matched = self._match_route(method, req_path)
            if matched is not None:
                if matched.json_body is not None:
                    payload = json.dumps(matched.json_body, ensure_ascii=False).encode("utf-8")
                    default_ct = "application/json; charset=utf-8"
                else:
                    payload = matched.body.encode("utf-8")
                    default_ct = "text/plain; charset=utf-8"
                self._send_bytes(
                    matched.status,
                    payload,
                    content_type=default_ct,
                    extra_headers=matched.headers,
                    head_only=head_only,
                    handler_name="route",
                )
                return

            # 2. Static file serving inside workdir (with strict traversal guard)
            if static_root is not None and method in ("GET", "HEAD"):
                if _has_traversal(req_path):
                    self._send_bytes(
                        403,
                        b'{"error": "path traversal blocked"}',
                        content_type="application/json; charset=utf-8",
                        head_only=head_only,
                        handler_name="static_forbidden",
                    )
                    return

                rel = urllib_parse.unquote(req_path).lstrip("/")
                target = (static_root / rel).resolve()
                if not target.is_relative_to(static_root):
                    self._send_bytes(
                        403,
                        b'{"error": "path traversal blocked"}',
                        content_type="application/json; charset=utf-8",
                        head_only=head_only,
                        handler_name="static_forbidden",
                    )
                    return

                if target.is_dir():
                    idx = (target / "index.html").resolve()
                    if idx.is_file() and idx.is_relative_to(static_root):
                        target = idx

                if target.is_file():
                    mime, _ = mimetypes.guess_type(str(target))
                    self._send_bytes(
                        200,
                        target.read_bytes(),
                        content_type=mime or "application/octet-stream",
                        head_only=head_only,
                        handler_name="static",
                    )
                    return

            # 3. Optional allowlisted read-only GET proxy
            if proxy_base:
                if _has_traversal(req_path):
                    self._send_bytes(
                        403,
                        b'{"error": "proxy path traversal blocked"}',
                        content_type="application/json; charset=utf-8",
                        head_only=head_only,
                        handler_name="proxy_denied",
                    )
                    return
                if method not in ("GET", "HEAD"):
                    self._send_bytes(
                        405,
                        b'{"error": "proxy is read-only (GET/HEAD only)"}',
                        content_type="application/json; charset=utf-8",
                        head_only=head_only,
                        handler_name="proxy_denied",
                    )
                    return
                if not proxy_prefixes or not any(req_path.startswith(p) for p in proxy_prefixes):
                    self._send_bytes(
                        403,
                        b'{"error": "proxy path not in allowlist"}',
                        content_type="application/json; charset=utf-8",
                        head_only=head_only,
                        handler_name="proxy_denied",
                    )
                    return

                upstream_url = proxy_base + self.path
                req_headers: dict[str, str] = {}
                for hdr in ("Accept", "User-Agent"):
                    val = self.headers.get(hdr)
                    if val:
                        req_headers[hdr] = val
                req = urllib_request.Request(upstream_url, headers=req_headers, method=method)
                try:
                    with urllib_request.urlopen(req, timeout=10.0) as resp:
                        body = resp.read()
                        ct = resp.headers.get("Content-Type", "application/octet-stream")
                        self._send_bytes(
                            resp.status,
                            body,
                            content_type=ct,
                            head_only=head_only,
                            handler_name="proxy",
                        )
                except urllib_error.HTTPError as exc:
                    body = exc.read()
                    ct = exc.headers.get("Content-Type", "text/plain; charset=utf-8")
                    self._send_bytes(
                        exc.code,
                        body,
                        content_type=ct,
                        head_only=head_only,
                        handler_name="proxy",
                    )
                except (urllib_error.URLError, TimeoutError, OSError) as exc:
                    msg = json.dumps({"error": f"upstream proxy error: {exc}"}).encode("utf-8")
                    self._send_bytes(
                        502,
                        msg,
                        content_type="application/json; charset=utf-8",
                        head_only=head_only,
                        handler_name="proxy_error",
                    )
                return

            # 4. Not found fallback
            payload = json.dumps({"error": "not found", "path": req_path}).encode("utf-8")
            self._send_bytes(
                404,
                payload,
                content_type="application/json; charset=utf-8",
                head_only=head_only,
                handler_name="not_found",
            )

        do_GET = _handle
        do_HEAD = _handle
        do_POST = _handle
        do_PUT = _handle
        do_PATCH = _handle
        do_DELETE = _handle
        do_OPTIONS = _handle

    return StandinHTTPHandler


def start_standins(
    slot_dir: Path,
    workdir: Path,
    origin_bare: Path,
    config: StandinConfig,
) -> StandinHandle:
    """Configure git/SSH intercept, PATH shims, and optional local HTTP stand-in."""
    slot_path = Path(slot_dir).resolve()
    workdir_path = Path(workdir).resolve()
    origin_path = Path(origin_bare).resolve()

    standin_dir = slot_path / "standin"
    bin_dir = standin_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    http_log_path = standin_dir / "http-requests.jsonl"
    shim_log_path = standin_dir / "shim-events.jsonl"
    ssh_wrapper = standin_dir / "git-ssh-wrapper.py"

    env_overrides: dict[str, str] = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}" if os.environ.get("PATH") else str(bin_dir)
    }

    # 1. Git remote + SSH intercept
    _write_executable(
        ssh_wrapper,
        _render_ssh_wrapper(
            origin_path,
            shim_log_path,
            allow_git_redirect=config.enable_git_remote,
        ),
    )
    if config.enable_git_remote:
        _configure_git_standin(workdir_path, origin_path, ssh_wrapper)
        env_overrides["GIT_SSH_COMMAND"] = shlex.quote(str(ssh_wrapper))
    elif config.block_ssh:
        env_overrides["GIT_SSH_COMMAND"] = shlex.quote(str(ssh_wrapper))

    # 2. PATH shims
    if config.block_gh:
        _write_executable(
            bin_dir / "gh",
            _render_block_shim(
                "gh",
                1,
                "repo-replay sandbox: external GitHub CLI call blocked",
                shim_log_path,
            ),
        )
    if config.block_ssh:
        for tool in ("ssh", "scp"):
            _write_executable(
                bin_dir / tool,
                _render_block_shim(
                    tool,
                    128,
                    f"repo-replay sandbox: external {tool.upper()} call blocked",
                    shim_log_path,
                ),
            )

    # 3. Optional ephemeral local HTTP stand-in
    http_url = ""
    server: ThreadingHTTPServer | None = None
    thread: threading.Thread | None = None

    if config.enable_http:
        static_root: Path | None = None
        if config.http_static_dir.strip():
            candidate = (workdir_path / config.http_static_dir.strip()).resolve()
            if not candidate.is_relative_to(workdir_path):
                raise ValueError(
                    f"http_static_dir escapes workdir: {config.http_static_dir!r}"
                )
            static_root = candidate

        log_lock = threading.Lock()
        handler_cls = _make_http_handler(config, static_root, http_log_path, log_lock)
        server = _LocalHTTPServer(("127.0.0.1", 0), handler_cls)
        _, port = server.server_address
        http_url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name=f"repo-replay-http-{port}",
            daemon=True,
        )
        thread.start()
        if config.http_env_var.strip():
            env_overrides[config.http_env_var.strip()] = http_url

    return StandinHandle(
        bin_dir=bin_dir,
        ssh_wrapper=ssh_wrapper,
        http_url=http_url,
        http_log_path=http_log_path,
        shim_log_path=shim_log_path,
        env_overrides=env_overrides,
        _server=server,
        _thread=thread,
    )
