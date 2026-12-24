"""Firestore 대신 Supabase(PostgREST)의 docs 표에 문서를 둔다. 표는 supabase/migrations/ 참고.

DOC_STORE=supabase, SUPABASE_URL, SUPABASE_SERVICE_KEY. 기본은 꺼짐(Firestore).
개인정보가 없는 컬렉션(COLLECTIONS)만 받는다. 경로와 응답 모양은 Firestore REST 그대로({"fields": …})라
부르는 쪽의 해석은 바뀌지 않는다. 표준 라이브러리만 쓴다(.github/scripts/geo_refresh.py 도 이 파일을 쓴다).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import urllib.error
import urllib.parse
from typing import Any, Iterable, Optional
from urllib.request import Request, urlopen

COLLECTIONS = ("geo_countries", "geo_cities", "geo_meta", "research_cities", "research_countries")
_URL = re.compile(r"^https://[a-z0-9]{1,40}\.supabase\.co/?$")


class DocStoreError(RuntimeError):
    pass


def enabled() -> bool:
    return (os.getenv("DOC_STORE") or "").strip().lower() == "supabase"


def _call(method: str, query: str, body: Any = None, opener=None, prefer: str = "", timeout: float = 20) -> Any:
    url = (os.getenv("SUPABASE_URL") or "").strip()
    key = (os.getenv("SUPABASE_SERVICE_KEY") or "").strip()
    if not _URL.match(url) or not key:
        raise DocStoreError("doc_store_not_configured")
    headers = {"apikey": key, "Content-Type": "application/json"}
    if key.startswith("eyJ"):                      # 예전 service_role JWT 만 Bearer 도 요구한다
        headers["Authorization"] = "Bearer " + key
    if prefer:
        headers["Prefer"] = prefer
    data = None if body is None else json.dumps(body).encode()
    req = Request(url.rstrip("/") + "/rest/v1/docs" + query, data=data, method=method, headers=headers)
    try:
        with (opener or urlopen)(req, timeout=timeout) as res:
            raw = res.read()
        return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raise DocStoreError("doc_store_http_%d" % exc.code) from exc
    except (OSError, ValueError) as exc:
        raise DocStoreError("doc_store_unreachable") from exc


def _check(path: str) -> str:
    if path.split("/", 1)[0] not in COLLECTIONS:
        raise DocStoreError("doc_store_collection_refused")
    return path


def upsert(docs: Iterable[tuple], opener=None, timeout: float = 20) -> None:
    """(경로, fields) 여러 개를 통째로 갈아쓴다."""
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    rows = [{"path": _check(p), "parent": p.rsplit("/", 1)[0], "data": f, "updated_at": now} for p, f in docs]
    if rows:
        _call("POST", "?on_conflict=path", rows, opener, prefer="resolution=merge-duplicates,return=minimal", timeout=timeout)


def delete(paths: Iterable[str], opener=None) -> None:
    quoted = ",".join(json.dumps(_check(p)) for p in paths)
    if quoted:
        _call("DELETE", "?path=" + urllib.parse.quote("in.(%s)" % quoted, safe=""), opener=opener)


def request(method: str, subpath: str, body: Optional[dict] = None, opener=None) -> dict:
    """FirebaseAdmin.firestore() 와 같은 호출: GET 문서·GET 컬렉션?pageSize=&pageToken=·PATCH 문서."""
    path, _, query = subpath.strip("/").partition("?")
    _check(path)
    if method == "PATCH":
        upsert([(path, (body or {}).get("fields") or {})], opener)
        return body or {}
    if method != "GET":
        raise DocStoreError("doc_store_method_refused")
    if len(path.split("/")) % 2 == 0:              # 문서
        rows = _call("GET", "?select=data&path=" + urllib.parse.quote("eq." + path, safe=""), opener=opener)
        return {"fields": rows[0]["data"]} if rows else {}
    params = dict(urllib.parse.parse_qsl(query))
    size, start = int(params.get("pageSize") or 300), int(params.get("pageToken") or 0)
    rows = _call("GET", "?" + urllib.parse.urlencode(
        {"select": "data", "parent": "eq." + path, "order": "path", "limit": size, "offset": start}),
        opener=opener) or []
    page: dict = {"documents": [{"fields": r["data"]} for r in rows]}
    if len(rows) == size:
        page["nextPageToken"] = str(start + size)
    return page
