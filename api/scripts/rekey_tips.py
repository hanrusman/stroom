"""Eenmalige omzetting van opgeslagen `title_key`'s na een nieuwe sleutelregel
(zes, acht, negen, tien en "één" als telwoord). Zie docs/tips-mining.md.

Draai na het uitrollen van de nieuwe code, eerst met `--dry-run`, na een pg_dump van
de drie tabellen en niet terwijl de tips-job loopt:

    python /app/scripts/rekey_tips.py [--dry-run]

Alles gebeurt in één transactie; nog eens draaien verandert niets.
"""

import argparse
import asyncio
import sys
from types import SimpleNamespace

sys.path.insert(0, "/app")

from sqlalchemy import text as sa_text

from services import tips_aggregate, tips_service
from services.tips_helpers import ALIAS, MANUAL_MODEL, NUM, norm, title_key

# De telwoorden die de oude regel nog niet kende.
ADDED = {"zes", "acht", "negen", "tien"}

WORK_COLS = ("category", "title_key", "keep", "title", "creator", "canon_category",
             "confidence", "model", "verified_at")
MARK_COLS = ("category", "title_key", "title", "creator", "status", "situation", "note",
             "updated_at")


def old_title_key(title: str | None) -> str:
    """`title_key` zoals die was toen de rijen werden opgeslagen."""
    return " ".join(w if w in ADDED else NUM.get(w, w) for w in norm(title).split())


def new_key(key: str, title: str | None) -> str:
    """Nieuwe sleutel van een opgeslagen rij.

    Uit de titel als de sleutel daar (volgens de oude regel) van komt. Anders, zoals
    bij de canonieke titel in `tip_works`, alleen de telwoorden in de sleutel zelf:
    `title_key` op een sleutel zou er nog een "lidwoord" af halen ("a team").
    """
    new = title_key(title)
    if new and (new == key or old_title_key(title) == key):
        return new
    return " ".join(NUM.get(w, w) for w in key.split())


def _merge(rows: list[dict], targets, variant, combine):
    """Verdeel rijen met sleutel (category, title_key) over hun nieuwe sleutels.

    Geeft (te verwijderen sleutels, in te voegen rijen, vervallen rijen, verdeling).
    `targets` geeft de nieuwe title_keys van een rij (meer dan één: splitsing),
    `variant` de rij zoals die op zo'n sleutel komt, `combine` maakt één rij van
    alles wat op dezelfde sleutel uitkomt. `native` is een rij die al op de sleutel
    stond of er in haar geheel heen verhuist, dus geen kopie uit een splitsing.
    """
    original = {(r["category"], r["title_key"]): r for r in rows}
    buckets: dict[tuple, list[SimpleNamespace]] = {}
    for pk, row in original.items():
        keys = targets(row)
        for key in sorted(keys):
            buckets.setdefault((pk[0], key), []).append(SimpleNamespace(
                row=variant(row, key, keys), origin=row, native=len(keys) == 1 or key == pk[1]))
    final, used = {}, set()
    for pk, bucket in buckets.items():
        winner = combine(bucket, original.get(pk))
        used.add(id(winner.origin))
        winner.wins = True
        final[pk] = winner.row
    delete = [pk for pk, row in original.items() if final.get(pk) is not row]
    insert = [{**row, "title_key": pk[1]} for pk, row in final.items()
              if original.get(pk) is not row]
    return delete, insert, [r for r in rows if id(r) not in used], buckets


def _work_variant(row: dict, key: str, keys: set[str]) -> dict:
    """Na een splitsing mag de canonieke titel van het ene werk niet aan het andere
    blijven hangen: `aggregate` zou ze weer samenvoegen. Zonder titel en maker valt
    het overzicht terug op die van de vermeldingen."""
    if len(keys) == 1 or row["title"] is None:
        return row
    shown = title_key(row["title"])
    # Op de eigen sleutel blijft een verbeterde titel staan, tenzij die van een ander
    # deel van de splitsing is.
    if shown == key or (key == row["title_key"] and shown not in keys):
        return row
    return {**row, "title": None, "creator": None}


def _shown_key(row: dict) -> tuple[str, str]:
    """(categorie, title_key) waaronder de canonieke titel van een rij getoond wordt."""
    category = row["canon_category"] or row["category"]
    return ALIAS.get(category, category), title_key(row["title"])


def _combine_works(marked: set[tuple[str, str]]):
    """Geen kopie boven een eigen rij; dan: de titel waar een oordeel aan hangt, model
    boven handmatig, behouden boven ruis, het nieuwste."""
    def combine(bucket, current):
        # Alleen een behouden, zekere titel wordt getoond. Een rij met dezelfde
        # getoonde sleutel telt even zwaar: dan beslist de volgende regel.
        keys = {_shown_key(e.row) for e in bucket
                if e.row["keep"] and e.row["confidence"] in ("high", "medium")
                and e.row["title"]} & marked
        return max(bucket, key=lambda e: (
            e.native, _shown_key(e.row) in keys, e.row["model"] != MANUAL_MODEL, e.row["keep"],
            e.row["verified_at"], e.origin is current))
    return combine


def _combine_marks(bucket, current):
    """Het laatst bijgewerkte oordeel wint; lege situatie en maker komen van ouder,
    notities worden samengevoegd."""
    ordered = sorted(bucket, key=lambda e: (e.row["updated_at"], e.origin is current),
                     reverse=True)
    best = ordered[0]
    fill = {}
    for field in ("situation", "creator"):
        value = next((e.row[field] for e in ordered if e.row[field]), None)
        if value != best.row[field]:
            fill[field] = value
    note = "\n\n".join(dict.fromkeys(e.row["note"] for e in ordered if e.row["note"])) or None
    if note != best.row["note"]:
        fill["note"] = note
    if fill:
        best.row = {**best.row, **fill}
    return best


def _shown(mentions: list[dict], works: dict, keyfn) -> set[tuple[str, str]]:
    """(categorie, title_key) van alle getoonde werken, met `keyfn` als sleutelregel."""
    previous = tips_aggregate.title_key
    tips_aggregate.title_key = keyfn
    try:
        return {(w["category"], w["title_key"]) for w in tips_aggregate.aggregate(mentions, works)}
    finally:
        tips_aggregate.title_key = previous


def _as_works(rows: dict[tuple[str, str], dict]) -> dict:
    """tip_works-rijen in de vorm die `aggregate` verwacht (zoals `load_works`)."""
    return {pk: {**r, "category": r["canon_category"]} for pk, r in rows.items()}


def _report(table: str, buckets: dict) -> None:
    for (category, key), bucket in sorted(buckets.items()):
        for e in bucket:
            old, title = e.origin["title_key"], e.origin["title"]
            line = f"[{category}] {old} → {key}, titel: {title}"
            if len(bucket) > 1:
                fate = "wint" if getattr(e, "wins", False) else "vervalt"
                print(f"Botsing in {table} {line} ({fate})", flush=True)
            elif table == "tip_marks" and old != key:
                print(f"{table} {line}", flush=True)


async def _rows(conn, table: str, cols: tuple[str, ...]) -> list[dict]:
    res = await conn.execute(sa_text(f"SELECT {', '.join(cols)} FROM {table}"))
    return [dict(zip(cols, row)) for row in res]


async def _replace(conn, table: str, cols: tuple[str, ...], delete: list[tuple],
                   insert: list[dict]) -> None:
    if delete:
        await conn.execute(
            sa_text(f"DELETE FROM {table} WHERE category = :c AND title_key = :k"),
            [{"c": c, "k": k} for c, k in delete])
    if insert:
        await conn.execute(
            sa_text(f"INSERT INTO {table} ({', '.join(cols)}) "
                    f"VALUES ({', '.join(':' + c for c in cols)})"), insert)


async def rekey(conn, dry_run: bool = False) -> dict[str, int]:
    """Zet de sleutels om op een AsyncConnection; committen doet de aanroeper."""
    # De tips-job en de API mogen tijdens de omzetting lezen, niet schrijven.
    await conn.execute(sa_text(
        "LOCK TABLE tip_mentions, tip_works, tip_marks IN SHARE ROW EXCLUSIVE MODE"))

    res = await conn.execute(sa_text(
        "SELECT id::text, category, title, title_key FROM tip_mentions"))
    mentions: list[dict] = []
    moves: dict[tuple[str, str], set[str]] = {}  # werk -> nieuwe sleutels van zijn titels
    titles: dict[tuple[str, str, str], set[str]] = {}
    for ident, category, title, key in res:
        new = new_key(key, title)
        moves.setdefault((category, key), set()).add(new)
        titles.setdefault((category, key, new), set()).add(title)
        if new != key:
            mentions.append({"id": ident, "k": new})

    def work_targets(row: dict) -> set[str]:
        return (moves.get((row["category"], row["title_key"]))
                or {new_key(row["title_key"], row["title"])})

    works = await _rows(conn, "tip_works", WORK_COLS)
    marks = await _rows(conn, "tip_marks", MARK_COLS)
    # Eerst de oordelen: die bepalen mee welke verificatie een botsing wint.
    m_delete, m_insert, m_gone, m_buckets = _merge(
        marks, lambda r: {new_key(r["title_key"], r["title"])},
        lambda row, key, keys: row, _combine_marks)
    w_delete, w_insert, w_gone, w_buckets = _merge(
        works, work_targets, _work_variant, _combine_works(set(m_buckets)))

    for (category, old), keys in sorted(moves.items()):
        if len(keys) > 1:
            for key in sorted(keys):
                print(f"Splitsing [{category}] {old} → {key}, titel: "
                      f"{' / '.join(sorted(titles[(category, old, key)]))}", flush=True)
    for (category, key), bucket in sorted(w_buckets.items()):
        for e in bucket:
            if e.row["title"] is None and e.origin["title"] is not None:
                print(f"Titel en maker geleegd in tip_works [{category}] "
                      f"{e.origin['title_key']} → {key}, titel was: {e.origin['title']}", flush=True)
    _report("tip_works", w_buckets)
    _report("tip_marks", m_buckets)
    for table, gone in (("tip_works", w_gone), ("tip_marks", m_gone)):
        for row in gone:
            print(f"Vervalt door een botsing in {table}: {row}", flush=True)

    # Welke oordelen hangen nu aan een getoond werk (onder de oude of de nieuwe code)
    # en straks niet meer?
    old_mentions = await tips_service.load_mentions(SimpleNamespace(exec=conn.execute))
    old_works = {(r["category"], r["title_key"]): r for r in works}
    new_works = {pk: r for pk, r in old_works.items() if pk not in set(w_delete)}
    new_works.update({(r["category"], r["title_key"]): r for r in w_insert})
    before = (_shown(old_mentions, _as_works(old_works), old_title_key)
              | _shown(old_mentions, _as_works(old_works), title_key))
    moved = [{**m, "title_key": new_key(m["title_key"], m["title"])} for m in old_mentions]
    # Bij een gelijke stand kiest `aggregate` de eerstgeziene titel, en een UPDATE
    # verandert de leesvolgorde: alleen wat in beide richtingen blijft hangen telt.
    after = (_shown(moved, _as_works(new_works), title_key)
             & _shown(moved[::-1], _as_works(new_works), title_key))
    loose = 0
    for mark in marks:
        key = new_key(mark["title_key"], mark["title"])
        if (mark["category"], mark["title_key"]) in before and (mark["category"], key) not in after:
            loose += 1
            print(f"Oordeel komt los [{mark['category']}] {mark['title_key']} → {key}, "
                  f"titel: {mark['title']} ({mark['status']})", flush=True)

    if not dry_run:
        if mentions:
            await conn.execute(sa_text(
                "UPDATE tip_mentions SET title_key = :k WHERE id = CAST(:id AS uuid)"), mentions)
        await _replace(conn, "tip_works", WORK_COLS, w_delete, w_insert)
        await _replace(conn, "tip_marks", MARK_COLS, m_delete, m_insert)

    return {"mentions": len(mentions), "oordelen_los": loose,
            "works_weg": len(w_delete), "works_nieuw": len(w_insert), "works_botsing": len(w_gone),
            "marks_weg": len(m_delete), "marks_nieuw": len(m_insert), "marks_botsing": len(m_gone)}


async def main() -> None:
    parser = argparse.ArgumentParser(description="Zet opgeslagen title_keys om.")
    parser.add_argument("--dry-run", action="store_true", help="Alleen tellen, niets schrijven")
    args = parser.parse_args()

    from core.db import async_engine

    async with async_engine.begin() as conn:
        n = await rekey(conn, args.dry_run)
    print(", ".join(f"{k}: {v}" for k, v in n.items()), flush=True)
    if args.dry_run:
        print("Dry run: niets geschreven.", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
