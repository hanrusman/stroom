-- Schaduwmeting: andere scorers lopen mee naast de scorer die de zichtbare
-- quality_score bepaalt (nimble). Hun uitkomst staat hier en nergens in de app,
-- zodat we na een paar weken kunnen vergelijken met wat Han zelf waardeert.
-- Zie services/score_shadow.py.
CREATE TABLE IF NOT EXISTS score_shadow (
    item_id       uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    variant       text NOT NULL,
    fraction      real CHECK (fraction IS NULL OR (fraction >= 0 AND fraction <= 1)),
    probabilities jsonb,
    detail        jsonb,
    error         text,
    attempts      smallint NOT NULL DEFAULT 1,
    scored_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (item_id, variant),
    -- Een rij is een score of een fout, nooit allebei en nooit geen van beide.
    CONSTRAINT score_shadow_outcome CHECK ((fraction IS NULL) <> (error IS NULL))
);
CREATE INDEX IF NOT EXISTS score_shadow_variant_scored ON score_shadow (variant, scored_at DESC);
