#!/usr/bin/env python3
"""
Interactive Browser Login for Stockbit (Pure Python, No 2Captcha, No Node.js).

Opens a real Chromium window at https://stockbit.com/login using a persistent
profile. The user logs in normally (Google, Facebook, or email/password).
Once logged in, this script automatically extracts:
  1. All HttpOnly session & 7-day refresh cookies (via Playwright context.cookies())
  2. The 24-hour Bearer JWT (via GET https://exodus.api.stockbit.com/auth/v1/session)

Auto-installs Python `playwright` and its Chromium browser if missing.

Usage:
  python browser_login.py
  python browser_login.py --server http://localhost:5151
  python browser_login.py --json [--timeout 300] [--profile ./config_data/browser_profile]
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

LOGS = []


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%dT%H:%M:%S')}] {msg}"
    LOGS.append(line)
    sys.stderr.write(line + "\n")
    sys.stderr.flush()


def output_result(as_json: bool, result: dict) -> None:
    result["logs"] = LOGS
    if as_json:
        sys.stdout.write(json.dumps(result) + "\n")
        sys.stdout.flush()
    elif result.get("success"):
        log(f"SUCCESS: {result.get('message', 'Session captured!')}")
    else:
        log(f"FAILED: {result.get('error', 'Unknown error')}")


def ensure_playwright(no_auto_install: bool = False):
    """Import playwright.sync_api, auto-installing the package if missing."""
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except ImportError:
        if no_auto_install:
            raise RuntimeError(
                "playwright is not installed. Run: pip install playwright && python -m playwright install chromium"
            )

    log("Playwright not found. Installing playwright via pip (first run only)...")
    res = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--quiet", "playwright"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()[:400]
        raise RuntimeError(f"Failed to install playwright: {err}")
    log("Playwright package installed.")

    from playwright.sync_api import sync_playwright
    return sync_playwright


def install_chromium() -> None:
    log("Chromium browser binary not found. Running 'python -m playwright install chromium'...")
    res = subprocess.run(
        [sys.executable, "-m", "playwright", "install", "chromium"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()[:400]
        raise RuntimeError(f"Failed to install Chromium: {err}")
    log("Chromium browser installed.")


def launch_persistent_context(p, profile_dir: str, channel: str = "", no_auto_install: bool = False):
    kwargs = {
        "headless": False,
        "viewport": {"width": 1280, "height": 800},
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if channel:
        kwargs["channel"] = channel

    try:
        return p.chromium.launch_persistent_context(profile_dir, **kwargs)
    except Exception as exc:
        msg = str(exc)
        if not no_auto_install and (
            "Executable doesn't exist" in msg
            or "playwright install" in msg.lower()
            or "Failed to launch" in msg
        ):
            install_chromium()
            return p.chromium.launch_persistent_context(profile_dir, **kwargs)
        raise


def run_browser_login(
    server: str = "",
    timeout_sec: int = 300,
    profile_dir: str = "",
    channel: str = "",
    no_auto_install: bool = False,
) -> dict:
    sync_playwright = ensure_playwright(no_auto_install=no_auto_install)

    base_dir = Path(__file__).resolve().parent
    if profile_dir:
        resolved_profile = Path(profile_dir)
    elif (base_dir / "config_data").exists():
        resolved_profile = base_dir / "config_data" / "browser_profile"
    else:
        resolved_profile = Path.home() / ".stockbit-browser-login" / "profile"
    resolved_profile.mkdir(parents=True, exist_ok=True)

    log(f"Launching browser (profile: {resolved_profile})...")
    captured_token = None

    with sync_playwright() as p:
        context = launch_persistent_context(
            p,
            str(resolved_profile),
            channel=channel,
            no_auto_install=no_auto_install,
        )
        page = context.pages[0] if context.pages else context.new_page()

        def _on_response(response):
            nonlocal captured_token
            url = response.url
            if (
                "/auth/v1/session" in url
                or "/login/refresh" in url
                or "/api/login" in url
            ):
                try:
                    if response.status == 200:
                        data = response.json()
                        tok = (
                            (data.get("data") or {}).get("access_token")
                            or ((data.get("data") or {}).get("access") or {}).get("token")
                            or data.get("access_token")
                            or data.get("token")
                        )
                        if tok and len(tok) > 50:
                            captured_token = tok
                except Exception:
                    pass

        context.on("response", _on_response)

        try:
            log("Opening https://stockbit.com/login — please sign in (Google or email)...")
            page.goto("https://stockbit.com/login", wait_until="domcontentloaded", timeout=30000)

            deadline = time.time() + max(30, int(timeout_sec))
            logged_in = False

            while time.time() < deadline:
                if not context.pages:
                    raise RuntimeError("Browser was closed before login completed.")

                current_cookies = context.cookies(
                    ["https://stockbit.com", "https://exodus.api.stockbit.com"]
                )
                has_social_flag = any(
                    c.get("name") == "sb_is_social_logged_in" and c.get("value") == "y"
                    for c in current_cookies
                )
                current_url = page.url or ""
                left_login = (
                    current_url.startswith("https://stockbit.com/")
                    and "/login" not in current_url
                    and "/register" not in current_url
                    and "/verification" not in current_url
                )

                if has_social_flag or left_login or captured_token:
                    try:
                        boot_token = page.evaluate(
                            """async () => {
                                try {
                                    const r = await fetch('https://exodus.api.stockbit.com/auth/v1/session', { credentials: 'include' });
                                    if (!r.ok) return null;
                                    const d = await r.json();
                                    return d?.data?.access_token || d?.access_token || null;
                                } catch { return null; }
                            }"""
                        )
                    except Exception:
                        boot_token = None

                    if boot_token and len(boot_token) > 50:
                        captured_token = boot_token
                        logged_in = True
                        log("Login detected and verified via /auth/v1/session!")
                        break

                page.wait_for_timeout(1000)

            if not logged_in:
                raise RuntimeError(f"Timed out after {timeout_sec}s waiting for Stockbit login.")

            final_cookies = context.cookies(
                ["https://stockbit.com", "https://exodus.api.stockbit.com"]
            )
            cookie_map = {}
            for c in final_cookies:
                name = c.get("name")
                if name:
                    cookie_map[name] = c.get("value", "")
            cookie_header = "; ".join(f"{k}={v}" for k, v in cookie_map.items())

            log(
                f"Captured {len(cookie_map)} cookie(s) (including HttpOnly) "
                f"and Bearer JWT ({len(captured_token)} chars)."
            )
        finally:
            try:
                context.close()
            except Exception:
                pass

    if server:
        target_url = f"{server.rstrip('/')}/api/token/set"
        log(f"Pushing session to {target_url}...")
        resp = requests.post(
            target_url,
            json={"token": captured_token, "cookies": cookie_header},
            timeout=15,
        )
        body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        if resp.status_code != 200 or not body.get("success"):
            raise RuntimeError(
                f"Server rejected session (HTTP {resp.status_code}): {resp.text[:300]}"
            )
        log(f"Session pushed to {server} successfully!")
        return {
            "success": True,
            "message": body.get("message", "Session pushed to server!"),
            "resumed_jobs": body.get("resumed_jobs", 0),
            "bearer_token": captured_token,
            "cookies": cookie_header,
        }

    return {
        "success": True,
        "message": "Stockbit session captured via browser login!",
        "bearer_token": captured_token,
        "cookies": cookie_header,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Interactive Stockbit browser login (no 2Captcha, auto-installs Playwright)."
    )
    parser.add_argument("--server", "-s", default="", help="Optional server URL to push session to (e.g. http://localhost:5151)")
    parser.add_argument("--json", action="store_true", help="Output final result as JSON to stdout")
    parser.add_argument("--timeout", type=int, default=300, help="Login timeout in seconds (default: 300)")
    parser.add_argument("--profile", default="", help="Persistent browser profile directory")
    parser.add_argument("--channel", default="", help="Optional Playwright browser channel (e.g. chrome)")
    parser.add_argument("--no-auto-install", action="store_true", help="Do not auto-install playwright/chromium")
    args = parser.parse_args()

    try:
        result = run_browser_login(
            server=args.server,
            timeout_sec=args.timeout,
            profile_dir=args.profile,
            channel=args.channel,
            no_auto_install=args.no_auto_install,
        )
        output_result(args.json, result)
        sys.exit(0 if result.get("success") else 1)
    except Exception as exc:
        output_result(
            args.json,
            {
                "success": False,
                "bearer_token": None,
                "cookies": None,
                "error": str(exc),
            },
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
