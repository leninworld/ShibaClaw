#!/usr/bin/env python3
"""Run the browser and proxy lifecycle checks for one documented proxy."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import signal
import ssl
import subprocess
import time
import urllib.request

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parent
WORK = ROOT / "work"
CERTS = WORK / "certs"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def command_output(command: list[str]) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)
        return (result.stdout or result.stderr).strip()
    except Exception as exc:
        return f"unavailable: {exc}"


class Proxy:
    def __init__(self, name: str, compose_directory: Path | None = None):
        self.name = name
        self.compose_directory = compose_directory
        self.process: subprocess.Popen[bytes] | None = None
        self.log_handle = None

    def command(self) -> list[str]:
        directory = WORK / self.name
        if self.name == "nginx":
            return ["/opt/homebrew/bin/nginx", "-c", str(directory / "nginx.conf"),
                    "-p", str(directory), "-g", "daemon off;"]
        if self.name == "caddy":
            return ["caddy", "run", "--config", str(directory / "Caddyfile"), "--adapter", "caddyfile"]
        return ["traefik", f"--configFile={directory / 'traefik.yml'}"]

    def start(self) -> None:
        if self.name == "traefik-docker":
            subprocess.run(
                ["docker", "compose", "start", "traefik"],
                cwd=self.compose_directory, timeout=30, check=True,
            )
            return
        log_path = WORK / self.name / "process.log"
        self.log_handle = log_path.open("ab")
        self.process = subprocess.Popen(
            self.command(), stdout=self.log_handle, stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    def stop(self) -> None:
        if self.name == "traefik-docker":
            subprocess.run(
                ["docker", "compose", "stop", "-t", "10", "traefik"],
                cwd=self.compose_directory, timeout=30, check=False,
            )
            return
        if self.process and self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)
        if self.log_handle:
            self.log_handle.close()
        self.process = None
        self.log_handle = None


def wait_https(port: int, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    command = [
        "curl", "--silent", "--show-error", "--fail", "--max-time", "3",
        "--cacert", str(CERTS / "ca.pem"),
        "--resolve", f"shiba.test:{port}:127.0.0.1",
        f"https://shiba.test:{port}/api/auth/status",
    ]
    last = ""
    while time.monotonic() < deadline:
        result = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False)
        if result.returncode == 0:
            return
        last = result.stderr.strip()
        time.sleep(0.5)
    raise RuntimeError(f"HTTPS did not become ready: {last}")


def wait_log_token(path: Path, token: str, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and token in path.read_text(encoding="utf-8", errors="replace"):
            return
        time.sleep(0.25)
    raise AssertionError(f"mock provider log did not contain {token}")


def version_data(proxy: str, compose_directory: Path | None) -> dict[str, str]:
    chrome = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
              if platform.system() == "Darwin" else "google-chrome")
    if proxy == "traefik-docker":
        compose = ["docker", "compose"]
        return {
            "docker": command_output(["docker", "--version"]),
            "compose": command_output(compose + ["version"]),
            "traefik": command_output(compose + ["exec", "-T", "traefik", "traefik", "version"]),
            "shibaclaw": command_output(compose + ["exec", "-T", "shibaclaw-web", "shibaclaw", "--version"]),
            "python": platform.python_version(),
            "chrome": command_output([chrome, "--version"]),
            "os": platform.platform(),
            "machine": platform.machine(),
        }
    return {
        "nginx": command_output(["/opt/homebrew/bin/nginx", "-v"]),
        "caddy": command_output(["caddy", "version"]),
        "traefik": command_output(["traefik", "version"]),
        "shibaclaw": command_output([str(ROOT.parent / ".venv/bin/shibaclaw"), "--version"]),
        "python": platform.python_version(),
        "chrome": command_output([chrome, "--version"]),
        "macos": command_output(["sw_vers"]),
        "machine": platform.machine(),
    }


def compose_output(directory: Path, args: list[str], *, check: bool = True) -> str:
    result = subprocess.run(
        ["docker", "compose", *args], cwd=directory,
        capture_output=True, text=True, timeout=30, check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


def docker_checks(directory: Path, result: dict) -> None:
    web_container_id = compose_output(directory, ["ps", "-q", "shibaclaw-web"])
    web_ports_raw = command_output([
        "docker", "inspect", "--format", "{{json .NetworkSettings.Ports}}",
        web_container_id,
    ])
    result["docker_port_bindings"] = {
        "shibaclaw_web_network_settings_ports_raw": web_ports_raw,
    }
    web_ports = json.loads(web_ports_raw)
    web_bindings = [
        {"container_port": container_port, **binding}
        for container_port, bindings in web_ports.items()
        for binding in (bindings or [])
        if binding.get("HostPort") or binding.get("HostIp")
    ]
    assert not web_bindings, (
        f"shibaclaw-web unexpectedly has host port bindings: {web_bindings}"
    )
    result["checks"]["shibaclaw_web_has_no_host_port"] = True

    gateway_container_id = compose_output(directory, ["ps", "-q", "shibaclaw-gateway"])
    gateway_ports_raw = command_output([
        "docker", "inspect", "--format", "{{json .NetworkSettings.Ports}}",
        gateway_container_id,
    ])
    result["docker_port_bindings"][
        "shibaclaw_gateway_network_settings_ports_raw"
    ] = gateway_ports_raw
    gateway_ports = json.loads(gateway_ports_raw)
    for port in (19999, 19998):
        bindings = gateway_ports.get(f"{port}/tcp")
        assert bindings, f"gateway port {port}/tcp has no host binding: {gateway_ports_raw}"
        host_ips = {binding.get("HostIp") for binding in bindings}
        assert host_ips == {"127.0.0.1"}, (
            f"gateway port {port}/tcp is not loopback-only: {bindings}"
        )
    result["checks"]["gateway_ports_loopback_only"] = True

    container_id = compose_output(directory, ["ps", "-q", "traefik"])
    proxy_ip = command_output([
        "docker", "inspect", "--format",
        '{{with index .NetworkSettings.Networks "shibaclaw-proxy"}}{{.IPAddress}}{{end}}',
        container_id,
    ])
    assert proxy_ip == "172.30.0.2", f"unexpected Traefik private IP: {proxy_ip}"
    allowed = compose_output(
        directory, ["exec", "-T", "shibaclaw-web", "printenv", "FORWARDED_ALLOW_IPS"]
    )
    assert allowed == proxy_ip
    result["docker_network_evidence"] = {
        "traefik_private_ip": proxy_ip,
        "shibaclaw_web_forwarded_allow_ips": allowed,
        "route": "Traefik to shibaclaw-web:3000 on shibaclaw-proxy",
    }
    result["checks"]["forwarded_allow_ips_matches_pinned_proxy"] = True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--proxy", choices=("nginx", "caddy", "traefik", "traefik-docker"), required=True)
    parser.add_argument("--http-port", type=int, required=True)
    parser.add_argument("--https-port", type=int, required=True)
    parser.add_argument("--mock-log", type=Path, required=True)
    parser.add_argument("--compose-directory", type=Path)
    args = parser.parse_args()

    result_path = WORK / "results" / f"{args.proxy}.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)
    screenshots = WORK / "screenshots" / args.proxy
    screenshots.mkdir(parents=True, exist_ok=True)
    result: dict = {
        "proxy": args.proxy, "started_at": now(),
        "ports": {"http": args.http_port, "https": args.https_port},
        "versions": version_data(args.proxy, args.compose_directory), "checks": {}, "error": None,
    }
    if args.proxy == "traefik-docker" and args.compose_directory is None:
        parser.error("--compose-directory is required for traefik-docker")
    proxy = Proxy(args.proxy, args.compose_directory)
    browser = None
    try:
        proxy.start()
        wait_https(args.https_port)
        result["checks"]["https_chain_and_hostname"] = True
        if args.proxy == "traefik-docker":
            docker_checks(args.compose_directory, result)
            result["checks"]["request_routed_through_pinned_proxy_ip"] = True

        redirect = subprocess.run([
            "curl", "--silent", "--show-error", "--head", "--max-time", "5",
            "--resolve", f"shiba.test:{args.http_port}:127.0.0.1",
            f"http://shiba.test:{args.http_port}/",
        ], capture_output=True, text=True, timeout=8, check=False)
        headers = redirect.stdout.lower()
        assert redirect.returncode == 0 and headers.startswith(("http/1.1 301", "http/1.1 302", "http/1.1 307", "http/1.1 308"))
        assert "location: https://shiba.test" in headers
        result["checks"]["http_to_https_redirect"] = True

        base = f"https://shiba.test:{args.https_port}"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                channel="chrome", headless=True,
                args=["--host-resolver-rules=MAP shiba.test 127.0.0.1", "--ignore-certificate-errors"],
            )
            setup_context = browser.new_context()
            setup_page = setup_context.new_page()
            setup_page.goto(base, wait_until="domcontentloaded", timeout=60_000)
            setup_page.locator("#login-overlay").wait_for(state="visible", timeout=30_000)
            assert setup_page.locator("#btn-login").get_attribute("data-mode") == "setup"
            setup_page.locator("#login-username").fill("admin")
            setup_page.locator("#login-password").fill("verify-password")
            setup_page.locator("#btn-login").click()
            setup_page.locator("#login-overlay").wait_for(state="hidden", timeout=30_000)
            result["checks"]["first_run_setup"] = True
            setup_context.close()

            context = browser.new_context()
            page = context.new_page()
            sockets = []
            closed = []
            websocket_events = []

            def on_websocket(ws) -> None:
                sockets.append({"url": ws.url, "opened_at": now(), "object": ws})
                websocket_events.append({"event": "websocket_opened", "url": ws.url, "timestamp": now()})
                ws.on("framereceived", lambda _payload: websocket_events.append(
                    {"event": "frame_received_after_101", "url": ws.url, "timestamp": now()}
                ))
                ws.on("close", lambda: (
                    closed.append({"url": ws.url, "closed_at": now()}),
                    websocket_events.append({"event": "websocket_closed", "url": ws.url, "timestamp": now()}),
                ))

            page.on("websocket", on_websocket)
            page.goto(base, wait_until="domcontentloaded", timeout=60_000)
            page.locator("#login-overlay").wait_for(state="visible", timeout=30_000)

            api_status = page.evaluate("""async () => (await fetch('/api/sessions')).status""")
            assert api_status == 401
            ws_close = page.evaluate("""() => new Promise((resolve, reject) => {
                const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/ws`);
                const timer = setTimeout(() => reject(new Error('unauthenticated websocket timeout')), 10000);
                ws.onopen = () => ws.send(JSON.stringify({type: 'auth', token: ''}));
                ws.onclose = event => { clearTimeout(timer); resolve({code: event.code, reason: event.reason}); };
            })""")
            assert ws_close["code"] == 4003
            result["checks"]["unauthenticated_api_refused"] = True
            result["checks"]["unauthenticated_websocket_refused"] = True

            page.locator("#login-username").fill("admin")
            page.locator("#login-password").fill("verify-password")
            page.locator("#btn-login").click()
            page.locator("#login-overlay").wait_for(state="hidden", timeout=30_000)
            page.wait_for_function("typeof realtime !== 'undefined' && realtime.connected", timeout=30_000)
            deadline = time.monotonic() + 30
            while len([item for item in sockets if item["url"].endswith("/ws")]) < 1 and time.monotonic() < deadline:
                page.wait_for_timeout(100)
            assert sockets
            result["checks"]["fresh_login"] = True
            result["checks"]["authenticated_websocket_101"] = True
            page.screenshot(path=str(screenshots / "after-login.png"), full_page=True)

            token1 = f"E2E-{args.proxy}-FIRST-{int(time.time())}"
            reply1 = f"MOCK-REPLY: {token1}"
            page.locator("#chat-input").fill(token1)
            page.locator("#btn-send").click()
            page.get_by_text(reply1, exact=False).wait_for(state="visible", timeout=90_000)
            wait_log_token(args.mock_log, token1)
            result["checks"]["authenticated_chat_reply"] = True
            result["checks"]["provider_received_first_token"] = True
            page.screenshot(path=str(screenshots / "after-first-reply.png"), full_page=True)

            # Count the authenticated server `connected` message, not merely a
            # browser WebSocket open event, during the reconnect below.
            page.evaluate("""() => {
                window.__e2eReconnectConnected = 0;
                realtime.on('connected', () => { window.__e2eReconnectConnected += 1; });
            }""")

            ws_count = len(sockets)
            proxy.stop()
            deadline = time.monotonic() + 15
            while not closed and time.monotonic() < deadline:
                page.wait_for_timeout(100)
            assert closed
            page.locator("#status-text", has_text="Disconnected").wait_for(state="visible", timeout=10_000)
            page.wait_for_timeout(5_000)
            result["checks"]["websocket_closed_during_proxy_stop"] = True
            result["checks"]["ui_noticed_disconnect"] = True
            page.screenshot(path=str(screenshots / "while-disconnected.png"), full_page=True)

            proxy.start()
            wait_https(args.https_port)
            deadline = time.monotonic() + 45
            while len(sockets) <= ws_count and time.monotonic() < deadline:
                page.wait_for_timeout(200)
            assert len(sockets) > ws_count, "frontend did not open a new websocket"
            page.wait_for_function(
                "typeof realtime !== 'undefined' && realtime.connected && "
                "window.__e2eReconnectConnected >= 1",
                timeout=30_000,
            )
            result["checks"]["frontend_reconnected_without_reload"] = True
            result["checks"]["server_connected_signal_after_reconnect"] = True

            token2 = f"E2E-{args.proxy}-RECONNECT-{int(time.time())}"
            reply2 = f"MOCK-REPLY: {token2}"
            page.locator("#chat-input").fill(token2)
            page.locator("#btn-send").wait_for(state="visible", timeout=10_000)
            assert page.locator("#btn-send").is_enabled()
            page.locator("#btn-send").click()
            try:
                page.get_by_text(reply2, exact=False).wait_for(state="visible", timeout=90_000)
            except Exception:
                page.screenshot(path=str(screenshots / "FAILED-after-reconnect.png"), full_page=True)
                result["debug_after_reconnect"] = page.evaluate("({processing: state.processing, connected: realtime.connected, input: document.querySelector('#chat-input').value, sendDisabled: document.querySelector('#btn-send').disabled, session: state.sessionKey || null})")
                raise
            wait_log_token(args.mock_log, token2)
            result["checks"]["chat_after_reconnect"] = True
            result["checks"]["provider_received_second_token"] = True
            page.screenshot(path=str(screenshots / "after-reconnect-reply.png"), full_page=True)
            result["websocket_events"] = websocket_events
            context.close()

        result["passed"] = True
    except Exception as exc:
        result["passed"] = False
        result["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if browser:
            try:
                browser.close()
            except Exception:
                pass
        proxy.stop()
        result["finished_at"] = now()
        result_path.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
