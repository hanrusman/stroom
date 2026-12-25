-- Dagpodcast, scriptketen: het script wordt uit het materiaal van de dag geschreven.
-- 'scripting' = aangevraagd of bezig; 'scripted' = script klaar, wacht op akkoord
-- (alleen als auto_record uit staat); daarna 'queued' zoals in 032.
ALTER TABLE podcast_episodes ADD COLUMN IF NOT EXISTS script_model text;
ALTER TABLE podcast_episodes ADD COLUMN IF NOT EXISTS script_meta jsonb;
ALTER TABLE podcast_episodes ADD COLUMN IF NOT EXISTS auto_record boolean NOT NULL DEFAULT true;

ALTER TABLE podcast_episodes DROP CONSTRAINT IF EXISTS podcast_episodes_status_check;
ALTER TABLE podcast_episodes ADD CONSTRAINT podcast_episodes_status_check
    CHECK (status IN ('planned', 'scripting', 'scripted', 'queued', 'rendering', 'ready', 'failed'));

-- Een script dat niet lukte, laat een rij zonder tekst achter.
ALTER TABLE podcast_episodes DROP CONSTRAINT IF EXISTS podcast_episodes_check;
ALTER TABLE podcast_episodes DROP CONSTRAINT IF EXISTS podcast_episodes_script_present;
ALTER TABLE podcast_episodes ADD CONSTRAINT podcast_episodes_script_present
    CHECK (status IN ('planned', 'scripting', 'failed') OR script IS NOT NULL);
