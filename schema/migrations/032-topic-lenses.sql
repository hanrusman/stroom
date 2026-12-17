-- Migration 032: onderwerp-lenzen.
--
-- Tot nu toe kreeg een item zijn topics alleen van zijn bron (source_topics).
-- Een lens is een zoekvraag op een topic; services/topic_lenses.py zoekt
-- daarmee hybride (FTS + e5-vectoren) in de recente items en zet de treffers
-- in item_topics met origin 'lens'. Een lens aanpassen werkt zo terug op het
-- hele venster, zonder bronnen opnieuw te taggen.
--
-- origin: waar de koppeling vandaan komt.
--   source = geërfd van de bron (ook alle rijen van vóór deze migratie)
--   lens   = gevonden door de lens; wordt bij elke verversing vervangen
--   manual = met de hand toegevoegd (itempagina, inbox); de lens raakt hem niet
-- item_topic_exclusions onthoudt wat je met de hand uit een topic haalt,
-- zodat de lens het er niet bij de volgende verversing weer in zet.
--
-- Herhaalbaar.

ALTER TABLE topics ADD COLUMN IF NOT EXISTS lens_query text;
ALTER TABLE topics ADD COLUMN IF NOT EXISTS lens_refreshed_at timestamptz;
ALTER TABLE topics ADD COLUMN IF NOT EXISTS lens_match_count integer;

ALTER TABLE item_topics ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'source';
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'item_topics_origin_check') THEN
    ALTER TABLE item_topics ADD CONSTRAINT item_topics_origin_check
      CHECK (origin IN ('source', 'lens', 'manual'));
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS idx_item_topics_topic_origin ON item_topics (topic_id, origin);

CREATE TABLE IF NOT EXISTS item_topic_exclusions (
  item_id    uuid NOT NULL REFERENCES items(id)  ON DELETE CASCADE,
  topic_id   uuid NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (item_id, topic_id)
);
