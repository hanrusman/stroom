# Schaduwmeting: Qwen naast nimble

Nimble bepaalt de score die je in Stroom ziet. Sinds de schaduwmeting scoort een tweede model dezelfde stukken, zonder dat de app er iets van merkt. Na een paar weken laat het overzicht in de beheerpagina zien wie beter voorspelt wat Han waardeert.

Code: `api/services/score_shadow.py`, routes in `api/routers/score_shadow.py`, tabel uit `schema/migrations/035-score-shadow.sql`, paneel in `web/src/ShadowScorePanel.tsx`.

## Waarom

In de proef van 25 december 2026 kreeg Qwen de kwaliteitsvraag van nimble voorgelegd op 428 stukken. Qwen kwam op een AUC van 0,76 voor gewaardeerd tegenover willekeurig. De lengte van de samenvatting alleen haalde 0,77. Binnen de podcasts zat Qwen op 0,51, dus op gokken. Beide modellen volgen vooral hoe lang de samenvatting is, en er waren te weinig oordelen om meer te zeggen: 107 stukken met een duim, waarvan 4 met een bewaarde score van nimble.

De meting moet dus twee dingen oplossen: meer oordelen verzamelen, en vergelijken binnen dezelfde soort stuk.

## Wat er meeloopt

| Naam in de tabel | Vraag | Schaal |
|---|---|---|
| `nimble` | de bestaande kwaliteitsvraag, uit `quality_score_detail` | 0 tot 4 |
| `qwen-kwaliteit` | woordelijk dezelfde vraag, aan Qwen | 0 tot 4 |
| `qwen-persoonlijk` | hoeveel is dit stuk deze lezer waard, vergeleken met andere stukken van dezelfde soort; met het interesseprofiel, de soort en de bron erbij | 0 tot 9 |
| `lengte` | geen model: het aantal tekens van de samenvatting | |

`lengte` staat erbij als ondergrens. Een scorer die niet beter is dan de lengte, weet niets wat we niet al wisten.

Qwen antwoordt met één cijfer en denkt niet na (`enable_thinking: false`). De score is de verwachte waarde over de kansen op de cijfers in het eerste token. Per stuk kost dat ongeveer 1,6 seconde, voor twee varianten en 130 stukken per dag samen zo'n 7 minuten Qwen.

De persoonlijke variant gebruikt het interesseprofiel van de decision-scorer. Zonder profiel wacht hij.

## Waartegen we meten

Een stuk telt als gewaardeerd als Han er een duim op een les bij gaf, het bewaarde (vastgepind, voor later, leeswachtrij) of het handmatig een 7 of hoger gaf. Stukken van de laatste twee dagen tellen niet mee, want die heeft hij misschien nog niet gezien.

Het hoofdgetal is de AUC binnen dezelfde soort: de kans dat een gewaardeerd stuk hoger staat dan een ander stuk van dezelfde soort. 0,50 is gokken. Daarnaast staat het interval van 95 procent uit 300 trekkingen, en voor Qwen het verschil met nimble op dezelfde trekkingen.

Onder de 40 gewaardeerde stukken zegt het overzicht er zelf bij dat een verschil ruis is.

## Instellingen

Alles op de API-container. Alleen `SHADOW_SCORER_URL` is nodig.

| Variabele | Standaard | |
|---|---|---|
| `SHADOW_SCORER_URL` | leeg (uit) | basis van de gate, tot en met `/v1` |
| `SHADOW_SCORER_MODEL` | `qwen` | modelnaam op de gate |
| `SHADOW_SCORER_VARIANTS` | beide | `kwaliteit`, `persoonlijk` of allebei met een komma |
| `SHADOW_SCORER_API_KEY` | leeg | alleen als de gate een sleutel vraagt |
| `SHADOW_SCORER_INTERVAL_SEC` | 900 | tijd tussen twee rondes |
| `SHADOW_SCORER_BATCH_SIZE` | 50 | stukken per variant per ronde |
| `SHADOW_SCORER_MAX_AGE_DAYS` | 3 | gelijk aan nimble |
| `SHADOW_SCORER_TOP_LOGPROBS` | 20 | aantal kansen dat de gate teruggeeft |

## Routes

Met sessie of met `X-Stroom-Internal-Token`.

- `GET /admin/score-shadow/status`: aan of uit, aantallen per variant, laatste ronde, storing.
- `POST /admin/score-shadow/run`: start nu een ronde.
- `GET /admin/score-shadow/report?days=28&settle_days=2`: de vergelijking.

## Uitrollen op Strongbad

1. Migratie 035 draaien op `stroom-db`.
2. In `vps-stacks/stroom/docker-compose.yml` bij `stroom-api` toevoegen: `SHADOW_SCORER_URL: http://10.100.0.1:8080/v1`.
3. `stroom-api` opnieuw aanmaken vanuit het project `vps-stacks` (een herstart leest de nieuwe omgeving niet).
4. De nieuwe `dist` van de webapp neerzetten voor het paneel.
5. Controleren: in de log staat `[lifespan] schaduwmeting aan`, en na de eerste ronde geeft `/admin/score-shadow/status` aantallen.

Nog niet geprobeerd: of de API-container `10.100.0.1:8080` kan bereiken. De proef van 25 december belde de gate vanaf de gast zelf, niet vanuit een container. Lukt het niet, dan staat er bij de status een storing met `ConnectError` en gebeurt er verder niets.

## Als het misgaat

- Gate weg of model stuk: de ronde stopt en de volgende probeert het opnieuw. Er komt geen melding via ntfy, de status toont het.
- Drie stukken op rij zonder bruikbaar antwoord: dat telt als storing van het model. Er wordt dan niets bij de stukken gezet. Zo kan een kapot model niet honderden foutmarkeringen achterlaten, zoals nimble tussen 19 en 25 december deed.
- Een los stuk zonder bruikbaar antwoord: fout in de tabel, na 6 uur opnieuw, hooguit 3 keer.

## Stoppen

`SHADOW_SCORER_URL` weghalen en de container opnieuw aanmaken. De tabel `score_shadow` mag blijven staan of weg; niets anders leest hem.

## Een vraag aanpassen

Geef de variant dan een nieuwe naam in `VARIANTS`. Anders staan antwoorden op twee verschillende vragen onder één naam en is de vergelijking niets meer waard.
