#!/usr/bin/env python3
"""
Fetch GitHub profile statistics via the GitHub API and render:
  - assets/stats-card.svg
  - assets/projects-grid.svg

Uses requests when available and falls back to urllib.request from stdlib.
Supports authenticated requests via GITHUB_TOKEN (GraphQL + REST) and
unauthenticated REST fallback for local runs.
"""

from __future__ import annotations

import html
import json
import os
import re
import ssl
import sys
import textwrap
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import requests  # type: ignore
except ImportError:  # pragma: no cover
    requests = None

try:
    import certifi  # type: ignore
except ImportError:  # pragma: no cover
    certifi = None


ROOT_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT_DIR / "assets"

DEFAULT_USERNAME = "petrodemcuk66-cpu"
API_BASE = "https://api.github.com"

# GitHub Linguist palette for language bars & dots
LANGUAGE_COLORS: dict[str, str] = {
    "Python": "#3572A5",
    "JavaScript": "#f1e05a",
    "TypeScript": "#3178c6",
    "HTML": "#e34c26",
    "CSS": "#563d7c",
    "C++": "#f34b7d",
    "C": "#555555",
    "Shell": "#89e051",
    "Dockerfile": "#384d54",
    "SCSS": "#c6538c",
    "Jupyter Notebook": "#DA5B0B",
    "Other": "#8b949e",
}

FONT_SANS = (
    '-apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif'
)
FONT_MONO = (
    '"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, '
    '"Liberation Mono", "Courier New", monospace'
)


def _ssl_context() -> ssl.SSLContext:
    if certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: int = 20,
) -> tuple[int, dict[str, str], str]:
    """Perform an HTTP request returning (status_code, lowercased_headers, body_text)."""
    req_headers = {
        "User-Agent": "petrodemcuk66-cpu-profile-builder/1.0",
        "Accept": "application/vnd.github+json",
    }
    if headers:
        req_headers.update(headers)

    if requests is not None:
        resp = requests.request(
            method=method,
            url=url,
            headers=req_headers,
            json=json_body,
            timeout=timeout,
        )
        lower_headers = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status_code, lower_headers, resp.text

    data_bytes = None
    if json_body is not None:
        data_bytes = json.dumps(json_body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    ctx = _ssl_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            lower_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, lower_headers, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        lower_headers = {k.lower(): v for k, v in exc.headers.items()}
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, lower_headers, body


def github_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_via_graphql(username: str, token: str) -> dict[str, Any] | None:
    """Fetch profile, repositories, languages, and commit metrics in one GraphQL call."""
    query = """
    query($login: String!) {
      user(login: $login) {
        login
        name
        createdAt
        contributionsCollection {
          totalCommitContributions
          restrictedContributionsCount
          totalPullRequestContributions
        }
        repositories(
          first: 100
          ownerAffiliations: OWNER
          isFork: false
          privacy: PUBLIC
          orderBy: { field: PUSHED_AT, direction: DESC }
        ) {
          totalCount
          nodes {
            name
            description
            url
            stargazerCount
            forkCount
            diskUsage
            pushedAt
            isEmpty
            primaryLanguage {
              name
              color
            }
            languages(first: 10, orderBy: { field: SIZE, direction: DESC }) {
              edges {
                size
                node {
                  name
                  color
                }
              }
            }
            defaultBranchRef {
              target {
                ... on Commit {
                  history(first: 1) {
                    totalCount
                  }
                }
              }
            }
          }
        }
      }
    }
    """
    status, _, text = http_request(
        f"{API_BASE}/graphql",
        method="POST",
        headers=github_headers(token),
        json_body={"query": query, "variables": {"login": username}},
    )
    if status != 200:
        return None
    payload = json.loads(text)
    if "errors" in payload or not payload.get("data", {}).get("user"):
        return None
    return payload["data"]["user"]


def count_repo_commits_rest(username: str, repo_name: str, headers: dict[str, str]) -> int:
    """Count commits on default branch using per_page=1 and the Link header."""
    url = f"{API_BASE}/repos/{username}/{repo_name}/commits?per_page=1"
    status, resp_headers, text = http_request(url, headers=headers)
    if status != 200:
        return 0
    link = resp_headers.get("link", "")
    match = re.search(r'[?&]page=(\d+)>;\s*rel="last"', link)
    if match:
        return int(match.group(1))
    try:
        items = json.loads(text)
        return len(items) if isinstance(items, list) else 0
    except json.JSONDecodeError:
        return 0


def fetch_commit_count_rest(
    username: str,
    repos: list[dict[str, Any]],
    headers: dict[str, str],
) -> tuple[int, str]:
    """Try search/commits first, then sum per-repo default-branch commits, then contributions page."""
    search_headers = dict(headers)
    search_headers["Accept"] = "application/vnd.github.cloak-preview+json"
    q = urllib.parse.quote(f"author:{username}")
    status, _, text = http_request(f"{API_BASE}/search/commits?q={q}", headers=search_headers)
    if status == 200:
        data = json.loads(text)
        if "total_count" in data:
            return int(data["total_count"]), "public authored"

    total = 0
    counted_any = False
    for repo in repos:
        if repo.get("fork") or repo.get("size", 0) == 0:
            continue
        c = count_repo_commits_rest(username, repo["name"], headers)
        if c > 0:
            counted_any = True
            total += c

    if counted_any:
        return total, "across repositories"

    # Last-resort public contribution calendar summary (no API rate limit)
    c_status, _, c_html = http_request(
        f"https://github.com/users/{username}/contributions",
        headers={"Accept": "text/html"},
    )
    if c_status == 200:
        m = re.search(r"([\d,]+)\s+contributions?\s+in\s+the\s+last\s+year", c_html)
        if m:
            return int(m.group(1).replace(",", "")), "last 12 months"

    return 0, "unavailable"


def collect_github_stats(username: str, token: str | None) -> dict[str, Any]:
    """Collect real GitHub statistics via GraphQL (when token is present) or REST API."""
    headers = github_headers(token)

    if token:
        gql_user = fetch_via_graphql(username, token)
        if gql_user is not None:
            raw_nodes = gql_user["repositories"]["nodes"]
            repos: list[dict[str, Any]] = []
            lang_bytes: dict[str, int] = {}
            total_stars = 0
            branch_commits_sum = 0

            for node in raw_nodes:
                stars = int(node.get("stargazerCount") or 0)
                total_stars += stars

                repo_langs: dict[str, int] = {}
                for edge in (node.get("languages") or {}).get("edges") or []:
                    lname = edge["node"]["name"]
                    lsize = int(edge["size"] or 0)
                    repo_langs[lname] = lsize
                    lang_bytes[lname] = lang_bytes.get(lname, 0) + lsize

                target = (node.get("defaultBranchRef") or {}).get("target") or {}
                hist_count = int((target.get("history") or {}).get("totalCount") or 0)
                branch_commits_sum += hist_count

                primary = (node.get("primaryLanguage") or {}).get("name")
                repos.append(
                    {
                        "name": node["name"],
                        "description": node.get("description"),
                        "stars": stars,
                        "forks": int(node.get("forkCount") or 0),
                        "size_kb": int(node.get("diskUsage") or 0),
                        "pushed_at": node.get("pushedAt") or "",
                        "language": primary,
                        "is_empty": bool(node.get("isEmpty")),
                    }
                )

            contrib = gql_user.get("contributionsCollection") or {}
            yearly_commits = int(contrib.get("totalCommitContributions") or 0) + int(
                contrib.get("restrictedContributionsCount") or 0
            )

            # Prefer search/commits for all-time authored commits if available; fallback to max(branch_commits_sum, yearly_commits)
            search_headers = dict(headers)
            search_headers["Accept"] = "application/vnd.github.cloak-preview+json"
            q = urllib.parse.quote(f"author:{username}")
            sc_status, _, sc_text = http_request(
                f"{API_BASE}/search/commits?q={q}", headers=search_headers
            )
            if sc_status == 200:
                sc_count = int(json.loads(sc_text).get("total_count") or 0)
                total_commits = max(sc_count, yearly_commits)
                commit_note = "all-time public"
            else:
                total_commits = max(branch_commits_sum, yearly_commits)
                commit_note = "repo history"

            return {
                "username": username,
                "public_repos": int(gql_user["repositories"]["totalCount"]),
                "total_stars": total_stars,
                "total_commits": total_commits,
                "commit_note": commit_note,
                "languages": lang_bytes,
                "repos": repos,
            }

    # REST fallback (unauthenticated or GraphQL unavailable)
    u_status, _, u_text = http_request(f"{API_BASE}/users/{username}", headers=headers)
    if u_status != 200:
        raise RuntimeError(f"GitHub API /users/{username} failed ({u_status}): {u_text[:300]}")
    user_data = json.loads(u_text)

    r_status, _, r_text = http_request(
        f"{API_BASE}/users/{username}/repos?per_page=100&type=owner&sort=pushed",
        headers=headers,
    )
    if r_status != 200:
        raise RuntimeError(f"GitHub API /repos failed ({r_status}): {r_text[:300]}")
    raw_repos = json.loads(r_text)

    repos = []
    lang_bytes = {}
    total_stars = 0

    for item in raw_repos:
        if item.get("fork"):
            continue
        stars = int(item.get("stargazers_count") or 0)
        total_stars += stars
        size_kb = int(item.get("size") or 0)

        if size_kb > 0 and item.get("languages_url"):
            l_status, _, l_text = http_request(item["languages_url"], headers=headers)
            if l_status == 200:
                for lname, lsize in json.loads(l_text).items():
                    lang_bytes[lname] = lang_bytes.get(lname, 0) + int(lsize)

        repos.append(
            {
                "name": item["name"],
                "description": item.get("description"),
                "stars": stars,
                "forks": int(item.get("forks_count") or 0),
                "size_kb": size_kb,
                "pushed_at": item.get("pushed_at") or "",
                "language": item.get("language"),
                "is_empty": size_kb == 0,
            }
        )

    total_commits, commit_note = fetch_commit_count_rest(username, raw_repos, headers)

    return {
        "username": username,
        "public_repos": int(user_data.get("public_repos") or len(repos)),
        "total_stars": total_stars,
        "total_commits": total_commits,
        "commit_note": commit_note,
        "languages": lang_bytes,
        "repos": repos,
    }


def format_bytes(num_bytes: int) -> str:
    if num_bytes >= 1_048_576:
        return f"{num_bytes / 1_048_576:.2f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def format_size_kb(size_kb: int) -> str:
    if size_kb >= 1024:
        return f"{size_kb / 1024:.1f} MB"
    return f"{size_kb} KB"


def compute_language_breakdown(lang_bytes: dict[str, int], max_items: int = 6) -> list[dict[str, Any]]:
    total = sum(lang_bytes.values())
    if total <= 0:
        return []

    sorted_langs = sorted(lang_bytes.items(), key=lambda kv: kv[1], reverse=True)
    top = sorted_langs[:max_items]
    rest_bytes = sum(v for _, v in sorted_langs[max_items:])

    if rest_bytes > 0 and (rest_bytes / total) * 100 >= 0.1:
        top = sorted_langs[: max_items - 1]
        other_bytes = sum(v for _, v in sorted_langs[max_items - 1 :])
        top.append(("Other", other_bytes))

    result = []
    for name, b in top:
        pct = (b / total) * 100.0
        result.append(
            {
                "name": name,
                "bytes": b,
                "pct": pct,
                "color": LANGUAGE_COLORS.get(name, "#8b949e"),
            }
        )
    return result


def select_featured_repos(repos: list[dict[str, Any]], username: str, limit: int = 6) -> list[dict[str, Any]]:
    candidates = [
        r
        for r in repos
        if r["name"].lower() != username.lower() and not r.get("is_empty") and r.get("size_kb", 0) > 0
    ]
    # Rank by stars first, then most recently pushed
    candidates.sort(key=lambda r: (r["stars"], r["pushed_at"]), reverse=True)
    return candidates[:limit]


def wrap_description(repo: dict[str, Any], width: int = 44) -> list[str]:
    desc = (repo.get("description") or "").strip()
    if not desc:
        lang = repo.get("language") or "Multi-language"
        size_label = format_size_kb(int(repo.get("size_kb") or 0))
        desc = f"{lang} repository ({size_label} tracked)"

    lines = textwrap.wrap(desc, width=width, break_long_words=True, break_on_hyphens=True)
    if len(lines) > 2:
        second = lines[1]
        if len(second) > width - 3:
            second = second[: width - 3].rstrip()
        lines = [lines[0], f"{second}..."]
    return lines


def render_stats_card(stats: dict[str, Any]) -> str:
    languages = compute_language_breakdown(stats["languages"], max_items=6)
    total_lang_bytes = sum(stats["languages"].values())
    active_repos = sum(1 for r in stats["repos"] if not r.get("is_empty") and r.get("size_kb", 0) > 0)
    top_lang = languages[0]["name"] if languages else "N/A"
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Stacked bar segments (x=24..676 -> width=652)
    bar_x = 24.0
    bar_w = 652.0
    stacked_segments: list[str] = []
    if languages:
        pct_sum = sum(item["pct"] for item in languages) or 100.0
        cursor = bar_x
        for idx, item in enumerate(languages):
            seg_w = (
                (bar_x + bar_w) - cursor
                if idx == len(languages) - 1
                else round(bar_w * (item["pct"] / pct_sum), 2)
            )
            stacked_segments.append(
                f'<rect x="{cursor:.2f}" y="0" width="{max(seg_w, 1.5):.2f}" height="10" fill="{item["color"]}" />'
            )
            cursor += seg_w

    # Individual animated language rows (6 rows fit cleanly within 220px card height)
    lang_rows_svg: list[str] = []
    for idx, item in enumerate(languages):
        y_row = 78 + idx * 22
        pct_val = item["pct"]
        # Scale bar visually so 100% fills 330px and small languages remain visible
        fill_w = max(4.0, round(330.0 * min(pct_val, 100.0) / 100.0, 2))
        delay = f"{idx * 0.08:.2f}s"
        esc_name = html.escape(item["name"])
        size_txt = format_bytes(item["bytes"])

        lang_rows_svg.append(
            f'''      <g transform="translate(24, {y_row})">
        <circle cx="5" cy="7" r="3.8" fill="{item["color"]}" />
        <text x="18" y="11" class="font-sans" font-size="11.5" font-weight="500" fill="#f0f6fc">{esc_name}</text>
        <rect x="164" y="3" width="330" height="7.5" rx="3.75" fill="#0d1117" stroke="#21262d" stroke-width="1" />
        <rect x="164" y="3" width="{fill_w}" height="7.5" rx="3.75" fill="{item["color"]}" class="lang-bar" style="animation-delay: {delay};" />
        <text x="556" y="11" text-anchor="end" class="font-mono" font-size="11" font-weight="600" fill="#f0f6fc">{pct_val:.1f}%</text>
        <text x="652" y="11" text-anchor="end" class="font-mono" font-size="10.5" fill="#8b949e">{size_txt}</text>
      </g>'''
        )

    kpis = [
        {
            "x": 28,
            "y": 64,
            "label": "TOTAL COMMITS",
            "value": f"{stats['total_commits']:,}",
            "sub": stats["commit_note"],
            "accent": "#58a6ff",
            "icon": '<circle cx="8" cy="8" r="2.5" fill="none" stroke="#58a6ff" stroke-width="1.5" /><line x1="1" y1="8" x2="5.5" y2="8" stroke="#58a6ff" stroke-width="1.5" /><line x1="10.5" y1="8" x2="15" y2="8" stroke="#58a6ff" stroke-width="1.5" />',
        },
        {
            "x": 246,
            "y": 64,
            "label": "TOTAL STARS",
            "value": f"{stats['total_stars']:,}",
            "sub": "public repositories",
            "accent": "#39d353",
            "icon": '<polygon points="8,1.5 10,5.6 14.5,6.2 11.2,9.4 12,13.9 8,11.8 4,13.9 4.8,9.4 1.5,6.2 6,5.6" fill="none" stroke="#39d353" stroke-width="1.4" stroke-linejoin="round" />',
        },
        {
            "x": 28,
            "y": 180,
            "label": "PUBLIC REPOS",
            "value": f"{stats['public_repos']}",
            "sub": f"{active_repos} non-empty active",
            "accent": "#58a6ff",
            "icon": '<rect x="2.5" y="1.5" width="11" height="13" rx="1.8" fill="none" stroke="#58a6ff" stroke-width="1.4" /><line x1="5.5" y1="1.5" x2="5.5" y2="14.5" stroke="#58a6ff" stroke-width="1.2" />',
        },
        {
            "x": 246,
            "y": 180,
            "label": "ACTIVE LANGUAGES",
            "value": f"{len(stats['languages'])}",
            "sub": f"primary: {top_lang}",
            "accent": "#39d353",
            "icon": '<polyline points="5,4 1.5,8 5,12" fill="none" stroke="#39d353" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" /><polyline points="11,4 14.5,8 11,12" fill="none" stroke="#39d353" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" /><line x1="9" y1="3" x2="7" y2="13" stroke="#39d353" stroke-width="1.3" stroke-linecap="round" />',
        },
    ]

    kpi_svg: list[str] = []
    for card in kpis:
        kpi_svg.append(
            f'''    <g transform="translate({card["x"]}, {card["y"]})">
      <rect width="206" height="104" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1" />
      <rect x="0" y="16" width="3" height="24" rx="1.5" fill="{card["accent"]}" />
      <g transform="translate(18, 18)">{card["icon"]}</g>
      <text x="42" y="30" class="font-mono" font-size="10" font-weight="600" letter-spacing="0.8" fill="#8b949e">{card["label"]}</text>
      <text x="18" y="70" class="font-mono" font-size="28" font-weight="700" fill="#f0f6fc">{html.escape(card["value"])}</text>
      <text x="18" y="90" class="font-mono" font-size="10.5" fill="#8b949e">{html.escape(card["sub"])}</text>
    </g>'''
        )

    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 312" width="1200" height="312" role="img" aria-label="GitHub Telemetry and Language Distribution for {html.escape(stats["username"])}">
  <defs>
    <clipPath id="stats-clip">
      <rect x="0.5" y="0.5" width="1199" height="311" rx="10" />
    </clipPath>
    <clipPath id="stacked-bar-clip">
      <rect x="24" y="0" width="652" height="10" rx="5" />
    </clipPath>
    <pattern id="stats-grid" width="24" height="24" patternUnits="userSpaceOnUse">
      <path d="M 24 0 L 0 0 0 24" fill="none" stroke="#161b22" stroke-width="0.9" />
    </pattern>
    <style>
      .font-sans {{
        font-family: {FONT_SANS};
      }}
      .font-mono {{
        font-family: {FONT_MONO};
      }}
      @keyframes barGrow {{
        from {{
          transform: scaleX(0);
        }}
        to {{
          transform: scaleX(1);
        }}
      }}
      .lang-bar {{
        transform-box: fill-box;
        transform-origin: left center;
        animation: barGrow 0.9s cubic-bezier(0.22, 1, 0.36, 1) both;
      }}
    </style>
  </defs>

  <g clip-path="url(#stats-clip)">
    <rect width="1200" height="312" fill="#0d1117" />
    <rect width="1200" height="312" fill="url(#stats-grid)" />

    <!-- Header Bar -->
    <rect x="0" y="0" width="1200" height="44" fill="#161b22" fill-opacity="0.7" />
    <line x1="0" y1="44" x2="1200" y2="44" stroke="#30363d" stroke-width="1" />
    <rect x="28" y="17" width="8" height="8" rx="1.5" fill="#39d353" />
    <text x="44" y="25" class="font-mono" font-size="11.5" font-weight="600" letter-spacing="0.9" fill="#f0f6fc">TELEMETRY // GITHUB_METRICS</text>
    <text x="1172" y="25" text-anchor="end" class="font-mono" font-size="10" fill="#8b949e">SYNC: {now_str}</text>

    <!-- Left 2x2 KPI Grid -->
{chr(10).join(kpi_svg)}

    <!-- Right Language Distribution Panel -->
    <g transform="translate(472, 64)">
      <rect width="700" height="220" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1" />
      <text x="24" y="27" class="font-mono" font-size="11" font-weight="600" letter-spacing="0.8" fill="#f0f6fc">LANGUAGE_DISTRIBUTION</text>
      <text x="676" y="27" text-anchor="end" class="font-mono" font-size="10.5" fill="#8b949e">INDEXED CODE: {format_bytes(total_lang_bytes)}</text>

      <!-- Segmented Stacked Overview Bar -->
      <g transform="translate(0, 41)" clip-path="url(#stacked-bar-clip)">
        <rect x="24" y="0" width="652" height="10" fill="#0d1117" />
        {"".join(stacked_segments)}
      </g>
      <line x1="24" y1="64" x2="676" y2="64" stroke="#21262d" stroke-width="1" />

      <!-- Per-Language Animated Rows -->
{chr(10).join(lang_rows_svg)}
    </g>
  </g>

  <rect x="0.5" y="0.5" width="1199" height="311" rx="10" fill="none" stroke="#30363d" stroke-width="1" />
</svg>
'''


def render_projects_grid(stats: dict[str, Any]) -> str:
    featured = select_featured_repos(stats["repos"], stats["username"], limit=6)

    card_w = 368
    card_h = 148
    gap_x = 20
    gap_y = 16
    start_x = 28
    start_y = 64

    rows = max(1, (len(featured) + 2) // 3)
    total_h = start_y + rows * card_h + (rows - 1) * gap_y + 24

    cards_svg: list[str] = []
    for idx, repo in enumerate(featured):
        col = idx % 3
        row = idx // 3
        x = start_x + col * (card_w + gap_x)
        y = start_y + row * (card_h + gap_y)

        name = repo["name"]
        display_name = name if len(name) <= 23 else f"{name[:20]}..."
        lang = repo.get("language") or "Code"
        lang_color = LANGUAGE_COLORS.get(lang, "#8b949e")
        stars = int(repo.get("stars") or 0)
        pushed_date = (repo.get("pushed_at") or "")[:10] or "N/A"
        desc_lines = wrap_description(repo, width=42)

        desc_svg = ""
        for l_idx, line in enumerate(desc_lines):
            desc_svg += (
                f'<text x="18" y="{66 + l_idx * 17}" class="font-sans" '
                f'font-size="12" fill="#8b949e">{html.escape(line)}</text>'
            )

        star_color = "#f0f6fc" if stars > 0 else "#8b949e"
        star_stroke = "#39d353" if stars > 0 else "#8b949e"
        top_accent = "#58a6ff" if stars > 0 else "#30363d"

        cards_svg.append(
            f'''    <g transform="translate({x}, {y})">
      <rect width="{card_w}" height="{card_h}" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1" />
      <rect x="0" y="16" width="3" height="22" rx="1.5" fill="{top_accent}" />

      <!-- Repo Header -->
      <g transform="translate(18, 20)">
        <rect x="0" y="1" width="11" height="13" rx="1.6" fill="none" stroke="#8b949e" stroke-width="1.3" />
        <line x1="3" y1="1" x2="3" y2="14" stroke="#8b949e" stroke-width="1.1" />
      </g>
      <text x="38" y="32" class="font-mono" font-size="13" font-weight="600" fill="#58a6ff">{html.escape(display_name)}</text>
      <rect x="304" y="18" width="48" height="18" rx="4" fill="#0d1117" stroke="#30363d" stroke-width="1" />
      <text x="328" y="30" text-anchor="middle" class="font-mono" font-size="9" font-weight="600" fill="#8b949e">PUBLIC</text>

      <!-- Description -->
      {desc_svg}

      <!-- Footer -->
      <line x1="18" y1="108" x2="{card_w - 18}" y2="108" stroke="#21262d" stroke-width="1" />
      <circle cx="23" cy="126" r="4" fill="{lang_color}" />
      <text x="34" y="130" class="font-mono" font-size="11" fill="#f0f6fc">{html.escape(lang)}</text>

      <g transform="translate(148, 119)">
        <polygon points="7,1 8.8,4.7 12.9,5.3 9.9,8.1 10.6,12.2 7,10.3 3.4,12.2 4.1,8.1 1.1,5.3 5.2,4.7" fill="none" stroke="{star_stroke}" stroke-width="1.2" stroke-linejoin="round" />
        <text x="19" y="11" class="font-mono" font-size="11" font-weight="600" fill="{star_color}">{stars}</text>
      </g>

      <text x="{card_w - 18}" y="130" text-anchor="end" class="font-mono" font-size="10.5" fill="#8b949e">{pushed_date}</text>
    </g>'''
        )

    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 {total_h}" width="1200" height="{total_h}" role="img" aria-label="Selected Public Repositories for {html.escape(stats["username"])}">
  <defs>
    <clipPath id="projects-clip">
      <rect x="0.5" y="0.5" width="1199" height="{total_h - 1}" rx="10" />
    </clipPath>
    <pattern id="projects-grid-bg" width="24" height="24" patternUnits="userSpaceOnUse">
      <path d="M 24 0 L 0 0 0 24" fill="none" stroke="#161b22" stroke-width="0.9" />
    </pattern>
    <style>
      .font-sans {{
        font-family: {FONT_SANS};
      }}
      .font-mono {{
        font-family: {FONT_MONO};
      }}
    </style>
  </defs>

  <g clip-path="url(#projects-clip)">
    <rect width="1200" height="{total_h}" fill="#0d1117" />
    <rect width="1200" height="{total_h}" fill="url(#projects-grid-bg)" />

    <!-- Header Bar -->
    <rect x="0" y="0" width="1200" height="44" fill="#161b22" fill-opacity="0.7" />
    <line x1="0" y1="44" x2="1200" y2="44" stroke="#30363d" stroke-width="1" />
    <rect x="28" y="17" width="8" height="8" rx="1.5" fill="#58a6ff" />
    <text x="44" y="25" class="font-mono" font-size="11.5" font-weight="600" letter-spacing="0.9" fill="#f0f6fc">REPOSITORIES // SELECTED_PUBLIC_WORK</text>
    <text x="1172" y="25" text-anchor="end" class="font-mono" font-size="10" fill="#8b949e">RANKED BY STARS &amp; ACTIVITY</text>

    <!-- Repository Cards -->
{chr(10).join(cards_svg)}
  </g>

  <rect x="0.5" y="0.5" width="1199" height="{total_h - 1}" rx="10" fill="none" stroke="#30363d" stroke-width="1" />
</svg>
'''


def main() -> int:
    username = (
        os.environ.get("GITHUB_USERNAME")
        or os.environ.get("GITHUB_REPOSITORY_OWNER")
        or DEFAULT_USERNAME
    )
    token = os.environ.get("GITHUB_TOKEN") or None

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    stats = collect_github_stats(username, token)

    stats_svg = render_stats_card(stats)
    projects_svg = render_projects_grid(stats)

    stats_path = ASSETS_DIR / "stats-card.svg"
    projects_path = ASSETS_DIR / "projects-grid.svg"

    stats_path.write_text(stats_svg, encoding="utf-8")
    projects_path.write_text(projects_svg, encoding="utf-8")

    print(
        f"Generated {stats_path.relative_to(ROOT_DIR)} and "
        f"{projects_path.relative_to(ROOT_DIR)} for '{username}' "
        f"(commits={stats['total_commits']}, stars={stats['total_stars']}, "
        f"repos={stats['public_repos']}, langs={len(stats['languages'])})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
