"""
QA Report router — Confluence page parser + JIRA BOSS_QA bug fetcher.

Endpoints:
  GET  /api/qa-report/parse?url=<confluence_url>
  GET  /api/qa-report/bugs?epic=<BOSSDEV-XXXX>
  POST /api/qa-report/generate?url=<confluence_url>
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

SAVED_DIR = Path(__file__).parent / "saved_reports"
SAVED_DIR.mkdir(exist_ok=True)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/qa-report", tags=["qa-report"])

_PRIORITY_MAP = {
    "Blocker": "S",
    "Critical": "S",
    "Major": "A",
    "Minor": "B",
    "Trivial": "C",
}


def _conf_headers(pat: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {pat}", "Accept": "application/json"}


def _jira_headers(pat: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {pat}", "Accept": "application/json"}


def _extract_page_id(url: str) -> str | None:
    m = re.search(r"/pages/(\d+)", url)
    return m.group(1) if m else None


async def _resolve_page_id(url: str, base: str, pat: str) -> str:
    page_id = _extract_page_id(url)
    if page_id:
        return page_id

    parsed = urlparse(url)
    parts = parsed.path.rstrip("/").split("/")
    try:
        space_key = parts[parts.index("spaces") + 1]
        title = parts[-1].replace("+", " ").replace("_", " ")
    except (ValueError, IndexError):
        raise HTTPException(status_code=400, detail=f"Cannot resolve page ID from: {url}")

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{base}/rest/api/content",
            params={"spaceKey": space_key, "title": title, "limit": 1},
            headers=_conf_headers(pat),
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"Confluence {resp.status_code}")
    results = resp.json().get("results", [])
    if not results:
        raise HTTPException(status_code=404, detail=f"Page not found: {url}")
    return results[0]["id"]


def _parse_projects(body: str) -> list[dict[str, Any]]:
    """Extract project rows from the Confluence storage-format body."""
    tables = re.findall(r"<table[^>]*>.*?</table>", body, re.DOTALL)

    # Pick the widest table that contains 'Project name'
    target = max(
        (t for t in tables if "Project name" in t),
        key=len,
        default="",
    )
    if not target:
        return []

    rows = re.findall(r"<tr[^>]*>.*?</tr>", target, re.DOTALL)
    projects: list[dict[str, Any]] = []

    for row in rows:
        if "<th" in row and "Project name" not in row:
            continue

        # Project name: first cell text, up to Jira URL / PIC Dev / Status
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
        first_cell = re.sub(r"<[^>]+>", " ", cells[0]) if cells else ""
        first_cell = re.sub(r"\s+", " ", first_cell).strip()

        name_m = re.search(
            r"Project name\s*[：:]\s*(.*?)(?:Jira URL|PIC Dev|Status\s*[：:]|$)",
            first_cell,
        )
        if not name_m:
            name_m = re.search(
                r"Project name\s*[：:]\s*([^\n]{1,120}?)(?:Jira URL|PIC Dev|$)",
                re.sub(r"<[^>]+>", " ", row),
            )
        if not name_m:
            continue
        name = re.sub(r"\s+", " ", name_m.group(1)).strip().strip("：: ")
        if not name or name.lower() == "project name":
            continue

        # BOSSDEV EPIC keys
        epic_keys = list(dict.fromkeys(re.findall(r"BOSSDEV-\d+", row)))

        # Status badge
        status_m = re.search(
            r'ac:name="status".*?<ac:parameter ac:name="colour">([^<]+)</ac:parameter>'
            r".*?<ac:parameter ac:name=\"title\">([^<]+)</ac:parameter>",
            row,
            re.DOTALL,
        )
        status_colour = status_m.group(1) if status_m else "Grey"
        status_label = status_m.group(2) if status_m else "UNKNOWN"

        # External JIRA href
        jira_href_m = re.search(r'href="(https://jira\.rakuten-it\.com/jira/browse/[^"]+)"', row)
        jira_url = jira_href_m.group(1) if jira_href_m else None

        # QA notes cell
        qa_m = re.search(r"QA\s*(?:Update|PIC).*?(?=</td>)", row, re.DOTALL)
        qa_text = ""
        if qa_m:
            qa_text = re.sub(r"<[^>]+>", " ", qa_m.group(0))
            qa_text = re.sub(r"\s+", " ", qa_text).strip()[:300]

        projects.append(
            {
                "name": name,
                "epic_keys": epic_keys,
                "jira_url": jira_url,
                "status_colour": status_colour,
                "status_label": status_label,
                "qa_text": qa_text,
            }
        )

    return projects


async def _fetch_bugs(epic_key: str, jira_base: str, pat: str) -> list[dict[str, Any]]:
    jql = f'issueType = Bug AND labels = BOSS_QA AND issue in linkedIssues("{epic_key}")'
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{jira_base}/rest/api/2/search",
            params={"jql": jql, "maxResults": 100, "fields": "summary,status,priority,labels"},
            headers=_jira_headers(pat),
        )
    if resp.status_code != 200:
        logger.warning("JIRA search failed for %s: %s", epic_key, resp.status_code)
        return []

    bugs = []
    for issue in resp.json().get("issues", []):
        f = issue["fields"]
        priority = f.get("priority", {}).get("name", "Minor")
        severity = _PRIORITY_MAP.get(priority, "C")
        status = f.get("status", {}).get("name", "Open")
        is_open = status.lower() not in ("closed", "resolved", "done", "won't fix", "wontfix")
        bugs.append({
            "key": issue["key"],
            "summary": f.get("summary", ""),
            "priority": priority,
            "severity": severity,
            "status": status,
            "is_open": is_open,
            "url": f"{jira_base}/browse/{issue['key']}",
            "labels": f.get("labels", []),
        })
    return bugs


def _count_open(bugs: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {"S": 0, "A": 0, "B": 0, "C": 0}
    for b in bugs:
        if b["is_open"]:
            counts[b.get("severity", "C")] += 1
    return counts


# ── register with config closure ──────────────────────────────────────────────

def register(app: Any, config: Any) -> None:
    base = config.confluence_base_url
    cpat = config.confluence_pat
    jbase = config.jira_base_url
    jpat = config.jira_pat

    @router.get("/parse")
    async def parse_page(url: str = Query(...)) -> JSONResponse:
        page_id = await _resolve_page_id(url, base, cpat)
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{base}/rest/api/content/{page_id}",
                params={"expand": "body.storage,title"},
                headers=_conf_headers(cpat),
            )
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Confluence {resp.status_code}")
        data = resp.json()
        projects = _parse_projects(data["body"]["storage"]["value"])
        return JSONResponse({
            "page_id": page_id,
            "page_title": data.get("title", ""),
            "projects": projects,
        })

    @router.get("/bugs")
    async def bugs_for_epic(epic: str = Query(...)) -> JSONResponse:
        bugs = await _fetch_bugs(epic, jbase, jpat)
        return JSONResponse({"epic": epic, "total": len(bugs), "bugs": bugs})

    @router.post("/generate")
    async def generate_report(url: str = Query(...)) -> JSONResponse:
        page_id = await _resolve_page_id(url, base, cpat)
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{base}/rest/api/content/{page_id}",
                params={"expand": "body.storage,title"},
                headers=_conf_headers(cpat),
            )
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Confluence {resp.status_code}")
        data = resp.json()
        body = data["body"]["storage"]["value"]
        page_title = data.get("title", "")
        projects = _parse_projects(body)

        rows = []
        for proj in projects:
            all_bugs: list[dict] = []
            for epic in proj["epic_keys"]:
                all_bugs.extend(await _fetch_bugs(epic, jbase, jpat))
            # deduplicate
            seen: set[str] = set()
            unique = [b for b in all_bugs if not (b["key"] in seen or seen.add(b["key"]))]  # type: ignore[func-returns-value]
            counts = _count_open(unique)
            rows.append({
                **proj,
                "bugs": unique,
                "open_bug_counts": counts,
                "total_bugs": len(unique),
                "open_bugs": sum(counts.values()),
            })

        return JSONResponse({
            "page_id": page_id,
            "page_title": page_title,
            "source_url": url,
            "projects": rows,
        })

    @router.post("/save")
    async def save_report(payload: dict) -> JSONResponse:
        """Persist a generated report payload to disk with a unique ID."""
        report_id = str(uuid.uuid4())[:8]
        saved_at = datetime.now(timezone.utc).isoformat()
        record = {
            "id": report_id,
            "saved_at": saved_at,
            "page_title": payload.get("page_title", ""),
            "source_url": payload.get("source_url", ""),
            "data": payload,
        }
        path = SAVED_DIR / f"{saved_at[:10]}_{report_id}.json"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2))
        logger.info("Saved report %s → %s", report_id, path.name)
        return JSONResponse({"id": report_id, "saved_at": saved_at, "file": path.name})

    @router.get("/saved")
    async def list_saved() -> JSONResponse:
        """Return metadata for all saved reports, newest first."""
        files = sorted(SAVED_DIR.glob("*.json"), reverse=True)
        items = []
        for f in files:
            try:
                rec = json.loads(f.read_text())
                items.append({
                    "id": rec["id"],
                    "saved_at": rec["saved_at"],
                    "page_title": rec["page_title"],
                    "source_url": rec["source_url"],
                    "file": f.name,
                })
            except Exception:
                pass
        return JSONResponse(items)

    @router.get("/saved/{report_id}")
    async def load_saved(report_id: str) -> JSONResponse:
        """Load a saved report by its 8-char ID."""
        matches = list(SAVED_DIR.glob(f"*_{report_id}.json"))
        if not matches:
            raise HTTPException(status_code=404, detail=f"Report {report_id} not found")
        rec = json.loads(matches[0].read_text())
        return JSONResponse(rec["data"])

    @router.delete("/saved/{report_id}")
    async def delete_saved(report_id: str) -> JSONResponse:
        """Delete a saved report by its 8-char ID."""
        matches = list(SAVED_DIR.glob(f"*_{report_id}.json"))
        if not matches:
            raise HTTPException(status_code=404, detail=f"Report {report_id} not found")
        matches[0].unlink()
        return JSONResponse({"deleted": report_id})

    app.include_router(router)
