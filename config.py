from __future__ import annotations
import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class AppConfig:
    confluence_base_url: str
    confluence_pat: str
    jira_base_url: str
    jira_pat: str
    port: int
    host: str


def load_config() -> AppConfig:
    return AppConfig(
        confluence_base_url=os.getenv("CONFLUENCE_BASE_URL", "https://confluence.rakuten-it.com/confluence").rstrip("/"),
        confluence_pat=os.getenv("CONFLUENCE_PAT", ""),
        jira_base_url=os.getenv("JIRA_BASE_URL", "https://jira.rakuten-it.com/jira").rstrip("/"),
        jira_pat=os.getenv("JIRA_PAT", ""),
        port=int(os.getenv("PORT", "3031")),
        host=os.getenv("HOST", "127.0.0.1"),
    )
