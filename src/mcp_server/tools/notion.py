"""Notion REST API 기반 MCP 도구."""

import json
import os
import re
from typing import Any

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from common.config import require

_NOTION_API_BASE = "https://api.notion.com/v1"
_NOTION_VERSION = "2025-09-03"
_DATA_SOURCE_ENVS = (
    "NOTION_DOCUMENTS_DATA_SOURCE_ID",
    "NOTION_PERSONAS_DATA_SOURCE_ID",
    "NOTION_STORYBOARDS_DATA_SOURCE_ID",
    "NOTION_PUBLICATIONS_DATA_SOURCE_ID",
)
_SCHEMA_TYPES = {
    "rich_text": "text",
    "people": "person",
}
_DATE_KEY = re.compile(r"^date:(.+):(start|end|is_datetime)$")
# 공식 Notion MCP가 text/title/url 등에 붙이는 역슬래시 규칙과 맞춰 어댑터의 _unescaped를 상쇄한다
_MCP_ESCAPE = re.compile(r"([\\*~`$\[\]<>{}|^_:])")


def _escape_mcp(text: str) -> str:
    return _MCP_ESCAPE.sub(r"\\\1", text)


def _tool_error(
    code: str, *, status: int | None = None, retry_after: int | None = None
) -> ToolError:
    payload: dict[str, Any] = {"code": code}
    if status is not None:
        payload["status"] = status
    if retry_after is not None:
        payload["retry_after_seconds"] = retry_after
    return ToolError(json.dumps({"error": payload}))


def _retry_after(response: httpx.Response) -> int | None:
    if response.status_code != 429:
        return None
    raw = response.headers.get("Retry-After", "")
    digits = raw.lstrip("0")[:4] if raw.isascii() and raw.isdigit() else ""
    return int(digits) if digits else None


def _extract_uuid(value: str) -> str:
    """Notion URL, collection:// 주소, UUID에서 하이픈 포함 UUID를 꺼낸다."""
    path = re.split(r"[?#]", value.removeprefix("collection://"))[0]
    found = re.search(r"([0-9a-fA-F]{32})$", path.replace("-", ""))
    if found is None:
        raise _tool_error("validation_error")
    hex_id = found[1].lower()
    return f"{hex_id[:8]}-{hex_id[8:12]}-{hex_id[12:16]}-{hex_id[16:20]}-{hex_id[20:]}"


def _allowed_data_sources() -> set[str]:
    """서버 환경변수에 등록된 4개 데이터 소스 UUID만 허용한다."""
    allowed: set[str] = set()
    for name in _DATA_SOURCE_ENVS:
        raw = os.getenv(name, "").strip()
        if not raw:
            raise _tool_error("validation_error")
        allowed.add(_extract_uuid(raw))
    return allowed


def _require_allowed_data_source(raw_id: str, allowed: set[str]) -> str:
    ds_id = _extract_uuid(raw_id)
    if ds_id not in allowed:
        raise _tool_error("restricted_resource")
    return ds_id


def _page_data_source_id(page: dict[str, Any]) -> str:
    parent = page.get("parent")
    if not isinstance(parent, dict):
        return ""
    raw = parent.get("data_source_id") or parent.get("database_id") or ""
    if not isinstance(raw, str) or not raw:
        return ""
    return _extract_uuid(raw)


async def _notion_request(
    method: str, path: str, *, json_body: dict[str, Any] | None = None
) -> dict[str, Any]:
    token = require("NOTION_MCP_TOKEN")
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": _NOTION_VERSION,
    }
    try:
        async with httpx.AsyncClient(
            base_url=_NOTION_API_BASE, headers=headers, timeout=15.0
        ) as client:
            response = await client.request(method, path, json=json_body)
    except httpx.HTTPError:
        raise _tool_error("unavailable") from None
    if response.status_code >= 400:
        try:
            body = response.json()
        except ValueError:
            body = {}
        code = (
            body.get("code") if isinstance(body, dict) and isinstance(body.get("code"), str) else ""
        )
        if not code:
            code = "rate_limited" if response.status_code == 429 else "unknown_error"
        raise _tool_error(
            code,
            status=response.status_code,
            retry_after=_retry_after(response),
        )
    try:
        data = response.json()
    except ValueError:
        raise _tool_error("unknown_error", status=502) from None
    if not isinstance(data, dict):
        raise _tool_error("unknown_error", status=502)
    return data


def _schema_from_data_source(properties: dict[str, Any]) -> dict[str, Any]:
    schema: dict[str, Any] = {}
    for name, prop in properties.items():
        raw_type = str(prop.get("type", ""))
        mapped_type = _SCHEMA_TYPES.get(raw_type, raw_type)
        entry: dict[str, Any] = {"name": name, "type": mapped_type}
        if raw_type == "relation":
            relation = prop.get("relation", {})
            target = relation.get("data_source_id") or relation.get("database_id") or ""
            entry["dataSourceUrl"] = f"collection://{target}"
        elif raw_type in ("select", "multi_select", "status"):
            options = prop.get(raw_type, {}).get("options", [])
            entry["options"] = [{"name": o["name"]} for o in options]
        schema[name] = entry
    return schema


def _flatten_properties(properties: dict[str, Any]) -> dict[str, Any]:
    """Notion REST API 페이지 속성을 공식 Notion MCP 평탄화 형태로 바꾼다."""
    flat: dict[str, Any] = {}
    for name, prop in properties.items():
        ptype = prop.get("type")
        if ptype in ("title", "rich_text"):
            parts = prop.get(ptype) or []
            flat[name] = _escape_mcp("".join(str(part.get("plain_text", "")) for part in parts))
        elif ptype == "url":
            flat[name] = _escape_mcp(str(prop.get("url") or ""))
        elif ptype == "number":
            if prop.get("number") is not None:
                flat[name] = prop["number"]
        elif ptype in ("select", "status"):
            item = prop.get(ptype)
            if isinstance(item, dict) and item.get("name"):
                flat[name] = _escape_mcp(str(item["name"]))
        elif ptype == "multi_select":
            items = [o["name"] for o in prop.get("multi_select") or [] if o.get("name")]
            if items:
                flat[name] = items
        elif ptype == "relation":
            urls = [
                f"https://app.notion.com/p/{str(rel['id']).replace('-', '')}"
                for rel in prop.get("relation") or []
                if rel.get("id")
            ]
            if urls:
                flat[name] = urls
        elif ptype == "people":
            ids = [str(user["id"]) for user in prop.get("people") or [] if user.get("id")]
            if ids:
                flat[name] = ids
        elif ptype in ("created_time", "last_edited_time"):
            if prop.get(ptype):
                flat[name] = prop[ptype]
        elif ptype == "date":
            date_val = prop.get("date")
            if isinstance(date_val, dict) and date_val.get("start"):
                flat[f"date:{name}:start"] = date_val["start"]
                if date_val.get("end"):
                    flat[f"date:{name}:end"] = date_val["end"]
    return flat


def _to_api_properties(values: dict[str, Any], schema_properties: dict[str, Any]) -> dict[str, Any]:
    api_props: dict[str, Any] = {}
    date_groups: dict[str, dict[str, Any]] = {}

    for key, value in values.items():
        if matched := _DATE_KEY.fullmatch(key):
            col, part = matched[1], matched[2]
            if part != "is_datetime":
                date_groups.setdefault(col, {})[part] = value
            continue
        spec = schema_properties.get(key)
        if not isinstance(spec, dict):
            raise _tool_error("validation_error")
        ptype = spec.get("type")
        if ptype in ("title", "rich_text"):
            api_props[key] = {ptype: [{"text": {"content": str(value)}}]}
        elif ptype == "number":
            api_props[key] = {"number": value}
        elif ptype == "url":
            api_props[key] = {"url": str(value)}
        elif ptype in ("select", "status"):
            api_props[key] = {ptype: {"name": str(value)}}
        elif ptype == "multi_select":
            if not isinstance(value, list):
                raise _tool_error("validation_error")
            api_props[key] = {"multi_select": [{"name": str(item)} for item in value]}
        elif ptype == "relation":
            if not isinstance(value, list):
                raise _tool_error("validation_error")
            api_props[key] = {"relation": [{"id": _extract_uuid(str(item))} for item in value]}
        else:
            raise _tool_error("validation_error")

    for col, date_body in date_groups.items():
        spec = schema_properties.get(col)
        if not isinstance(spec, dict) or spec.get("type") != "date" or "start" not in date_body:
            raise _tool_error("validation_error")
        api_props[col] = {"date": date_body}

    return api_props


def _api_filter(filter_group: dict[str, Any]) -> dict[str, Any] | None:
    raw_filters = filter_group.get("filters")
    if not isinstance(raw_filters, list) or not raw_filters:
        return None
    converted: list[dict[str, Any]] = []
    for item in raw_filters:
        col = item.get("property")
        ptype = item.get("propertyType")
        val = (item.get("value") or {}).get("value")
        if not isinstance(col, str):
            raise _tool_error("validation_error")
        if ptype == "number":
            converted.append({"property": col, "number": {"equals": val}})
        elif ptype == "title":
            converted.append({"property": col, "title": {"equals": str(val)}})
        elif ptype == "text":
            converted.append({"property": col, "rich_text": {"equals": str(val)}})
        else:
            raise _tool_error("validation_error")
    if len(converted) == 1:
        return converted[0]
    operator = "or" if filter_group.get("operator") == "or" else "and"
    return {operator: converted}


def register_notion_tools(mcp: FastMCP) -> None:
    @mcp.tool(name="notion-fetch")
    async def notion_fetch(id: str) -> dict[str, Any]:
        """Notion 데이터 소스 스키마 또는 페이지 속성을 조회한다."""
        allowed = _allowed_data_sources()
        if id.startswith("collection://"):
            ds_id = _require_allowed_data_source(id, allowed)
            ds = await _notion_request("GET", f"/data_sources/{ds_id}")
            schema = _schema_from_data_source(ds.get("properties", {}))
            state = json.dumps(
                {"url": f"collection://{ds['id']}", "schema": schema},
                ensure_ascii=False,
            )
            return {"text": f"<data-source-state>\n{state}\n</data-source-state>"}

        page_id = _extract_uuid(id)
        page = await _notion_request("GET", f"/pages/{page_id}")
        parent_ds = _page_data_source_id(page)
        if parent_ds not in allowed:
            raise _tool_error("restricted_resource")
        page_url = str(page["url"])
        deleted = " deleted" if (page.get("in_trash") or page.get("archived")) else ""
        flat = _flatten_properties(page.get("properties", {}))
        text = (
            f'<page url="{page_url}"{deleted}>\n'
            "<ancestor-path>\n"
            f'<parent-data-source url="collection://{parent_ds}" name=""/>\n'
            "</ancestor-path>\n"
            "<properties>\n"
            f"{json.dumps(flat, ensure_ascii=False)}\n"
            "</properties>\n"
            "<content>\n"
            "<blank-page>"
        )
        return {"metadata": {"type": "page"}, "url": page_url, "text": text}

    @mcp.tool(name="notion-query-data-sources")
    async def notion_query_data_sources(data: dict[str, Any]) -> dict[str, Any]:
        """Notion 데이터 소스를 조건으로 조회한다."""
        allowed = _allowed_data_sources()
        source_url = str(data.get("data_source_url", ""))
        ds_id = _require_allowed_data_source(source_url, allowed)
        body: dict[str, Any] = {"page_size": int(data.get("limit", 2))}
        if filter_group := data.get("filter"):
            if api_filter := _api_filter(filter_group):
                body["filter"] = api_filter
        resp = await _notion_request("POST", f"/data_sources/{ds_id}/query", json_body=body)
        results = [
            _flatten_properties(page.get("properties", {})) | {"url": page["url"]}
            for page in resp.get("results", [])
            if not page.get("in_trash") and not page.get("archived")
        ]
        return {"results": results, "has_more": bool(resp.get("has_more", False))}

    @mcp.tool(name="notion-create-pages")
    async def notion_create_pages(
        parent: dict[str, Any],
        pages: list[dict[str, Any]],
        allow_async: bool = False,
    ) -> dict[str, Any]:
        """Notion 데이터 소스에 새 페이지를 만든다."""
        del allow_async
        allowed = _allowed_data_sources()
        if len(pages) != 1 or not isinstance(pages[0].get("properties"), dict):
            raise _tool_error("validation_error")
        ds_raw = parent.get("data_source_id")
        if not isinstance(ds_raw, str) or not ds_raw:
            raise _tool_error("validation_error")
        ds_id = _require_allowed_data_source(ds_raw, allowed)
        ds = await _notion_request("GET", f"/data_sources/{ds_id}")
        api_props = _to_api_properties(pages[0]["properties"], ds.get("properties", {}))
        created = await _notion_request(
            "POST",
            "/pages",
            json_body={
                "parent": {"type": "data_source_id", "data_source_id": ds_id},
                "properties": api_props,
            },
        )
        return {"pages": [{"id": created["id"], "url": created["url"]}]}

    @mcp.tool(name="notion-update-page")
    async def notion_update_page(
        page_id: str,
        command: str = "update_properties",
        properties: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Notion 페이지의 속성을 고친다."""
        allowed = _allowed_data_sources()
        if command != "update_properties" or not isinstance(properties, dict):
            raise _tool_error("validation_error")
        pid = _extract_uuid(page_id)
        current = await _notion_request("GET", f"/pages/{pid}")
        if _page_data_source_id(current) not in allowed:
            raise _tool_error("restricted_resource")
        api_props = _to_api_properties(properties, current.get("properties", {}))
        updated = await _notion_request(
            "PATCH",
            f"/pages/{pid}",
            json_body={"properties": api_props},
        )
        return {"id": updated["id"], "url": updated["url"]}
