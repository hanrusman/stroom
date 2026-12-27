"""De dagpodcast als RSS-feed, voor een podcastapp.

Eén vast, ondertekend adres (services/podcast_plan.py). De feed toont de afleveringen
waarvan de luisterlink nog werkt. Hij staat op `itunes:block`: het is een feed voor
één luisteraar en hij hoort niet in een openbare catalogus.
"""
import re
from email.utils import format_datetime
from html import escape
from itertools import zip_longest
from pathlib import Path
from xml.etree import ElementTree as ET

from services import podcast_daily as pd
from services import podcast_page as page
from services import podcast_plan as planner
from services import podcast_script as ps

ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM = "http://www.w3.org/2005/Atom"
ET.register_namespace("itunes", ITUNES)
ET.register_namespace("atom", ATOM)
TITLE = "Stroom Dagpodcast"
COVER = Path(__file__).resolve().parent.parent / "assets" / "dagpodcast-omslag.jpg"
ABOUT = "Elke dag een aflevering uit je eigen bronnen in Stroom."
_CONTROL = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _add(parent, tag, text=None, **attributes):
    node = ET.SubElement(parent, tag, {name: _CONTROL.sub("", str(value)) for name, value in attributes.items()})
    if text is not None:
        node.text = _CONTROL.sub("", str(text))
    return node


def _intro(meta, summary):
    """De eigen inleiding, of de eerste gewone alinea van de samenvatting."""
    if meta.get("intro"):
        return meta["intro"]
    for part in re.split(r"\n\s*\n", summary or ""):
        text = re.sub(r"[*_`]", "", part).strip()
        if len(text.split()) >= 12 and not re.match(r"(#|[-+>|]|\d+\.)", text):
            return " ".join(text.split())[:600]
    return ""


def _clock(seconds):
    minutes, second = divmod(int(seconds), 60)
    return f"{minutes // 60}:{minutes % 60:02d}:{second:02d}" if minutes >= 60 else f"{minutes}:{second:02d}"


def shownotes(row, extras=None):
    """HTML voor de podcastapp: waar het over gaat, de lessenpagina, de onderdelen en hun bronnen."""
    extras = extras or {}
    meta, key = page.meta_of(row["script_meta"]), str(row["id"])
    parts = []
    if intro := _intro(meta, (extras.get("summaries") or {}).get(key)):
        parts.append(f"<p>{escape(intro)}</p>")
    if key in (extras.get("summaries") or {}) and (url := page.page_url(key)):
        parts.append(f'<p><a href="{escape(url)}">Lessen bekijken en bewaren in Stroom</a></p>')
    if lessons := (extras.get("lessons") or {}).get(key):
        parts.append("<ul>" + "".join(f"<li>{escape(title)}</li>" for title in lessons) + "</ul>")
    for block in meta.get("blocks") or []:
        start = f"{_clock(block['start'])} " if block.get("start") is not None else ""
        parts.append(f"<p><b>{start}{escape(block.get('title') or '')}</b></p>")
        sources, ids = block.get("sources") or [], block.get("item_ids") or []
        links = block.get("links") or []
        if not links and len(ids) == len(sources):
            links = [(extras.get("links") or {}).get(str(item)) for item in ids]
        lines = [f'<li><a href="{escape(link)}">{escape(source)}</a></li>' if link else f"<li>{escape(source)}</li>"
                 for source, link in zip_longest(sources, links[:len(sources)])]
        if lines:
            parts.append("<ul>" + "".join(lines) + "</ul>")
    return "".join(parts)


def build(rows, extras=None):
    """Rijen uit podcast_episodes (nieuwste eerst) -> RSS als bytes."""
    rss = ET.Element("rss", {"version": "2.0"})
    channel = _add(rss, "channel")
    _add(channel, "title", TITLE)
    _add(channel, "link", planner.public_url().removesuffix("/api") or "https://example.org")
    _add(channel, "description", ABOUT)
    _add(channel, "language", "nl")
    _add(channel, f"{{{ATOM}}}link", href=planner.feed_url(), rel="self", type="application/rss+xml")
    _add(channel, f"{{{ITUNES}}}image", href=planner.cover_url())
    _add(channel, f"{{{ITUNES}}}block", "Yes")
    _add(channel, f"{{{ITUNES}}}explicit", "false")
    _add(channel, f"{{{ITUNES}}}author", "Stroom")
    for row in rows:
        path = pd.audio_path(row["id"])
        if not path.is_file():
            continue
        entry = _add(channel, "item")
        day = ps.spoken_date(row["day"])
        # Een losse aflevering (met `origin`) hoort niet bij een dag; de datum erachter zou misleiden.
        dated = not page.meta_of(row["script_meta"]).get("origin")
        title = row["title"] or day.capitalize()
        _add(entry, "title", f"{title} ({day})" if row["title"] and dated else title)
        _add(entry, "description", shownotes(row, extras) or f"De aflevering van {day}.")
        _add(entry, "guid", f"stroom-dagpodcast-{row['id']}", isPermaLink="false")
        if row["finished_at"]:
            _add(entry, "pubDate", format_datetime(row["finished_at"]))
        _add(entry, "enclosure", url=planner.audio_url(row["day"]), length=path.stat().st_size, type="audio/mpeg")
        if row["audio_seconds"]:
            _add(entry, f"{{{ITUNES}}}duration", round(row["audio_seconds"]))
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)
