-- Dagelijkse podcast via Gemini TTS: één rij per aflevering.
-- day NULL = proef of handmatig; minutes = de gekozen lengte voor die dag.
-- 'planned' en 'scripting' zijn voor de scriptketen; opnemen begint bij 'queued'.
CREATE TABLE IF NOT EXISTS podcast_episodes (
    id uuid PRIMARY KEY,
    day date UNIQUE,
    minutes int CHECK (minutes IN (15, 30, 60)),
    title text,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('planned', 'scripting', 'queued', 'rendering', 'ready', 'failed')),
    script text CHECK (script IS NULL OR length(script) <= 120000),
    voices jsonb NOT NULL DEFAULT '{}'::jsonb,
    model text NOT NULL,
    message text,
    words int,
    chunks_total int,
    chunks_done int NOT NULL DEFAULT 0,
    requests int NOT NULL DEFAULT 0,
    audio_seconds double precision,
    audio_bytes bigint,
    cost_usd numeric(8, 4),
    created_at timestamptz NOT NULL DEFAULT now(),
    queued_at timestamptz,
    started_at timestamptz,
    finished_at timestamptz,
    CHECK (status IN ('planned', 'scripting') OR script IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS podcast_episodes_recent ON podcast_episodes(created_at DESC);

-- Teller per quotumdag. Google telt TTS-verzoeken per dag in Pacific Time
-- (nieuwe dag rond 09:00 Nederlandse tijd); Uitzoeklab deelt dezelfde limiet.
CREATE TABLE IF NOT EXISTS podcast_tts_usage (
    quota_day date PRIMARY KEY,
    requests int NOT NULL DEFAULT 0,
    audio_seconds double precision NOT NULL DEFAULT 0
);
