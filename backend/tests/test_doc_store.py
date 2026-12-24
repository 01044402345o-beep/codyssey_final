"""Supabase 문서 저장소 — 네트워크 없음.  실행: cd backend && python -m unittest tests.test_doc_store"""
import importlib.util
import io
import json
import os
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

from app import doc_store, geo
from app.research import cache as rcache

ENV = {"DOC_STORE": "supabase", "SUPABASE_URL": "https://abc.supabase.co", "SUPABASE_SERVICE_KEY": "sb_secret_x"}


def load_geo_refresh():
    script = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "geo_refresh.py"
    spec = importlib.util.spec_from_file_location("geo_refresh_under_test", script)
    gr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gr)
    return gr


class Rest:
    """PostgREST 흉내: docs 표 하나."""

    def __init__(self):
        self.rows, self.requests = {}, []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(req.full_url).query))
        method = req.get_method()
        if method == "POST":
            for row in json.loads(req.data):
                self.rows[row["path"]] = row
            return io.BytesIO(b"")
        if method == "DELETE":
            for path in json.loads("[" + query["path"][len("in.("):-1] + "]"):
                self.rows.pop(path, None)
            return io.BytesIO(b"")
        if "path" in query:
            hits = [r for p, r in self.rows.items() if "eq." + p == query["path"]]
        else:
            hits = sorted((r for r in self.rows.values() if "eq." + r["parent"] == query["parent"]),
                          key=lambda r: r["path"])
            hits = hits[int(query["offset"]):int(query["offset"]) + int(query["limit"])]
        return io.BytesIO(json.dumps([{"path": r["path"], "data": r["data"]} for r in hits]).encode())


@mock.patch.dict(os.environ, ENV)
class DocStoreTest(unittest.TestCase):
    def setUp(self):
        self.rest = Rest()
        patcher = mock.patch.object(doc_store, "urlopen", self.rest)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_patch_then_get_returns_the_firestore_shape(self):
        fields = {"data": {"bytesValue": "aGk="}, "schema": {"integerValue": "1"}}
        doc_store.request("PATCH", "research_cities/JP_1/sections/guide", {"fields": fields})
        self.assertEqual(doc_store.request("GET", "research_cities/JP_1/sections/guide"), {"fields": fields})
        self.assertEqual(doc_store.request("GET", "research_cities/JP_2/sections/guide"), {})

    def test_collection_listing_pages_with_a_token(self):
        for i in range(5):
            doc_store.request("PATCH", f"geo_countries/A{i}", {"fields": {"n": {"integerValue": str(i)}}})
        first = doc_store.request("GET", "geo_countries?pageSize=3")
        second = doc_store.request("GET", "geo_countries?pageSize=3&pageToken=" + first["nextPageToken"])
        got = [d["fields"]["n"]["integerValue"] for d in first["documents"] + second["documents"]]
        self.assertEqual(got, ["0", "1", "2", "3", "4"])
        self.assertNotIn("nextPageToken", second)

    def test_personal_data_collections_are_refused(self):
        for path in ("users/u1", "evidence_archives/a", "deleted/u1"):
            with self.assertRaises(doc_store.DocStoreError):
                doc_store.request("GET", path)
        self.assertEqual(self.rest.requests, [])

    def test_secret_key_is_sent_as_apikey_only_and_legacy_jwt_also_as_bearer(self):
        doc_store.request("GET", "geo_meta/current")
        self.assertEqual(self.rest.requests[-1].get_header("Apikey"), "sb_secret_x")
        self.assertIsNone(self.rest.requests[-1].get_header("Authorization"))
        with mock.patch.dict(os.environ, {"SUPABASE_SERVICE_KEY": "eyJhbGci"}):
            doc_store.request("GET", "geo_meta/current")
        self.assertEqual(self.rest.requests[-1].get_header("Authorization"), "Bearer eyJhbGci")

    def test_missing_or_foreign_url_fails_instead_of_using_firestore(self):
        for url in ("", "http://abc.supabase.co", "https://evil.example"):
            with mock.patch.dict(os.environ, {"SUPABASE_URL": url}), self.assertRaises(doc_store.DocStoreError):
                doc_store.request("GET", "geo_meta/current")

    def test_http_error_becomes_doc_store_error_without_the_key(self):
        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, io.BytesIO(b""))

        with mock.patch.object(doc_store, "urlopen", boom), self.assertRaises(doc_store.DocStoreError) as ctx:
            doc_store.request("GET", "geo_meta/current")
        self.assertEqual(str(ctx.exception), "doc_store_http_401")

    def test_geo_and_research_cache_read_from_supabase(self):
        doc_store.request("PATCH", "geo_countries/KR", {"fields": {
            "iso2": {"stringValue": "KR"}, "name": {"stringValue": "Korea"}, "city_count": {"integerValue": "1"}}})
        self.assertEqual([c["iso2"] for c in geo.GeoStore().countries()], ["KR"])
        sources = [{"provider": "wikivoyage"}]
        self.assertTrue(rcache.ResearchCache(memory_max=0).put("research_cities", "KR_1", "guide", {"a": 1}, 60, sources))
        self.assertEqual(rcache.ResearchCache(memory_max=0).get("research_cities", "KR_1", "guide")["data"], {"a": 1})

    def test_geo_refresh_store_writes_reads_and_deletes(self):
        gr = load_geo_refresh()
        store = gr.SupabaseStore(self.rest)
        store.commit([{"update": {"name": store.name("geo_meta", "current"),
                                  "fields": {"version": {"stringValue": "v1"}}}},
                      {"update": {"name": store.name("geo_cities", "KR_000"), "fields": {}}}])
        self.assertEqual(store.get("geo_meta", "current"), {"version": "v1"})
        self.assertIsNone(store.get("geo_meta", "nothing"))
        store.commit([{"delete": store.name("geo_cities", "KR_000")}])
        self.assertEqual(sorted(self.rest.rows), ["geo_meta/current"])

    def test_geo_refresh_sends_big_loads_in_small_slow_tolerant_requests(self):
        gr = load_geo_refresh()
        seen, fail_once = [], [True]

        def opener(req, timeout=None):
            if fail_once.pop() if fail_once else False:
                raise TimeoutError()
            seen.append((len(req.data), timeout))
            return io.BytesIO(b"")

        store = gr.SupabaseStore(opener)
        store.commit([{"update": {"name": f"geo_cities/KR_{i:03}", "fields": {"data": {"bytesValue": "x" * 700_000}}}}
                      for i in range(6)])
        self.assertEqual(len(seen), 3)                                   # 2MB 씩, 끊긴 첫 요청은 다시 보낸다
        self.assertTrue(all(size <= 2_200_000 and timeout >= 120 for size, timeout in seen), seen)


class DisabledTest(unittest.TestCase):
    def test_off_unless_asked_for(self):
        with mock.patch.dict(os.environ, {"DOC_STORE": ""}):
            self.assertFalse(doc_store.enabled())


if __name__ == "__main__":
    unittest.main()
