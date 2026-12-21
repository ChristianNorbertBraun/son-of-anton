"""The access report of Son of Anton: which chat client may use which tool, and which credentials stand behind them.

With an [access] table in repos.toml the service writes the report as JSON into a directory when
`anton serve` starts the chat bridge, where an overview page of another service reads it. `anton access`
prints it. The report itself (format, classes, what it may never contain) is agent_tool_base.access;
this module says what Son of Anton holds and which limits it adds about a client.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from agent_tool_base.access import CLASSES, SCHEMA, Credential, report, write

__all__ = ["CLASSES", "SCHEMA", "Credential", "credentials", "limits", "report", "write"]


def credentials(conf_dir: Path) -> list[Credential]:
    """What this service holds: the GitHub App's key, the Claude login and the Telegram bot."""
    return [Credential("github-app", "app-key", (conf_dir / "app-key.pem",)),
            Credential("claude", "oauth", (conf_dir / "claude-token",)),
            Credential("telegram", "bot-token", (conf_dir / "telegram-token",))]


def limits(service) -> Callable[[str], dict]:
    """The daily limits the Service enforces for a chat client, as the `extra` of its entry in the report."""
    def of(who: str) -> dict:
        found = {"jobs_per_day": service.requester_limits.get(who), "writes_per_day": service.write_limit,
                 "questions_per_day": service.ask_limit}
        return {key: value for key, value in found.items() if value is not None}

    return of
