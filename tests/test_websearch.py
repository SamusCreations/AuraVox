"""Web search ranking, page passages, progress events and date_calc, plus the
"no road route" check of find_place. No network: the search engines, the
pages and the routing service are replaced by fakes.
Run: python tests/test_websearch.py (from the AuraVox folder).
"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.tools import nearby_places, websearch  # noqa: E402

FAKE = {
    "bing": [
        {"title": "Steam Replay 2026: cómo ver tu resumen", "href": "https://a.com/steam", "body": "Los juegos que faltan"},
        {"title": "¿Cuántos días faltan para Navidad 2026?", "href": "https://b.com/navidad", "body": "Cuenta regresiva al 25 de diciembre"},
    ],
    "brave": [
        {"title": "Cuenta atrás para Navidad", "href": "/go/v1/broken", "body": "Faltan días para Navidad 2026"},
        {"title": "¿Cuántos días faltan para Navidad 2026?", "href": "https://b.com/navidad", "body": "duplicado"},
    ],
    "yahoo": [
        {"title": "Navidad 2026 en TikTok", "href": "https://www.tiktok.com/x", "body": "días faltan navidad"},
        {"title": "Feriados de diciembre y Navidad", "href": "https://c.com/feriados", "body": "Navidad cae en viernes"},
    ],
    "duckduckgo": [],
}

PAGE = ("<html><head><script>var x=1;</script></head><body><nav>Menú principal con muchos enlaces de navegación</nav>"
        "<p>Este sitio usa cookies para mejorar tu experiencia de navegación y publicidad.</p>"
        "<p>Al 16/12/2026, faltan 9 días para Navidad, que cae el viernes 25 de diciembre.</p></body></html>")


class FakeResponse:
    def __init__(self, body: str):
        self.headers = {"Content-Type": "text/html; charset=utf-8"}
        self.encoding = "utf-8"
        self.raw = mock.Mock()
        self.raw.read.return_value = body.encode("utf-8")

    def raise_for_status(self):
        pass

    def close(self):
        pass


def fake_ddg(kind, query, n, timelimit=None, backend="auto"):
    return FAKE.get(backend, []) if kind == "text" else []


class WebSearchTest(unittest.TestCase):
    def run_search(self, query, events=None):
        with mock.patch.object(websearch, "_ddg", fake_ddg), \
                mock.patch.object(websearch.requests, "get", lambda *a, **k: FakeResponse(PAGE)):
            return websearch.search(query, False, on_progress=events.append if events is not None else None)

    def test_relevant_first_and_noise_dropped(self):
        result = self.run_search("cuántos días faltan para navidad 2026")
        titles = [r["title"] for r in result["results"]]
        self.assertEqual(titles[0], "¿Cuántos días faltan para Navidad 2026?")
        self.assertNotIn("Steam Replay 2026: cómo ver tu resumen", titles[:2])
        self.assertEqual(len([t for t in titles if "Cuántos" in t]), 1)  # same URL from two engines: once

    def test_broken_links_and_videos(self):
        result = self.run_search("cuántos días faltan para navidad 2026")
        broken = next(r for r in result["results"] if r["title"] == "Cuenta atrás para Navidad")
        self.assertEqual(broken["url"], "")
        tiktok = next(r for r in result["results"] if "tiktok" in r["domain"])
        self.assertNotIn("extract", tiktok)  # never read

    def test_page_passage_and_events(self):
        events = []
        result = self.run_search("cuántos días faltan para navidad 2026", events)
        self.assertIn("faltan 9 días", result["text"])
        self.assertNotIn("cookies", result["results"][0].get("extract", ""))
        phases = [e["phase"] for e in events]
        self.assertEqual(phases[0], "start")
        self.assertIn("results", phases)
        self.assertIn("reading", phases)
        self.assertEqual(phases[-1], "done")

    def test_search_failure_is_text(self):
        def boom(*a, **k):
            raise RuntimeError("offline")

        events = []
        with mock.patch.object(websearch, "_ddg", boom):
            result = websearch.search("algo", on_progress=events.append)
        self.assertIn("failed", result["text"])
        self.assertEqual(events[-1]["phase"], "error")

    def test_date_calc(self):
        out = websearch.date_calc({"date": "2026-12-25", "from_date": "2026-12-16"})
        self.assertIn("9 days", out)
        self.assertIn("Friday", out)
        self.assertIn("2027-01-15", websearch.date_calc({"date": "2026-12-16", "add_days": 30}))
        self.assertIn("ago", websearch.date_calc({"date": "2026-12-01", "from_date": "2026-12-16"}))
        self.assertIn("Invalid", websearch.date_calc({"date": "16/12/2026"}))


class FindPlaceTest(unittest.TestCase):
    def test_no_road_across_the_sea(self):
        far = [{"lat": "40.4531", "lon": "-3.6883", "name": "Bernabéu", "display_name": "Bernabéu, Madrid, España",
                "importance": 0.6, "class": "leisure"}]
        resp = mock.Mock()
        resp.json.return_value = far
        with mock.patch.object(nearby_places, "_home_coords", return_value=(10.07, -84.35)), \
                mock.patch.object(nearby_places, "_home_country_code", return_value=""), \
                mock.patch.object(nearby_places.requests, "get", return_value=resp), \
                mock.patch.object(nearby_places, "_route", return_value=(790.0, 545.0)):
            out = nearby_places.locate_place({"place_type": "specific_place", "place": "Bernabéu"})
        self.assertIn("no road route", out["text"])
        self.assertNotIn("790", out["text"])


if __name__ == "__main__":
    unittest.main()
