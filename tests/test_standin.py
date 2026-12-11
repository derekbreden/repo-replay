"""Unit tests for repo_replay.standin."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from urllib import error as urllib_error
from urllib import request as urllib_request

from repo_replay.schema import StandinConfig, StandinRoute
from repo_replay.snapshot import create_time_travel_snapshot
from repo_replay.standin import start_standins


def _init_mini_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "commit.gpgsign", "false"], check=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


def _http_call(
    url: str, *, method: str = "GET", data: bytes | None = None
) -> tuple[int, dict[str, str], bytes]:
    req = urllib_request.Request(url, data=data, method=method)
    try:
        with urllib_request.urlopen(req, timeout=5.0) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib_error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


class TestStandinGitAndShims(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.source = self.root / "source"
        self.sha = _init_mini_repo(self.source)
        self.slot = self.root / "slots" / "slot-1"
        self.snap = create_time_travel_snapshot(
            source_repo=self.source,
            slot_dir=self.slot,
            base_commit=self.sha,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_git_ssh_redirect_and_non_git_ssh_block(self) -> None:
        cfg = StandinConfig(enable_git_remote=True, enable_http=False, block_gh=True, block_ssh=True)
        with start_standins(self.slot, self.snap.workdir, self.snap.origin_bare, cfg) as handle:
            self.assertEqual(handle.http_url, "")
            self.assertNotIn(cfg.http_env_var, handle.env_overrides)
            self.assertTrue(handle.ssh_wrapper.is_file())

            # Verify origin remote points to origin_bare
            origin_url = subprocess.check_output(
                ["git", "-C", str(self.snap.workdir), "remote", "get-url", "origin"],
                text=True,
            ).strip()
            self.assertEqual(Path(origin_url).resolve(), self.snap.origin_bare.resolve())

            env = {**os.environ, **handle.env_overrides}

            # Commit in workdir and push to a fake external SSH URL -> redirected to origin_bare!
            (self.snap.workdir / "new.txt").write_text("sandbox edit\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(self.snap.workdir), "add", "new.txt"], check=True)
            subprocess.run(
                ["git", "-C", str(self.snap.workdir), "commit", "-m", "sandbox commit"],
                check=True,
                capture_output=True,
            )
            new_sha = subprocess.check_output(
                ["git", "-C", str(self.snap.workdir), "rev-parse", "HEAD"], text=True
            ).strip()

            push_res = subprocess.run(
                ["git", "-C", str(self.snap.workdir), "push", "git@github.com:fake/org.git", "main"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(push_res.returncode, 0, push_res.stderr)
            bare_sha = subprocess.check_output(
                ["git", "-C", str(self.snap.origin_bare), "rev-parse", "refs/heads/main"],
                text=True,
            ).strip()
            self.assertEqual(bare_sha, new_sha)

            # ls-remote against fake SSH URL -> redirected to origin_bare via git-upload-pack!
            ls_res = subprocess.run(
                ["git", "-C", str(self.snap.workdir), "ls-remote", "git@github.com:fake/org.git"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(ls_res.returncode, 0, ls_res.stderr)
            self.assertIn(new_sha, ls_res.stdout)

            # Arbitrary SSH command via wrapper is blocked with 128
            blk_res = subprocess.run(
                [str(handle.ssh_wrapper), "user@prod.example.com", "whoami"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(blk_res.returncode, 128)
            self.assertIn("blocked", blk_res.stderr.lower())

            # Injection attempt disguised with git-upload-pack is also blocked with 128
            inj_res = subprocess.run(
                [str(handle.ssh_wrapper), "user@host", "echo git-upload-pack && id"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(inj_res.returncode, 128)

            # PATH shims: gh exits 1 with clear sandbox message; ssh and scp exit 128
            gh_res = subprocess.run(["gh", "pr", "list"], env=env, capture_output=True, text=True)
            self.assertEqual(gh_res.returncode, 1)
            self.assertIn("repo-replay sandbox: external GitHub CLI call blocked", gh_res.stderr)

            ssh_res = subprocess.run(["ssh", "user@example.com"], env=env, capture_output=True, text=True)
            self.assertEqual(ssh_res.returncode, 128)

            scp_res = subprocess.run(
                ["scp", "README.md", "user@example.com:/tmp/"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(scp_res.returncode, 128)

            events = handle.read_shim_events()
            shims_seen = [(e["shim"], e["action"]) for e in events]
            self.assertIn(("git-ssh", "redirect"), shims_seen)
            self.assertIn(("git-ssh", "blocked"), shims_seen)
            self.assertIn(("gh", "blocked"), shims_seen)
            self.assertIn(("ssh", "blocked"), shims_seen)
            self.assertIn(("scp", "blocked"), shims_seen)

    def test_disable_shims_flags(self) -> None:
        cfg = StandinConfig(enable_git_remote=True, block_gh=False, block_ssh=False)
        with start_standins(self.slot, self.snap.workdir, self.snap.origin_bare, cfg) as handle:
            self.assertFalse((handle.bin_dir / "gh").exists())
            self.assertFalse((handle.bin_dir / "ssh").exists())
            self.assertFalse((handle.bin_dir / "scp").exists())


class TestStandinHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.source = self.root / "source"
        self.sha = _init_mini_repo(self.source)
        self.slot = self.root / "slots" / "slot-http"
        self.snap = create_time_travel_snapshot(
            source_repo=self.source,
            slot_dir=self.slot,
            base_commit=self.sha,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_routes_static_traversal_and_logging(self) -> None:
        pub = self.snap.workdir / "public"
        pub.mkdir()
        (pub / "index.html").write_text("<h1>Hello Sandbox</h1>", encoding="utf-8")
        (pub / "hello.txt").write_text("static body", encoding="utf-8")
        outside_secret = self.snap.workdir / "secret.txt"
        outside_secret.write_text("TOP_SECRET", encoding="utf-8")
        (pub / "escape_link.txt").symlink_to(outside_secret)

        cfg = StandinConfig(
            enable_http=True,
            http_static_dir="public",
            http_env_var="CUSTOM_STANDIN_URL",
            routes=(
                StandinRoute(path="/health", method="GET", status=200, body="ok"),
                StandinRoute(
                    path="/api/items",
                    method="POST",
                    status=201,
                    json_body={"created": True, "id": 7},
                    headers={"X-Sandbox": "yes"},
                ),
            ),
        )

        with start_standins(self.slot, self.snap.workdir, self.snap.origin_bare, cfg) as handle:
            self.assertTrue(handle.http_url.startswith("http://127.0.0.1:"))
            self.assertEqual(handle.env_overrides["CUSTOM_STANDIN_URL"], handle.http_url)

            # Route GET
            st, _, body = _http_call(f"{handle.http_url}/health")
            self.assertEqual(st, 200)
            self.assertEqual(body, b"ok")

            # Route POST JSON
            st, hdrs, body = _http_call(
                f"{handle.http_url}/api/items", method="POST", data=b'{"name":"x"}'
            )
            self.assertEqual(st, 201)
            self.assertEqual(hdrs.get("X-Sandbox"), "yes")
            self.assertEqual(json.loads(body.decode("utf-8")), {"created": True, "id": 7})

            # Static index & file
            st, _, body = _http_call(f"{handle.http_url}/")
            self.assertEqual(st, 200)
            self.assertIn(b"Hello Sandbox", body)

            st, _, body = _http_call(f"{handle.http_url}/hello.txt")
            self.assertEqual(st, 200)
            self.assertEqual(body, b"static body")

            # Traversal attempts (encoded and symlink) MUST return 403
            st, _, body = _http_call(f"{handle.http_url}/%2e%2e/secret.txt")
            self.assertEqual(st, 403)
            self.assertNotIn(b"TOP_SECRET", body)

            st, _, body = _http_call(f"{handle.http_url}/escape_link.txt")
            self.assertEqual(st, 403)
            self.assertNotIn(b"TOP_SECRET", body)

            # Missing path -> 404
            st, _, _ = _http_call(f"{handle.http_url}/does-not-exist")
            self.assertEqual(st, 404)

            reqs = handle.read_http_requests()
            self.assertEqual(len(reqs), 7)
            handlers = [r["handler"] for r in reqs]
            self.assertEqual(
                handlers,
                [
                    "route",
                    "route",
                    "static",
                    "static",
                    "static_forbidden",
                    "static_forbidden",
                    "not_found",
                ],
            )
            for rec in reqs:
                self.assertIn("ts", rec)
                self.assertIn("method", rec)
                self.assertIn("path", rec)
                self.assertIn("status", rec)

        # Idempotent stop after exiting context manager
        handle.stop()

    def test_static_dir_escape_rejected(self) -> None:
        cfg = StandinConfig(enable_http=True, http_static_dir="../outside")
        with self.assertRaises(ValueError):
            start_standins(self.slot, self.snap.workdir, self.snap.origin_bare, cfg)

    def test_allowlisted_readonly_proxy(self) -> None:
        # Spin up a tiny mock upstream HTTP server on ephemeral localhost port
        class UpstreamHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                payload = json.dumps({"upstream_path": self.path}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        _, up_port = upstream.server_address
        up_thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        up_thread.start()

        try:
            cfg = StandinConfig(
                enable_http=True,
                http_proxy_base=f"http://127.0.0.1:{up_port}",
                http_proxy_allow_prefixes=("/v1/read/",),
            )
            with start_standins(self.slot, self.snap.workdir, self.snap.origin_bare, cfg) as handle:
                # Allowed GET proxies with query string intact
                st, _, body = _http_call(f"{handle.http_url}/v1/read/item?id=99")
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(body.decode("utf-8")), {"upstream_path": "/v1/read/item?id=99"})

                # Disallowed prefix -> 403
                st, _, _ = _http_call(f"{handle.http_url}/v1/admin/secret")
                self.assertEqual(st, 403)

                # Mutating POST to allowed prefix -> 405
                st, _, _ = _http_call(f"{handle.http_url}/v1/read/item", method="POST", data=b"{}")
                self.assertEqual(st, 405)

                # Traversal out of allowed prefix -> 403
                st, _, _ = _http_call(f"{handle.http_url}/v1/read/%2e%2e/admin")
                self.assertEqual(st, 403)

                reqs = handle.read_http_requests()
                self.assertEqual([r["handler"] for r in reqs], ["proxy", "proxy_denied", "proxy_denied", "proxy_denied"])
        finally:
            upstream.shutdown()
            upstream.server_close()
            up_thread.join(timeout=5.0)


if __name__ == "__main__":
    unittest.main()
