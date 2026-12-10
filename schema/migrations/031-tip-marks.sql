-- Migration 031: Hans eigen oordeel over tips (kijk-, lees- en luisterlijst).
-- Zie docs/tips-mining.md. Alleen een nieuwe tabel; raakt niets bestaands.
--
-- Eén rij per werk, met dezelfde identiteit als tip_works: (category, title_key).
-- Een oordeel staat los van vermeldingen: ook een titel die nooit als tip is
-- genoemd kan op de lijst (bv. iets dat al gezien is).
CREATE TABLE IF NOT EXISTS tip_marks (
    category    TEXT NOT NULL,
    title_key   TEXT NOT NULL,
    title       TEXT NOT NULL,
    creator     TEXT,
    status      TEXT NOT NULL CHECK (status IN ('want', 'seen', 'skip')),
    situation   TEXT,   -- vrije korte aanduiding, bv. 'kickr', 'bank', 'kids', 'alleen'
    note        TEXT,   -- bv. 'prachtig' of 'Kijkwijzer 6, angst'
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (category, title_key)
);
CREATE INDEX IF NOT EXISTS idx_tip_marks_status ON tip_marks (status);
