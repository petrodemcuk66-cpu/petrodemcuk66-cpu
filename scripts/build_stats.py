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
    '"JetBrains Mono", Consolas, ui-monospace, SFMono-Regular, Menlo, Monaco, monospace'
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
) -> int:
    """Try search/commits first, then per-repo commit count, then contributions summary."""
    search_headers = dict(headers)
    search_headers["Accept"] = "application/vnd.github.cloak-preview+json"
    q = urllib.parse.quote(f"author:{username}")
    status, _, text = http_request(f"{API_BASE}/search/commits?q={q}", headers=search_headers)
    if status == 200:
        data = json.loads(text)
        if "total_count" in data:
            return int(data["total_count"])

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
        return total

    c_status, _, c_html = http_request(
        f"https://github.com/users/{username}/contributions",
        headers={"Accept": "text/html"},
    )
    if c_status == 200:
        m = re.search(r"([\d,]+)\s+contributions?\s+in\s+the\s+last\s+year", c_html)
        if m:
            return int(m.group(1).replace(",", ""))

    return 0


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

                for edge in (node.get("languages") or {}).get("edges") or []:
                    lname = edge["node"]["name"]
                    lsize = int(edge["size"] or 0)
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

            search_headers = dict(headers)
            search_headers["Accept"] = "application/vnd.github.cloak-preview+json"
            q = urllib.parse.quote(f"author:{username}")
            sc_status, _, sc_text = http_request(
                f"{API_BASE}/search/commits?q={q}", headers=search_headers
            )
            if sc_status == 200:
                sc_count = int(json.loads(sc_text).get("total_count") or 0)
                total_commits = max(sc_count, yearly_commits)
            else:
                total_commits = max(branch_commits_sum, yearly_commits)

            return {
                "username": username,
                "public_repos": int(gql_user["repositories"]["totalCount"]),
                "total_stars": total_stars,
                "total_commits": total_commits,
                "languages": lang_bytes,
                "repos": repos,
            }

    # REST fallback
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

    total_commits = fetch_commit_count_rest(username, raw_repos, headers)

    return {
        "username": username,
        "public_repos": int(user_data.get("public_repos") or len(repos)),
        "total_stars": total_stars,
        "total_commits": total_commits,
        "languages": lang_bytes,
        "repos": repos,
    }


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
    candidates.sort(key=lambda r: (r["stars"], r["pushed_at"]), reverse=True)
    return candidates[:limit]


def wrap_description(desc: str, width: int = 52) -> list[str]:
    lines = textwrap.wrap(desc.strip(), width=width, break_long_words=True, break_on_hyphens=True)
    if len(lines) > 2:
        second = lines[1]
        if len(second) > width - 3:
            second = second[: width - 3].rstrip()
        lines = [lines[0], f"{second}..."]
    return lines


def render_stats_card(stats: dict[str, Any]) -> str:
    languages = compute_language_breakdown(stats["languages"], max_items=6)

    # Stacked bar segments inside Language panel (width=436)
    bar_w = 436.0
    stacked_segments: list[str] = []
    if languages:
        pct_sum = sum(item["pct"] for item in languages) or 100.0
        cursor = 0.0
        for idx, item in enumerate(languages):
            seg_w = (
                max(0.0, bar_w - cursor)
                if idx == len(languages) - 1
                else round(bar_w * (item["pct"] / pct_sum), 2)
            )
            stacked_segments.append(
                f'<rect x="{cursor:.2f}" y="0" width="{max(seg_w, 2.0):.2f}" height="10" fill="{item["color"]}" />'
            )
            cursor += seg_w

    # Animated language rows (6 rows fit cleanly in 212px card)
    lang_rows_svg: list[str] = []
    for idx, item in enumerate(languages):
        y_row = 74 + idx * 22
        pct_val = item["pct"]
        fill_w = max(5.0, round(240.0 * min(pct_val, 100.0) / 100.0, 2))
        delay = f"{idx * 0.08:.2f}s"
        esc_name = html.escape(item["name"])

        lang_rows_svg.append(
            f'''      <g transform="translate(22, {y_row})">
        <circle cx="5" cy="7" r="4.5" fill="{item["color"]}" />
        <text x="18" y="11" class="font-sans" font-size="13.5" font-weight="600" fill="#f0f6fc">{esc_name}</text>
        <rect x="128" y="3" width="240" height="8" rx="4" fill="#0d1117" stroke="#21262d" stroke-width="1" />
        <rect x="128" y="3" width="{fill_w}" height="8" rx="4" fill="{item["color"]}" class="lang-bar" style="animation-delay: {delay};" />
        <text x="436" y="11" text-anchor="end" class="font-mono" font-size="13" font-weight="700" fill="#f0f6fc">{pct_val:.1f}%</text>
      </g>'''
        )

    kpis = [
        {
            "x": 20,
            "y": 20,
            "label": "Total Commits",
            "value": f"{stats['total_commits']:,}",
            "accent": "#58a6ff",
            "icon": '<circle cx="8" cy="8" r="2.8" fill="none" stroke="#58a6ff" stroke-width="1.6" /><line x1="1" y1="8" x2="5.2" y2="8" stroke="#58a6ff" stroke-width="1.6" /><line x1="10.8" y1="8" x2="15" y2="8" stroke="#58a6ff" stroke-width="1.6" />',
        },
        {
            "x": 200,
            "y": 20,
            "label": "Total Stars",
            "value": f"{stats['total_stars']:,}",
            "accent": "#39d353",
            "icon": '<polygon points="8,1.5 10,5.6 14.5,6.2 11.2,9.4 12,13.9 8,11.8 4,13.9 4.8,9.4 1.5,6.2 6,5.6" fill="none" stroke="#39d353" stroke-width="1.5" stroke-linejoin="round" />',
        },
        {
            "x": 20,
            "y": 132,
            "label": "Public Repos",
            "value": f"{stats['public_repos']}",
            "accent": "#58a6ff",
            "icon": '<rect x="2.5" y="1.5" width="11" height="13" rx="1.8" fill="none" stroke="#58a6ff" stroke-width="1.5" /><line x1="5.5" y1="1.5" x2="5.5" y2="14.5" stroke="#58a6ff" stroke-width="1.3" />',
        },
        {
            "x": 200,
            "y": 132,
            "label": "Languages",
            "value": f"{len(stats['languages'])}",
            "accent": "#39d353",
            "icon": '<polyline points="5,4 1.5,8 5,12" fill="none" stroke="#39d353" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" /><polyline points="11,4 14.5,8 11,12" fill="none" stroke="#39d353" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" /><line x1="9" y1="3" x2="7" y2="13" stroke="#39d353" stroke-width="1.4" stroke-linecap="round" />',
        },
    ]

    kpi_svg: list[str] = []
    for card in kpis:
        kpi_svg.append(
            f'''    <g transform="translate({card["x"]}, {card["y"]})">
      <rect width="166" height="100" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1" />
      <rect x="0" y="16" width="3" height="24" rx="1.5" fill="{card["accent"]}" />
      <g transform="translate(16, 18)">{card["icon"]}</g>
      <text x="40" y="31" class="font-sans" font-size="13.5" font-weight="600" fill="#8b949e">{card["label"]}</text>
      <text x="16" y="78" class="font-mono" font-size="34" font-weight="700" fill="#f0f6fc">{html.escape(card["value"])}</text>
    </g>'''
        )

    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 252" width="880" height="252" role="img" aria-label="GitHub Statistics and Language Distribution for {html.escape(stats["username"])}">
  <defs>
    <clipPath id="stats-clip">
      <rect x="0.5" y="0.5" width="879" height="251" rx="10" />
    </clipPath>
    <clipPath id="stacked-bar-clip">
      <rect x="0" y="0" width="436" height="10" rx="5" />
    </clipPath>
    <pattern id="stats-grid" width="22" height="22" patternUnits="userSpaceOnUse">
      <path d="M 22 0 L 0 0 0 22" fill="none" stroke="#161b22" stroke-width="0.9" />
    </pattern>
    <style>
      .font-sans {{
        font-family: {FONT_SANS};
      }}
      .font-mono {{
        font-family: {FONT_MONO};
      }}
      @keyframes barGrow {{
        from {{ transform: scaleX(0); }}
        to {{ transform: scaleX(1); }}
      }}
      .lang-bar {{
        transform-box: fill-box;
        transform-origin: left center;
        animation: barGrow 0.9s cubic-bezier(0.22, 1, 0.36, 1) both;
      }}
    </style>
  </defs>

  <g clip-path="url(#stats-clip)">
    <rect width="880" height="252" fill="#0d1117" />
    <rect width="880" height="252" fill="url(#stats-grid)" />

    <!-- Left 2x2 KPI Grid -->
{chr(10).join(kpi_svg)}

    <!-- Right Language Distribution Card -->
    <g transform="translate(380, 20)">
      <rect width="480" height="212" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1" />
      <text x="22" y="29" class="font-sans" font-size="15" font-weight="700" fill="#f0f6fc">Language Distribution</text>

      <!-- Segmented Overview Bar -->
      <g transform="translate(22, 42)" clip-path="url(#stacked-bar-clip)">
        <rect x="0" y="0" width="436" height="10" fill="#0d1117" />
        {"".join(stacked_segments)}
      </g>
      <line x1="22" y1="62" x2="458" y2="62" stroke="#21262d" stroke-width="1" />

      <!-- Language Rows -->
{chr(10).join(lang_rows_svg)}
    </g>
  </g>

  <rect x="0.5" y="0.5" width="879" height="251" rx="10" fill="none" stroke="#30363d" stroke-width="1" />
</svg>
'''


def render_projects_grid(stats: dict[str, Any]) -> str:
    featured = select_featured_repos(stats["repos"], stats["username"], limit=6)
    has_any_desc = any((r.get("description") or "").strip() for r in featured)

    card_w = 412
    card_h = 114 if has_any_desc else 88
    gap_x = 16
    gap_y = 14
    start_x = 20
    start_y = 20

    rows = max(1, (len(featured) + 1) // 2)
    total_h = start_y + rows * card_h + (rows - 1) * gap_y + 20

    cards_svg: list[str] = []
    for idx, repo in enumerate(featured):
        col = idx % 2
        row = idx // 2
        x = start_x + col * (card_w + gap_x)
        y = start_y + row * (card_h + gap_y)

        name = repo["name"]
        display_name = name if len(name) <= 32 else f"{name[:29]}..."
        lang = repo.get("language") or "Code"
        lang_color = LANGUAGE_COLORS.get(lang, "#8b949e")
        stars = int(repo.get("stars") or 0)
        pushed_date = (repo.get("pushed_at") or "")[:10] or "N/A"
        raw_desc = (repo.get("description") or "").strip()

        desc_svg = ""
        if has_any_desc and raw_desc:
            lines = wrap_description(raw_desc, width=52)
            for l_idx, line in enumerate(lines):
                desc_svg += (
                    f'<text x="18" y="{54 + l_idx * 16}" class="font-sans" '
                    f'font-size="12.5" fill="#8b949e">{html.escape(line)}</text>'
                )

        footer_y = card_h - 18
        divider_y = card_h - 38
        star_color = "#f0f6fc" if stars > 0 else "#8b949e"
        star_stroke = "#39d353" if stars > 0 else "#8b949e"
        top_accent = "#58a6ff" if stars > 0 else "#30363d"

        cards_svg.append(
            f'''    <g transform="translate({x}, {y})">
      <rect width="{card_w}" height="{card_h}" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1" />
      <rect x="0" y="14" width="3" height="22" rx="1.5" fill="{top_accent}" />

      <!-- Repo Name -->
      <g transform="translate(18, 17)">
        <rect x="0" y="1" width="11" height="13" rx="1.6" fill="none" stroke="#8b949e" stroke-width="1.4" />
        <line x1="3" y1="1" x2="3" y2="14" stroke="#8b949e" stroke-width="1.2" />
      </g>
      <text x="38" y="29" class="font-mono" font-size="15" font-weight="700" fill="#58a6ff">{html.escape(display_name)}</text>
      {desc_svg}

      <!-- Footer -->
      <line x1="18" y1="{divider_y}" x2="{card_w - 18}" y2="{divider_y}" stroke="#21262d" stroke-width="1" />
      <circle cx="24" cy="{footer_y - 4}" r="4.5" fill="{lang_color}" />
      <text x="36" y="{footer_y}" class="font-sans" font-size="13.5" font-weight="600" fill="#f0f6fc">{html.escape(lang)}</text>

      <g transform="translate(154, {footer_y - 11})">
        <polygon points="7,1 8.8,4.7 12.9,5.3 9.9,8.1 10.6,12.2 7,10.3 3.4,12.2 4.1,8.1 1.1,5.3 5.2,4.7" fill="none" stroke="{star_stroke}" stroke-width="1.3" stroke-linejoin="round" />
        <text x="20" y="11" class="font-mono" font-size="13" font-weight="700" fill="{star_color}">{stars}</text>
      </g>

      <text x="{card_w - 18}" y="{footer_y}" text-anchor="end" class="font-mono" font-size="12.5" font-weight="500" fill="#8b949e">{pushed_date}</text>
    </g>'''
        )

    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 {total_h}" width="880" height="{total_h}" role="img" aria-label="Selected Public Repositories for {html.escape(stats["username"])}">
  <defs>
    <clipPath id="projects-clip">
      <rect x="0.5" y="0.5" width="879" height="{total_h - 1}" rx="10" />
    </clipPath>
    <pattern id="projects-grid-bg" width="22" height="22" patternUnits="userSpaceOnUse">
      <path d="M 22 0 L 0 0 0 22" fill="none" stroke="#161b22" stroke-width="0.9" />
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
    <rect width="880" height="{total_h}" fill="#0d1117" />
    <rect width="880" height="{total_h}" fill="url(#projects-grid-bg)" />

    <!-- Repository Cards -->
{chr(10).join(cards_svg)}
  </g>

  <rect x="0.5" y="0.5" width="879" height="{total_h - 1}" rx="10" fill="none" stroke="#30363d" stroke-width="1" />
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
