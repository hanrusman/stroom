"""De dagpodcast als RSS-feed, voor een podcastapp.

Eén vast, ondertekend adres (services/podcast_plan.py). De feed toont de afleveringen
waarvan de luisterlink nog werkt. Hij staat op `itunes:block`: het is een feed voor
één luisteraar en hij hoort niet in een openbare catalogus.
"""
import re
from email.utils import format_datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from services import podcast_daily as pd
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


def shownotes(meta):
    """De onderdelen met hun bronnen, één per regel."""
    lines = []
    for block in (meta or {}).get("blocks") or []:
        lines.append(block.get("title") or "")
        lines += [f"  {source}" for source in block.get("sources") or []]
    return "\n".join(lines)


def build(rows):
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
        _add(entry, "title", f"{row['title']} ({day})" if row["title"] else day.capitalize())
        _add(entry, "description", shownotes(row["script_meta"]) or f"De aflevering van {day}.")
        _add(entry, "guid", f"stroom-dagpodcast-{row['id']}", isPermaLink="false")
        if row["finished_at"]:
            _add(entry, "pubDate", format_datetime(row["finished_at"]))
        _add(entry, "enclosure", url=planner.audio_url(row["day"]), length=path.stat().st_size, type="audio/mpeg")
        if row["audio_seconds"]:
            _add(entry, f"{{{ITUNES}}}duration", round(row["audio_seconds"]))
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)
