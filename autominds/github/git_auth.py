"""Environment that lets git authenticate to github.com without the token in any command line."""
from __future__ import annotations

import base64
import re
from pathlib import Path
from urllib.parse import urlsplit

from autominds.github.connection import load_token

# GitHub's token formats: classic, OAuth (device flow), user-to-server, server-to-server and
# refresh tokens, and fine-grained personal access tokens
GITHUB_TOKEN_RE = re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,}")
_AUTH_HEADER = re.compile(r"(?i)(authorization:\s*\S+\s+)\S+")
REDACTED = "[redacted]"


def redact(text: str, token: str | None = None) -> str:
    """`text` with anything that looks like a GitHub token or an Authorization header value (and
    the stored token itself, plain or as git's basic header) replaced by [redacted]."""
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        text = text.replace(basic, REDACTED).replace(token, REDACTED)
    return _AUTH_HEADER.sub(lambda m: m.group(1) + REDACTED, GITHUB_TOKEN_RE.sub(REDACTED, text))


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


class RemoteEnv:
    """git's auth env for a remote URL: empty unless the URL is github.com and a token is stored.
    `has_token` lets a push skip every GitHub check when nothing is connected."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)

    def has_token(self) -> bool:
        return load_token(self.data_dir) is not None

    def __call__(self, url: str) -> dict[str, str]:
        if not is_github_url(url):
            return {}
        token = load_token(self.data_dir)
        return git_auth_env(token) if token else {}


def remote_env_factory(data_dir: Path) -> RemoteEnv:
    return RemoteEnv(data_dir)
