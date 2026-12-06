# SPDX-FileCopyrightText: 2026 Bartosz Kuć
# SPDX-License-Identifier: MIT
"""nfz-mcp — MCP server for the Polish National Health Fund (NFZ) public API.

Wraps https://api.nfz.gov.pl/ — NFZ's public REST API for waiting list
lookups ("kolejki") and the benefit dictionary. No authentication, no
registration.

Primary use case: "how long is the wait for a cardiologist in Warsaw?"
answered locally without scraping. Also useful for building oncall
availability dashboards.

Tools: search_queues, search_benefits, list_provinces.

Author: Bartosz Kuć <firma@bartosza.pl>
Repo:   https://github.com/bartosz-kuc/honest-nfz-mcp
License: MIT
"""

import asyncio
import json
import re
from typing import Any

import requests
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

NFZ_BASE = "https://api.nfz.gov.pl/app-itl-api"
API_VERSION = "1.3"

PROVINCES = {
    "01": "DOLNOŚLĄSKIE",
    "02": "KUJAWSKO-POMORSKIE",
    "03": "LUBELSKIE",
    "04": "LUBUSKIE",
    "05": "ŁÓDZKIE",
    "06": "MAŁOPOLSKIE",
    "07": "MAZOWIECKIE",
    "08": "OPOLSKIE",
    "09": "PODKARPACKIE",
    "10": "PODLASKIE",
    "11": "POMORSKIE",
    "12": "ŚLĄSKIE",
    "13": "ŚWIĘTOKRZYSKIE",
    "14": "WARMIŃSKO-MAZURSKIE",
    "15": "WIELKOPOLSKIE",
    "16": "ZACHODNIOPOMORSKIE",
}

CASE_LABELS = {1: "stabilny", 2: "pilny"}
PROVINCE_RE = re.compile(r"^\d{2}$")

# NFZ API page-size maximum, and how many pages a locality search may scan.
NFZ_MAX_PAGE_SIZE = 25
LOCALITY_MAX_PAGES = 10


def _validate_province(p: str) -> str:
    p = p.strip()
    if not PROVINCE_RE.match(p) or p not in PROVINCES:
        raise ValueError(f"Province must be a 2-digit code in 01–16, got {p!r}. See list_provinces for the mapping.")
    return p


def _validate_case(c: int) -> int:
    c = int(c)
    if c not in (1, 2):
        raise ValueError(f"case must be 1 (stabilny) or 2 (pilny), got {c}")
    return c


def _get(path: str, params: dict) -> dict:
    params = {**params, "api-version": API_VERSION, "format": "json"}
    resp = requests.get(f"{NFZ_BASE}/{path}", params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def _simplify_queue_entry(item: dict) -> dict:
    a = item.get("attributes", {})
    dates = a.get("dates") or {}
    stats = a.get("statistics") or {}
    provider_data = stats.get("provider-data", {}) if isinstance(stats, dict) else {}
    return {
        "benefit": a.get("benefit"),
        "provider": a.get("provider"),
        "place": a.get("place"),
        "address": a.get("address"),
        "locality": a.get("locality"),
        "phone": a.get("phone"),
        "case": CASE_LABELS.get(a.get("case"), a.get("case")),
        "first_available_date": dates.get("date"),
        "date_situation_as_of": dates.get("date-situation-as-at"),
        "awaiting": provider_data.get("awaiting"),
        "average_period": provider_data.get("average-period"),
        "queue_active": a.get("queue"),
    }


server = Server("nfz")


async def _list_tools() -> list[Tool]:
    return [
        Tool(
            name="search_queues",
            description=(
                "Search NFZ waiting lists (kolejki) for a medical service in a province. Returns per provider the "
                "first-available date and average wait reported to NFZ — NFZ currently often leaves the date empty "
                "(null), so check the provider-reported statistics too. `benefit` is a partial (case-insensitive) match "
                "on the official service name — use `search_benefits` first if unsure. `case`: 1 = stabilny (routine), "
                "2 = pilny (urgent). `locality` is applied by the NFZ API, so the whole province is searched, not just "
                "the first result page; matches are also re-checked locally, scanning at most "
                f"{LOCALITY_MAX_PAGES} result pages of {NFZ_MAX_PAGE_SIZE}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "benefit": {"type": "string", "description": "Partial name of the medical service (e.g., 'ŚWIADCZENIA Z ZAKRESU OKULISTYKI', 'ODDZIAŁ KARDIOLOGICZNY')"},
                    "province": {"type": "string", "description": "2-digit province code (see list_provinces). E.g., 07 = MAZOWIECKIE."},
                    "case": {"type": "integer", "enum": [1, 2], "default": 1, "description": "1 = stabilny (routine), 2 = pilny (urgent)"},
                    "locality": {"type": "string", "description": "Optional city/district filter, case-insensitive substring (e.g., 'WARSZAWA' also matches 'WARSZAWA MOKOTÓW')."},
                    "limit": {"type": "integer", "default": 20, "description": "Max results to return (default 20, max 25 per NFZ API)"},
                },
                "required": ["benefit", "province"],
            },
        ),
        Tool(
            name="search_benefits",
            description=(
                "Search the NFZ benefit dictionary — the official service names that `search_queues` accepts. "
                "Use this to discover the exact wording before searching queues."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Partial name to search for (case-insensitive)"},
                    "limit": {"type": "integer", "default": 25, "description": "Max results (default 25)"},
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="list_provinces",
            description="Return the mapping of 2-digit province codes to voivodeship names used by NFZ.",
            inputSchema={"type": "object", "properties": {}},
        ),
    ]


async def _call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    if name == "list_provinces":
        return [TextContent(type="text", text=json.dumps(PROVINCES, ensure_ascii=False, indent=2))]

    if name == "search_benefits":
        query = arguments["name"].strip()
        if not query:
            raise ValueError("name must be non-empty")
        limit = min(int(arguments.get("limit", 25)), 25)
        data = _get("benefits", {"name": query, "limit": limit, "page": 1})
        return [TextContent(type="text", text=json.dumps({
            "count": data.get("meta", {}).get("count"),
            "benefits": data.get("data", []),
        }, ensure_ascii=False, indent=2))]

    if name == "search_queues":
        benefit = arguments["benefit"].strip()
        province = _validate_province(arguments["province"])
        case = _validate_case(arguments.get("case", 1))
        locality = (arguments.get("locality") or "").strip()
        locality_filter = locality.lower()
        limit = min(int(arguments.get("limit", 20)), NFZ_MAX_PAGE_SIZE)

        params = {"benefit": benefit, "province": province, "case": case}
        pages_scanned = 0
        page_cap_hit = False
        if locality_filter:
            # The NFZ API filters by locality itself (case-insensitive substring),
            # so matches beyond the first page are found. Re-check locally and
            # page further (up to LOCALITY_MAX_PAGES) if any entries get dropped.
            params["locality"] = locality
            # limit <= 0 goes to the API unchanged (default page or HTTP 400), as without a locality.
            page_size = NFZ_MAX_PAGE_SIZE if limit > 0 else limit
            entries = []
            total_count = None
            for page in range(1, LOCALITY_MAX_PAGES + 1):
                data = _get("queues", {**params, "limit": page_size, "page": page})
                pages_scanned = page
                if page == 1:
                    total_count = data.get("meta", {}).get("count")
                for item in data.get("data", []):
                    e = _simplify_queue_entry(item)
                    if e.get("locality") and locality_filter in e["locality"].lower():
                        entries.append(e)
                if len(entries) >= limit or not (data.get("links") or {}).get("next"):
                    break
            else:
                page_cap_hit = True
            if limit > 0:
                entries = entries[:limit]
        else:
            data = _get("queues", {**params, "limit": limit, "page": 1})
            total_count = data.get("meta", {}).get("count")
            entries = [_simplify_queue_entry(item) for item in data.get("data", [])]

        result = {
            "total_count_in_api": total_count,
            "returned": len(entries),
            "search": {
                "benefit": benefit,
                "province": province,
                "province_name": PROVINCES[province],
                "case": CASE_LABELS[case],
                "locality_filter": arguments.get("locality"),
            },
            "results": entries,
        }
        if locality_filter:
            result["pages_scanned"] = pages_scanned
            if page_cap_hit:
                result["note"] = (
                    f"Stopped after {LOCALITY_MAX_PAGES} pages of {NFZ_MAX_PAGE_SIZE}; "
                    "more matching providers may exist."
                )
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))]

    raise ValueError(f"Unknown tool: {name}")


async def on_list_tools(ctx, params) -> ListToolsResult:
    return ListToolsResult(tools=await _list_tools())


async def on_call_tool(ctx, params) -> CallToolResult:
    return CallToolResult(content=await _call_tool(params.name, params.arguments or {}))


server.add_request_handler("tools/list", types.PaginatedRequestParams, on_list_tools)
server.add_request_handler("tools/call", types.CallToolRequestParams, on_call_tool)


async def main():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def sync_main():
    """Sync entry point for console script."""
    asyncio.run(main())


if __name__ == "__main__":
    sync_main()
