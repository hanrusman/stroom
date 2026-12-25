-- Dagplanner voor de dagpodcast (services/podcast_plan.py): 's avonds vraagt
-- Stroom welke lengte de aflevering van morgen krijgt, 's ochtends maakt hij
-- hem en meldt dat hij klaarstaat.
--   asked_at     = de avondvraag is verstuurd (of was niet nodig)
--   chosen_at    = Han heeft zelf een lengte gekozen; NULL = de standaardlengte
--   announced_at = de melding 'klaar' of 'mislukt' is verstuurd
-- Herhaalbaar.
ALTER TABLE podcast_episodes ADD COLUMN IF NOT EXISTS asked_at timestamptz;
ALTER TABLE podcast_episodes ADD COLUMN IF NOT EXISTS chosen_at timestamptz;
ALTER TABLE podcast_episodes ADD COLUMN IF NOT EXISTS announced_at timestamptz;
