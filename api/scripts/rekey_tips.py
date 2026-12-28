"""Eenmalige omzetting van opgeslagen `title_key`'s na een nieuwe sleutelregel
(zes, acht, negen, tien en "één" als telwoord). Zie docs/tips-mining.md.

Draai na het uitrollen van de nieuwe code, eerst met `--dry-run`:

    python /app/scripts/rekey_tips.py [--dry-run]

Alles gebeurt in één transactie; nog eens draaien verandert niets.
"""

import argparse
import asyncio
import sys

sys.path.insert(0, "/app")

from sqlalchemy import text as sa_text

from services.tips_helpers import MANUAL_MODEL, NUM, norm, title_key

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


def _merge(rows: list[dict], targets, combine) -> tuple[list[tuple], list[dict], list[dict]]:
    """Verdeel rijen met sleutel (category, title_key) over hun nieuwe sleutels.

    Geeft (te verwijderen sleutels, in te voegen rijen, vervallen rijen).
    `targets` geeft de nieuwe title_keys van een rij, `combine` maakt één rij van
    alles wat op dezelfde sleutel uitkomt.
    """
    original = {(r["category"], r["title_key"]): r for r in rows}
    buckets: dict[tuple, list[dict]] = {}
    for pk, row in original.items():
        for key in targets(row):
            buckets.setdefault((pk[0], key), []).append(row)
    final, used = {}, set()
    for pk, bucket in buckets.items():
        winner, source = combine(bucket, original.get(pk))
        used.add(id(source))
        final[pk] = winner
    delete = [pk for pk, row in original.items() if final.get(pk) is not row]
    insert = [{**row, "title_key": pk[1]} for pk, row in final.items()
              if original.get(pk) is not row]
    return delete, insert, [r for r in rows if id(r) not in used]


def _combine_works(bucket: list[dict], current: dict | None) -> tuple[dict, dict]:
    """Handmatig gaat voor, dan behouden boven ruis, dan het nieuwste oordeel."""
    best = max(bucket, key=lambda r: (r["model"] == MANUAL_MODEL, r["keep"], r["verified_at"],
                                      r is current))
    return best, best


def _combine_marks(bucket: list[dict], current: dict | None) -> tuple[dict, dict]:
    """Het laatst bijgewerkte oordeel wint; lege situatie en notitie komen van ouder."""
    ordered = sorted(bucket, key=lambda r: (r["updated_at"], r is current), reverse=True)
    best = ordered[0]
    fill = {}
    for field in ("situation", "note"):
        value = next((r[field] for r in ordered if r[field]), None)
        if value != best[field]:
            fill[field] = value
    return ({**best, **fill} if fill else best), best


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
    for ident, category, title, key in res:
        new = new_key(key, title)
        moves.setdefault((category, key), set()).add(new)
        if new != key:
            mentions.append({"id": ident, "k": new})

    def work_targets(row: dict) -> set[str]:
        return (moves.get((row["category"], row["title_key"]))
                or {new_key(row["title_key"], row["title"])})

    w_delete, w_insert, w_gone = _merge(
        await _rows(conn, "tip_works", WORK_COLS), work_targets, _combine_works)
    m_delete, m_insert, m_gone = _merge(
        await _rows(conn, "tip_marks", MARK_COLS),
        lambda r: {new_key(r["title_key"], r["title"])}, _combine_marks)

    for table, gone in (("tip_works", w_gone), ("tip_marks", m_gone)):
        for row in gone:
            print(f"Vervalt door een botsing in {table}: {row}", flush=True)

    if not dry_run:
        if mentions:
            await conn.execute(sa_text(
                "UPDATE tip_mentions SET title_key = :k WHERE id = CAST(:id AS uuid)"), mentions)
        await _replace(conn, "tip_works", WORK_COLS, w_delete, w_insert)
        await _replace(conn, "tip_marks", MARK_COLS, m_delete, m_insert)

    return {"mentions": len(mentions),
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
