"""Environment that lets git authenticate to github.com without the token in any command line."""
from __future__ import annotations

import base64
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from autominds.github.connection import load_token


def is_github_url(url: str) -> bool:
    try:
        u = urlsplit(url.strip())
    except ValueError:
        return False
    return u.scheme.lower() == "https" and (u.hostname or "").lower() == "github.com"


def git_auth_env(token: str) -> dict[str, str]:
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        "GIT_CONFIG_KEY_1": "core.hooksPath", "GIT_CONFIG_VALUE_1": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_TRACE": "0", "GIT_TRACE_CURL": "0", "GIT_TRACE_PACKET": "0", "GIT_CURL_VERBOSE": "0",
    }


def remote_env_factory(data_dir: Path) -> Callable[[str], dict[str, str]]:
    def env_for(url: str) -> dict[str, str]:
        if not is_github_url(url):
            return {}
        token = load_token(data_dir)
        return git_auth_env(token) if token else {}
    return env_for
