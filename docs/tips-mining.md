# Tips-mining: aanbevelingen uit transcripten

Stroom doorzoekt podcast- en YouTube-transcripten op werken die iemand aanraadt
(boeken, software, films, series, games, podcasts, muziek, …) en toont ze als
één overzicht: wat wordt aangeraden, waarom, door wie, hoe vaak en wanneer.

Ontstaan uit een eenmalige batch-run in oktober 2026 over alle 6.246
transcripten (31.514 vensters → 6.059 werken). Die run leverde de prompts
(`services/tips_prompts.py`) en de ruisfilters hieronder; deze feature maakt er
een doorlopend proces van voor nieuwe items, plus een import van die run.

## Pijplijn

1. **Scan per item** (`tips_service.scan_item`): transcript → vensters van
   6000 tekens met stap 5200 (800 overlap). Per venster één LLM-call met
   `EXTRACT_SYSTEM`, JSON-modus. Gevonden tips → `tip_mentions`; het item →
   `tip_scans` (`done` of `failed`). Tips met categorie of sterkte
   `self_promo` worden niet opgeslagen.
2. **Verificatie per werk** (`tips_service.verify_new_works`): werken
   (`category`, `title_key`) zonder rij in `tip_works` en met score ≥ 2 gaan in batches van
   40 naar een tweede model met `VERIFY_SYSTEM` (compact `drop`/`fix`-formaat).
   Uitkomst → `tip_works` (`keep`, canonieke titel/maker/categorie, `confidence`).
   Een titelcorrectie telt alleen als hij sterk lijkt op het origineel
   (`same_work`), en bij `confidence = low` blijven titel en categorie
   ongewijzigd: het model "corrigeerde" in tests naar andere werken.
3. **Weergave** (`GET /tips`): vermeldingen van werken met `keep = true`,
   na ruisfilters, gegroepeerd per (categorie, `title_key`).

**Werkidentiteit** is overal (categorie, `title_key`): het boek *Dune* en de
film *Dune* zijn twee werken, met elk een eigen verificatie, ook als ze in
dezelfde aflevering vallen. Pas na verificatie kan de canonieke categorie twee
groepen samenvoegen (bv. een serie die ook als documentaire gelabeld werd).

**Antwoordschema's** worden gevalideerd voordat er iets wordt opgeslagen. Een
extractie-antwoord zonder `tips`-lijst is een mislukte call (één nieuwe poging,
daarna `failed` en later opnieuw), geen venster zonder tips. Een
verificatie-antwoord zonder `drop`/`fix`-lijsten (bv. `{"error": …}`) wordt
genegeerd; de volgende run probeert die werken opnieuw.

De job (`run_tips_job`) draait als achtergrondtaak, gestart door de volledige
nightly (niet de light-pas) en handmatig via `POST /admin/cron/tips`. Eén job
tegelijk (module-lock). Per run maximaal `TIPS_MAX_ITEMS` items (default 40),
nieuwste eerst; `failed` items opnieuw na 24 uur, maximaal 3 pogingen.

## Modellen

- `TIPS_MODEL` (default `cloud-gemma`): extractie. In de batch-run even goed
  als mistral, ~4× goedkoper, snel.
- `TIPS_VERIFY_MODEL` (default `cloud-deepseek`): verificatie. Een denkmodel,
  daarom ruim `max_tokens` (`VERIFY_MAX_TOKENS`). Tot 2026-12-28
  was dit Mistral Large 4.
- Een lokaal model (`stroom-bulk`) kan via de env-var, maar was in de
  batch-run te traag voor bulkwerk (~34 s per venster).
- Max 2 gelijktijdige LLM-calls (Ollama Cloud geeft 429 "too many concurrent
  requests" boven ~4, en Stroom deelt dat budget). 429/5xx → exponentiële
  backoff, max 6 pogingen; daarna telt het venster als mislukt en het item als
  `failed`.

## Datamodel (migratie 025)

- `tip_mentions`: één rij per gevonden tip per venster: `item_id`,
  `window_offset`, `category`, `title`, `title_key`, `creator`,
  `recommended_by`, `strength` (`strong|medium|weak`), `why`, `quote`, `model`.
- `tip_works`: verificatie per werk (`category`, `title_key`): `keep`, `title`,
  `creator`, `canon_category`, `confidence`, `model`.
- `tip_scans`: welke items gescand zijn: `status` (`done|failed`), `windows`,
  `attempts`, `model`, `error`, `scanned_at`.

`title_key` = genormaliseerde titel: ASCII, lowercase, lidwoord vooraan weg
(the/de/het/een/a/an), ondertitel na `: ( - – —` weg, alleen `[a-z0-9 ]`,
telwoorden één t/m tien (Nederlands en Engels) naar cijfers (zodat *Seven Powers* =
*7 Powers*). "Eén" met accent is altijd het telwoord; "een" zonder accent vooraan
is een lidwoord.

### Sleutels omzetten

`title_key` staat opgeslagen in `tip_mentions`, `tip_works` en `tip_marks`. Wijzigt
de sleutelregel (zoals toen zes, acht, negen, tien en "één" erbij kwamen), draai
dan na het uitrollen van de nieuwe code eenmalig het omzetscript.

1. Maak eerst een back-up van de drie tabellen:

   ```bash
   docker exec stroom-db sh -c 'pg_dump -U "$POSTGRES_USER" -d "${POSTGRES_DB:-$POSTGRES_USER}" \
     --data-only -t tip_mentions -t tip_works -t tip_marks' > tips-voor-omzetting.sql
   ```

2. Draai het script niet terwijl de tips-job loopt. Die leest sleutels, wacht tot
   300 s op het model en schrijft dan in een nieuwe sessie; de tabelvergrendeling
   van het script dekt die tussentijd niet. Controleer dat `running` op `false` staat
   (de job start ook mee met de nightly-aanroep):

   ```bash
   docker exec stroom-api sh -c 'curl -s -H "x-stroom-internal-token: $STROOM_INTERNAL_TOKEN" \
     http://localhost:8000/admin/cron/tips'
   ```

3. Kijk eerst wat er gaat gebeuren, en zet dan om:

   ```bash
   docker exec stroom-api python /app/scripts/rekey_tips.py --dry-run
   docker exec stroom-api python /app/scripts/rekey_tips.py
   ```

Het script rekent de sleutels opnieuw uit met `title_key` op de opgeslagen titel,
in één transactie, en mag vaker draaien. De uitvoer (ook van de dry run) toont
elk verhuizend oordeel, elke splitsing en botsing, en elk oordeel dat daarna niet
meer aan een getoond werk hangt ("Oordeel komt los").

Een verificatie (`tip_works`) volgt de titels van haar vermeldingen; vallen die
uiteen (*De nacht* en *Eén nacht*), dan krijgt elke sleutel het oordeel. Past de
canonieke titel niet bij de sleutel van een kopie, dan vervallen daar titel en
maker. Komen twee rijen op dezelfde sleutel:

- `tip_works`: een eigen rij gaat voor op een kopie uit een splitsing; daarna de
  rij waarvan de getoonde titel een oordeel heeft, het modeloordeel voor een
  handmatige rij, `keep = true`, en de nieuwste.
- `tip_marks`: het laatst bijgewerkte oordeel wint; een ontbrekende situatie of
  maker komt van het oudere, en notities worden samengevoegd.

Rijen die daarbij vervallen worden volledig in de uitvoer getoond.

## Ruisfilters (bij weergave, op vermeldingsniveau)

Gemeten in de batch-run; zonder deze filters domineren sponsors de top.
Eerst blijft per (aflevering, werk) alleen de sterkste vermelding over:
overlappende vensters en meerdere modellen leveren hetzelfde citaat anders
2-3× uit één aflevering, en dan gaat de sponsor-read-regel ten onrechte af.

- **Sponsor-tekst**: `AD`-regex op citaat + waarom (sponsor, promo code,
  "slash acquired", "one of our favorite companies", `.com/…`, …).
- **Sponsor-read**: hetzelfde citaat (genormaliseerd, eerste 60 tekens, ≥ 25
  tekens) komt ≥ 3× voor in alle vermeldingen.
- **Sponsor van een show**: heeft een werk in een show ≥ 2 vermeldingen die
  hierboven als advertentie gelden, dan vervallen al zijn vermeldingen uit die show.
- **Netwerkpromo**: maker hoort bij het netwerk van de show (NYT, Vox,
  Goalhanger, NPO, BNR, De Correspondent; mapping in de code).
- **Eigen werk**: titel ≈ shownaam, maker ≈ aanbeveler, of maker staat in de
  shownaam ("Deep Questions with Cal Newport").
- **Terugkerende ad**: podcast/nieuwsbrief/software met ≥ 4 vermeldingen in
  slechts één show valt in z'n geheel weg.

## API

- `GET /tips?category=&since=YYYY-MM-DD&q=&source=&strong_only=&min_episodes=&sort=score|episodes|recent|title&limit=&offset=`
  → `{total, categories: {cat: n}, sources: [{name, n}], works: [...]}`.
  Met `since` tellen alleen vermeldingen uit afleveringen vanaf die
  publicatiedatum mee (aantallen, sterren, wie, blurb, rangorde).
- `GET /tips/mentions?title_key=&category=&since=` → vermeldingen van één werk.
- `POST /admin/cron/tips?max_items=` (intern token/admin) → start de job;
  `GET /admin/cron/tips` → status en resultaat van de laatste run.

- `POST /inbox/tips` → zelf een lijst tips insturen, zie hieronder.

Score = som van sterktes (strong 3, medium 2, weak 1), per aflevering de
sterkste vermelding.

## Zelf een lijst insturen

Voor aanbevelingen die niet uit een transcript komen: iemands jaarlijst met
favoriete films, een leeslijst uit een artikel, een rijtje van een vriend.

```
POST /inbox/tips
X-Stroom-Inbox-Token: …        (of de sessie-cookie van de web-UI)

{
  "list_title": "Barack Obama's favoriete films van 2026",
  "recommended_by": "Barack Obama",
  "url": "https://…",            // optioneel: waar de lijst vandaan komt
  "published": "2026-12-05",     // optioneel, anders vandaag
  "dry_run": false,              // true: alleen kijken wat al bekend is
  "tips": [
    {"title": "Paper Tiger", "category": "film", "creator": "James Gray"},
    {"title": "You Can See Everything", "category": "documentary",
     "why": "…", "strength": "strong", "recommended_by": "…"}
  ]
}
```

Per tip zijn `title` en `category` verplicht (categorieën als hierboven:
`book`, `software`, `film`, `series`, `documentary`, `game`, `podcast`, `music`,
`youtube`, `newsletter`, `comic`, `theatre`, `other`). `strength` is standaard
`strong`. Maximaal 200 tips per lijst; een tip die niet klopt geeft 400 met de
plek in de lijst, en dan wordt er niets opgeslagen.

Het antwoord zegt per tip of het werk al genoemd was:

```
{"item_id": "…", "replaced": false, "total": 2, "new": 1, "dry_run": false,
 "tips": [{"title": "Paper Tiger", "category": "film", "title_key": "paper tiger",
           "creator": "James Gray", "status": "known",
           "known": [{"category": "film", "episodes": 2, "keep": true}]}, …]}
```

`status` is `new` (nog nergens genoemd), `known` (al genoemd in dezelfde
categorie) of `other_category` (alleen als iets anders bekend, bv. het boek
naast de film). `known` telt de afleveringen per categorie, met het oordeel van
de verificatie (`keep`: `true`, `false`, of `null` als die nog niet is geweest).

Vanaf de Mac kan het met `scripts/tips-insturen.sh lijst.json [--dry-run]`:
dat stuurt het JSON-bestand in en drukt per tip af of het nieuw is. Het token
komt uit `$STROOM_INBOX_TOKEN` of uit de macOS-sleutelhanger (dienst
`stroom-inbox-token`).

Hoe het is opgeslagen (`services/tips_manual.py`):

- Eén vaste bron "Ingestuurde tips" (niet actief, dus nooit gepold; wordt bij de
  eerste lijst aangemaakt en is te herkennen aan de url `stroom://tips-handmatig`,
  niet aan zijn naam) met per lijst één item: gearchiveerd, zonder topic,
  type `rss`. Het staat dus niet in de stroom en geen wachtrij of scan pakt het op.
  Wie het item opent ziet de lijst als tekst.
- Per tip een rij in `tip_mentions` met `model = 'handmatig'`. Een werk dat ook
  in een aflevering is aangeraden krijgt er zo een vermelding bij, geen tweede kaart.
- De lijsttitel is de sleutel (los van hoofdletters en leestekens): dezelfde
  titel nog eens insturen vervangt de lijst. Zo verbeter je ook een fout.
- Een nieuw werk krijgt meteen `tip_works.keep = true`, zodat het
  verificatiemodel er niet aan komt. Een bestaand oordeel blijft staan. Haal je
  een tip uit een lijst, dan verdwijnt die eigen goedkeuring weer, tenzij het
  werk nog ergens anders genoemd wordt.

Ingestuurde vermeldingen tellen in het overzicht altijd: ze slaan de
ruisfilters hierboven over, en ze zijn ook zichtbaar als het werk nog niet of
als ruis is geverifieerd (dan zonder de vermeldingen uit afleveringen). Voor
vermeldingen uit afleveringen verandert er niets: een vaste advertentie blijft
weg, ook als je hetzelfde werk zelf instuurt. "Door wie" is de aanrader zelf,
zonder bronnaam erachter.

## Eigen oordeel en advies

Hoe vaak iets is aangeraden zegt weinig over wat Han zelf wil zien. Daarom
houdt Stroom zijn eigen oordeel bij, en een smaakprofiel in gewone taal.
Okavango gebruikt beide om op "wat kijk ik vanavond?" één aanrader te geven
(`get_stroom_tips` en `mark_stroom_tip` daar).

- `tip_marks` (migratie 031): één rij per werk, `status` `want` (wil ik zien of
  lezen), `seen` (ken ik al) of `skip` (niks voor mij), met optioneel een
  `situation` (vrij, bv. `kickr`, `bank`, `kids`, `alleen`) en een `note`.
  Een oordeel staat los van vermeldingen: ook iets dat nooit als tip is genoemd
  kan erin.
- Het smaakprofiel staat in `app_settings` onder `tips_profile`.

Alles onder `/internal/`, dus alleen met het internal token:

- `GET /internal/tips/advice?category=&situation=&q=&limit=` →
  `{profile, situations, wishlist, seen, skipped, candidates}`. `category` is
  een soort (`kijken`, `lezen`, `luisteren`, `spelen`), categorieën met komma's,
  of leeg voor alles. `wishlist` is de eigen lijst (met `situation` alleen wat
  daarbij hoort of nergens is ingedeeld), `candidates` zijn tips zonder oordeel,
  vaakst aangeraden eerst, met `q` gefilterd.
- `POST /internal/tips/mark` `{title, status, category?, situation?, note?}` →
  legt één oordeel vast; `status: "clear"` haalt het weg. `POST
  /internal/tips/marks` `{marks: [...]}` doet een hele lijst, alles of niets.
- `GET` en `PUT /internal/tips/profile` `{text}` → het smaakprofiel.

De titel hoeft niet letterlijk te kloppen: "mad max fury road" vindt
*Mad Max: Fury Road*, en wie `film` zegt bij een serie komt bij de serie uit.
Het boek en de film met dezelfde titel blijven twee werken; zonder categorie
vraagt Stroom dan welke bedoeld is. Een titel die niet in de tips staat heeft
een categorie nodig. Situatie en notitie blijven staan als een later oordeel ze
niet meegeeft.

## Import van de batch-run

`api/scripts/import_tips.py` leest de ruwe venster-uitvoer (JSONL per model:
`{item_id, offset, model, tips: [...]}`) en de verificaties (JSONL met
`key, v_keep, v_title, v_creator, v_category, v_confidence`), en vult de drie
tabellen. Idempotent: bestaande `tip_scans` worden overgeslagen. Alle items die
in de uitvoer voorkomen worden `done`. De batch-run verifieerde per titel; dat
oordeel geldt bij de import alleen voor de categorie waar het over ging (die van
de verifier als die voorkomt, anders de meest voorkomende). Andere categorieën
met dezelfde titel verifieert de eerste job daarna zelf (~1.400 werken).

## Code

- `api/services/tips_prompts.py` — prompts (uit de batch-run).
- `api/services/tips_helpers.py` — vensters, titelnormalisatie, parsing van
  modelantwoorden, "door wie"-labels.
- `api/services/tips_aggregate.py` — ruisfilters, `aggregate`, `query_works`.
- `api/services/tips_service.py` — DB/LLM: scannen, verifiëren, de job.
- `api/services/tips_manual.py` — zelf ingestuurde lijsten: validatie en opslag.
- `api/services/tips_marks.py` — eigen oordeel, smaakprofiel en het advies voor Okavango.
- `api/routers/tips.py` — `/tips`, `/tips/mentions` en `/inbox/tips` (aggregatie
  5 min gecachet, geleegd na elke job en na elke ingestuurde lijst).
- `web/src/TipsPage.tsx` — de pagina (lamp-icoon in de header, `?tips=1`).
- Tests: `api/tests/test_tips_pure.py` (unit), `api/tests/test_tips_db.py` (db),
  `api/tests/test_tips_manual_pure.py` (unit), `api/tests/test_tips_manual_db.py` (db),
  `api/tests/test_tips_marks_pure.py` (unit), `api/tests/test_tips_marks_db.py` (db).
