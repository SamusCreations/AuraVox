"""
Búsqueda web para los asistentes de assistants.yaml.

Usa DuckDuckGo (paquete `ddgs`, sin API key): resultados web y, si la
pregunta es de algo que está pasando ahora, también noticias de la última
semana. Los resultados se ordenan por cuánto se parecen a la consulta (no por
lo nuevos que son: una noticia de hoy que no tiene nada que ver ya no gana) y
de los mejores se lee la página para sacar los párrafos que responden: el
fragmento corto del buscador muchas veces no trae el dato.

`on_progress(evento)` (opcional) recibe cada paso, para el visor de la
búsqueda en el chat: {"phase": "start" | "results" | "reading" | "read" |
"done" | "error", ...}. Se llama siempre desde el hilo que llamó a
`search`.

Si no hay conexión o la búsqueda falla se devuelve el aviso como texto en
vez de lanzar una excepción: el modelo sigue respondiendo con lo que sabe.
"""
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

import requests
from ddgs import DDGS

from app.tools.nearby_places import FIND_PLACE_TOOL, NEARBY_PLACES_TOOL, call_nearby_tool

CONFIG = {
    "max_results": 8,  # los que ve el modelo
    "fetch_results": 12,  # los que se piden para poder ordenarlos
    "read_pages": 3,  # páginas que se leen de las mejor puntuadas
    "read_timeout": 4.0,  # segundos por página
    "read_budget": 5.0,  # segundos en total leyendo páginas
    "extract_chars": 700,  # lo que se saca de cada página
    # Motores que se consultan a la vez (ddgs): cada uno falla o devuelve
    # basura de vez en cuando (visto: enlaces relativos "/go/v1/…", ninguno
    # o resultados sin relación); juntos y ordenados por relevancia, la
    # búsqueda es estable.
    "backends": ("bing", "brave", "yahoo", "duckduckgo"),
}

# Videos y redes: el texto de la página no se puede leer y casi nunca trae el
# dato; quedan en la lista pero detrás de lo demás.
_LOW_VALUE = ("tiktok.com", "youtube.com", "facebook.com", "instagram.com", "pinterest.", "x.com", "twitter.com")

WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "Search the internet for facts you can't know for sure: news, prices, results, people, events, "
            "versions, anything recent, or when the user asks you to look something up. Not for weather "
            "(get_weather), places (find_place / find_nearby_places) or counting days between dates (date_calc)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "What to search, as a few specific keywords with proper names, in the language the "
                        "best sources would use. For recent things put the year or exact date (it's in your "
                        "context), never words like 'today'."
                    ),
                },
                "recent": {
                    "type": "boolean",
                    "description": "true if it's about something happening now or in the last few days (adds the latest news).",
                },
            },
            "required": ["query"],
        },
    },
}

DATE_CALC_TOOL = {
    "type": "function",
    "function": {
        "name": "date_calc",
        "description": (
            "Exact calendar math, so you never count days by hand: how many days from today (or from_date) "
            "until/since a date (days until Christmas, since a birthday), the date N days after/before a date, "
            "or which weekday a date is."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "The target date as YYYY-MM-DD (work it out from today's date in your context)."},
                "from_date": {"type": "string", "description": "Start date as YYYY-MM-DD. Empty = today."},
                "add_days": {"type": "integer", "description": "Only to get the date N days after `date` (negative = before)."},
            },
            "required": ["date"],
        },
    },
}

TOOLS = [WEB_SEARCH_TOOL, DATE_CALC_TOOL, NEARBY_PLACES_TOOL, FIND_PLACE_TOOL]

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0 Safari/537.36",
    "Accept-Language": "es,en;q=0.8",
}


# ── Relevancia ─────────────────────────────────────────────────────────

def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", (text or "").lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def _terms(text: str) -> list:
    """Palabras de 3+ letras o cualquier número, sin tildes ni mayúsculas
    (vale para cualquier idioma con espacios)."""
    return [w for w in re.findall(r"\w+", _fold(text)) if len(w) >= 3 or w.isdigit()]


def _weights(query: str, docs: list) -> dict:
    """Peso de cada palabra de la consulta: las que salen en casi todos los
    resultados ("para", "the", "2026") cuentan menos que las que distinguen
    (los nombres propios). Sin listas de palabras por idioma."""
    terms = set(_terms(query))
    if not terms:
        return {}
    n = max(len(docs), 1)
    folded = [set(_terms(d)) for d in docs]
    weights = {}
    for term in terms:
        df = sum(1 for d in folded if term in d)
        weights[term] = 1.0 - 0.7 * (df / n) if n >= 4 else 1.0
    return weights


def _score(weights: dict, title: str, body: str) -> float:
    if not weights:
        return 0.0
    t, b = set(_terms(title)), set(_terms(body))
    got = sum(w * (2 if term in t else 1 if term in b else 0) for term, w in weights.items())
    return got / (2 * sum(weights.values()))


# ── Buscar ─────────────────────────────────────────────────────────────

def _ddg(kind: str, query: str, n: int, timelimit: str = None, backend: str = "auto") -> list:
    # region="wt-wt" (sin sesgo geográfico): el default de ddgs ("us-en")
    # privilegia fuentes en inglés aunque la consulta venga en español.
    ddgs = DDGS(timeout=6)
    if kind == "news":
        return ddgs.news(query, max_results=n, region="wt-wt", timelimit=timelimit) or []
    return ddgs.text(query, max_results=n, region="wt-wt", timelimit=timelimit, backend=backend) or []


def _normalize(raw: dict, kind: str) -> dict:
    url = (raw.get("href") or raw.get("url") or "").strip()
    if not url.startswith("http"):
        url = ""  # enlace roto del motor ("/go/v1/…"): queda el texto, sin enlace
    return {
        "title": (raw.get("title") or "").strip(),
        "snippet": (raw.get("body") or "").strip(),
        "url": url,
        "domain": urlparse(url).netloc.removeprefix("www."),
        "date": (raw.get("date") or "")[:10] if kind == "news" else "",
        "source": raw.get("source") or "",
        "kind": kind,
    }


def _gather(query: str, recent: bool) -> list:
    """Web (+ noticias de la última semana si `recent`), sin repetidos."""
    jobs = [("text", None, b) for b in CONFIG["backends"]] + ([("news", "w", "auto")] if recent else [])
    found, errors = [], []
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {pool.submit(_ddg, kind, query, CONFIG["fetch_results"], limit, backend): kind
                   for kind, limit, backend in jobs}
        for fut in as_completed(futures):
            try:
                found.extend(_normalize(r, futures[fut]) for r in fut.result())
            except Exception as e:  # noqa: BLE001
                errors.append(e)
    if not found and errors:
        raise errors[0]
    seen, unique = set(), []
    for r in found:
        key = r["url"].rstrip("/").lower() or _fold(r["title"])
        if key and key not in seen:
            seen.add(key)
            unique.append(r)
    return unique


def _rank(query: str, results: list, recent: bool) -> list:
    weights = _weights(query, [r["title"] + " " + r["snippet"] for r in results])
    for r in results:
        r["score"] = _score(weights, r["title"], r["snippet"])
        if recent and r["kind"] == "news":
            r["score"] += 0.1  # lo nuevo desempata, no manda
        if not r["url"] or any(d in r["domain"] for d in _LOW_VALUE):
            r["score"] -= 0.15
    results.sort(key=lambda r: r["score"], reverse=True)
    # Lo que no comparte nada con la consulta sobra si hay suficiente de lo otro
    # (visto: «días que faltan para Navidad» con recent devolvía «Steam Replay»).
    relevant = [r for r in results if r["score"] >= 0.15]
    if len(relevant) >= 3:
        results = relevant
    return results[:CONFIG["max_results"]]


# ── Leer las páginas ───────────────────────────────────────────────────

def _page_text(url: str) -> str:
    r = requests.get(url, headers=_HEADERS, timeout=CONFIG["read_timeout"], stream=True)
    r.raise_for_status()
    if "html" not in (r.headers.get("Content-Type") or "html"):
        return ""
    raw = r.raw.read(1_500_000, decode_content=True)
    r.close()
    import lxml.html

    # Primero UTF-8 (lo que usan casi todas); si no cuadra, lo que dice el
    # servidor (visto: "tÃ­tulos" al dejar que lxml adivinara).
    try:
        html = raw.decode("utf-8")
    except UnicodeDecodeError:
        html = raw.decode(r.encoding or "latin-1", errors="replace")
    html = re.sub(r"^\s*<\?xml[^>]*>", "", html)  # lxml no acepta la declaración en un str
    doc = lxml.html.fromstring(html)
    for bad in doc.xpath("//script|//style|//noscript|//nav|//header|//footer|//aside|//form|//svg|//iframe"):
        bad.drop_tree()
    blocks = []
    for el in doc.xpath("//p|//li|//td|//h1|//h2|//h3|//dd|//blockquote"):
        text = " ".join(el.text_content().split())
        if len(text) >= 40:
            blocks.append(text)
    return "\n".join(dict.fromkeys(blocks))  # sin párrafos repetidos


def _best_passages(query: str, text: str, limit: int) -> str:
    """Los párrafos de la página que más se parecen a la consulta, en orden."""
    paras = [p for p in text.split("\n") if p]
    if not paras:
        return ""
    weights = _weights(query, paras)
    scored = [(_score(weights, "", p), i) for i, p in enumerate(paras)]
    top = max((sc for sc, _ in scored), default=0)
    # Solo los que se acercan al mejor: un párrafo que comparte un "para" con
    # la consulta (el aviso de cookies) no es un pasaje que responda.
    best = sorted((s for s in scored if s[0] > 0 and s[0] >= top * 0.5), reverse=True)[:4]
    out, used = [], 0
    for _, i in sorted(best, key=lambda s: s[1]):
        piece = paras[i][: limit - used]
        out.append(piece)
        used += len(piece)
        if used >= limit:
            break
    return " … ".join(out)


def _read_pages(query: str, results: list, progress) -> None:
    targets = [r for r in results if r["url"] and not any(d in r["domain"] for d in _LOW_VALUE)][:CONFIG["read_pages"]]
    if not targets:
        return
    for r in targets:
        progress({"phase": "reading", "url": r["url"], "domain": r["domain"]})
    pool = ThreadPoolExecutor(max_workers=len(targets))
    futures = {pool.submit(_page_text, r["url"]): r for r in targets}
    try:
        for fut in as_completed(futures, timeout=CONFIG["read_budget"]):
            r = futures[fut]
            try:
                r["extract"] = _best_passages(query, fut.result(), CONFIG["extract_chars"])
            except Exception:  # noqa: BLE001 — una página que no carga no corta la búsqueda
                r["extract"] = ""
            progress({"phase": "read", "url": r["url"], "ok": bool(r["extract"])})
    except TimeoutError:
        for fut, r in futures.items():
            if not fut.done():
                progress({"phase": "read", "url": r["url"], "ok": False})
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# ── Para el modelo ─────────────────────────────────────────────────────

def _as_text(query: str, results: list) -> str:
    lines = [f"Web results for «{query}» (searched {time.strftime('%Y-%m-%d')}):"]
    for i, r in enumerate(results, start=1):
        meta = ", ".join(x for x in (r["source"] or r["domain"], r["date"]) if x)
        lines.append(f"[{i}] {r['title']}{f' ({meta})' if meta else ''} — {r['snippet']}")
        if r.get("extract"):
            lines.append(f"    From the page: {r['extract']}")
    lines.append(
        "Answer only with what these results actually say, and mention the source. If they don't contain the "
        "answer, say so plainly instead of guessing a figure (dates and counts from today's date you can work out "
        "yourself)."
    )
    return "\n".join(lines)


def search(query: str, recent: bool = False, on_progress=None) -> dict:
    """{"text": lo que ve el modelo, "results": [...], "error": str | None}."""
    t0 = time.time()

    def progress(ev):
        if on_progress:
            on_progress(ev)

    query = (query or "").strip()
    progress({"phase": "start", "query": query, "recent": bool(recent)})
    if not query:
        progress({"phase": "error", "message": "empty query"})
        return {"text": "No search query was given.", "results": [], "error": "empty"}
    try:
        results = _rank(query, _gather(query, recent), recent)
    except Exception as e:  # noqa: BLE001
        progress({"phase": "error", "message": str(e)})
        return {"text": f"The web search failed right now ({e}). Answer with what you already know and say so.",
                "results": [], "error": str(e)}
    if not results:
        progress({"phase": "done", "seconds": round(time.time() - t0, 1), "count": 0})
        return {"text": f"The search for «{query}» returned no results.", "results": [], "error": None}
    progress({"phase": "results", "results": [
        {k: r[k] for k in ("title", "url", "domain", "snippet", "date")} for r in results]})
    _read_pages(query, results, progress)
    progress({"phase": "done", "seconds": round(time.time() - t0, 1), "count": len(results),
              "read": [r["url"] for r in results if r.get("extract")]})
    return {"text": _as_text(query, results), "results": results, "error": None}


def web_search(query: str, recent: bool = False, on_progress=None) -> str:
    """Resumen en texto plano de los resultados, o un aviso de error."""
    return search(query, recent, on_progress)["text"]


def date_calc(arguments: dict) -> str:
    """Cuentas de calendario exactas (el modelo pequeño se equivocaba: «faltan
    40 días para Navidad» un 16 de diciembre)."""
    from datetime import date, timedelta

    def parse(value, default=None):
        value = str(value or "").strip()[:10]
        return date.fromisoformat(value) if value else default

    try:
        target = parse(arguments.get("date"))
        start = parse(arguments.get("from_date"), date.today())
    except ValueError as e:
        return f"Invalid date ({e}); use YYYY-MM-DD."
    if target is None:
        return "No date was given."
    fmt = lambda d: f"{d:%A} {d.isoformat()}"  # noqa: E731
    if arguments.get("add_days") not in (None, "", 0):
        try:
            n = int(arguments["add_days"])
        except (TypeError, ValueError):
            return "add_days must be a whole number."
        return f"{fmt(target)} {'+' if n >= 0 else '-'} {abs(n)} days = {fmt(target + timedelta(days=n))}."
    days = (target - start).days
    weeks, rest = divmod(abs(days), 7)
    span = f" ({weeks} week{'s' * (weeks != 1)}{f' and {rest} day' + 's' * (rest != 1) if rest else ''})" if weeks else ""
    if days == 0:
        return f"{fmt(target)} is today."
    when = "from now" if days > 0 else "ago"
    return f"From {fmt(start)} to {fmt(target)}: {abs(days)} day{'s' * (abs(days) != 1)}{span} {when}."


def call_tool(name: str, arguments: dict) -> str:
    if name == "web_search":
        return web_search(str(arguments.get("query") or ""), bool(arguments.get("recent")))
    if name == "date_calc":
        return date_calc(arguments)
    nearby_result = call_nearby_tool(name, arguments)
    if nearby_result is not None:
        return nearby_result
    return f"Unknown tool: {name}"
