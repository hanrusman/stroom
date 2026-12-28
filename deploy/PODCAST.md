# Stroom: tekst naar podcast

Geïnstalleerd op Strongbad op 22 oktober 2026. Open
`https://stroom.c4w.nl/?podcast=1` of de microfoon in de navigatie.
Plak Engelse tekst (maximaal 4.000 tekens), kies een beschikbaar model en genereer.
De tekst wordt uitgesproken zonder LLM-bewerking of digestkoppeling. De historie
bewaart tekst, model, generatietijd en MP3. Audio blijft achter Stroom-login.

## Capaciteit en modelkeuze

De Incus-guest waarin Stroom draait heeft ongeveer 6 GB RAM. De veel grotere
RAM-teller op strongbad.nl geldt voor de fysieke host. De A2 wordt gedeeld.

| Model-ID | Standaard vrijgegeven | Kiesbaar zodra |
|---|---|---|
| `kittentts` | Ja | VoiceStudio het model meldt (CPU, KittenML/kitten-tts-mini-0.8) |
| `omnivoice` | Ja | VoiceStudio het model geïnstalleerd en `accelerated` meldt |
| `cosyvoice` | Nee | Past niet in het geheugen van deze guest (zie hieronder) |

`PODCAST_ENABLED_MODELS` staat standaard op `kittentts,omnivoice`. Een model zonder
bevestigde GPU-versnelling blijft in de keuzelijst uitgeschakeld. Beperk tot
`PODCAST_ENABLED_MODELS=kittentts` als ook OmniVoice het guestbudget overschrijdt.

Proef van 20 november 2026 met één Engelse tekst van 1.396 tekens (237 woorden):

| Model | Resultaat | Rekentijd | Audio |
|---|---|---|---|
| `omnivoice` | Klaar | 103 s, inclusief koud laden | 1:25 |
| `kittentts` | Klaar | 348 s (circa 0,25 s per teken) | 2:15 |
| `cosyvoice` | Mislukt | OOM bij 3 GiB én bij tijdelijk 5 GiB | geen |

CosyVoice meldt zich in VoiceStudio als `accelerated`, maar bij het laden ontbreekt
`CUDAExecutionProvider` voor de ONNX-delen, die daardoor in het werkgeheugen draaien.
Bij 3 GiB stopte de OOM-killer de sidecar; bij 5 GiB de hele container (exit 137,
automatische herstart). De guest heeft 7,6 GB, dus verder verhogen is geen optie.
Geef het model pas weer vrij (`PODCAST_ENABLED_MODELS=kittentts,omnivoice,cosyvoice`
in de root-`.env`) als die ONNX-delen aantoonbaar op de A2 draaien.

Zet in de wachtrij de GPU-modellen vóór Kitten: er loopt één conversie tegelijk en
Kitten houdt de rij minutenlang bezet.

VoiceStudio draait apart van de API: 3 GiB hard geheugenmaximum, geen extra swap,
1 CPU en maximaal drie herstartpogingen. Meet ook het totale guestgebruik: andere
containers hebben eigen limieten waarvan de som groter is dan het guestgeheugen.

Stroom verwerkt één conversie tegelijk; maximaal drie aanvragen wachten/verwerken
en maximaal dertig tests blijven bewaard (maximaal 32 MiB audio per test). Een test
wacht maximaal één uur en genereert maximaal vijftien minuten.

Postgres-sloten: een eigen converterslot zorgt voor één conversie tegelijk. Het
GPU-slot nemen de decision-scorer en de transcriptieclaimer *gedeeld* (ze blokkeren
elkaar dus niet), een OmniVoice/CosyVoice-conversie neemt het *exclusief* en wacht
daarnaast op lopende transcriptie. KittenTTS draait op de CPU en raakt het GPU-slot
niet aan, en wacht ook niet op transcriptie of A2-cijfers. Een test verwijderen
kan altijd, behalve de test die op dat moment wordt gemaakt. Andere aanroepers van
de GPU vallen buiten deze sloten.

De hostcontrole wacht bij load1/cores > 0,85, <12 GiB vrij host-RAM, <15 GB vrije
host-rootdisk, ontbrekende cijfers of cijfers ouder dan vijf minuten. Voor de twee
GPU-modellen geldt bovendien A2-gebruik <=20% en respectievelijk >=6/8 GiB vrij
VRAM. Dit zijn toelatingsgrenzen, geen gemeten modelvereisten of reservering van
Immich-capaciteit. Een HTTP-timeout kan een upstream generatie nog laten doorlopen.

## Reproduceerbare installatie

`vps-stacks/docker-compose.yml` neemt deze overlay op in dezelfde `include.path`
als `stroom/docker-compose.yml`. Gebruik de normale root-Compose; voeg deze overlay
niet nogmaals toe met `-f` (dat verdubbelt onder andere security_opt).

1. Werk `stroom-src` en `vps-stacks` via Git bij; behoud lokale bestanden.
2. Bij een nieuwe installatie: voer vanuit `stroom-src` migratie 026 uit vóór
   inschakeling van de worker:
   `docker exec -i stroom-db psql -U stroom -d stroom -v ON_ERROR_STOP=1 < schema/migrations/026-podcast-tests.sql`.
3. Bewaar een willekeurige `STROOM_VOICESTUDIO_KEY` uitsluitend in de private
   root-`.env`. Stroom en VoiceStudio gebruiken dezelfde sleutel; niet loggen.
4. Vanuit `/opt/stacks/vps-stacks`: `docker compose config --quiet`,
   `docker compose build stroom-voice`, vervolgens
   `docker compose up -d --no-deps stroom-voice`.
5. Controleer `/health` en de ingelogde `/engines/tts`. De koppeling verwacht
   `backends` met `id`, `available` en `routing_status`. De runtimecatalogus
   bewijst niet dat gewichten al gedownload zijn. Test een korte generatie.
6. Activeer alleen de API: `docker compose up -d --no-deps stroom-api`.
   Maak de audiomap aan met eigenaar UID/GID 1000: `docker exec --user 0 stroom-api
   sh -c 'mkdir -p /data/podcast-tests && chown 1000:1000 /data/podcast-tests && chmod 750 /data/podcast-tests'`.
   De bestaande /data-parent is van UID 1001; wijzig alleen deze nieuwe submap.
   Bouw `web` naar een stagingmap. Kopieer eerst nieuwe assets naar `web/dist/assets`
   en vervang daarna `web/dist/index.html`. De stroom-web-bindmount leest die
   map; stroom-web staat sinds vps-stacks#53 weer in `vps-stacks/stroom/docker-compose.yml`.
7. Test ingelogd generatie, historie, afspelen en downloaden. Zonder login moeten
   de historie, catalogus en MP3 401 teruggeven.

De lokale image `stroom-voice:0.5.6-cpu1` bouwt op de gepinde upstream image:
`ghcr.io/debpalash/voicestudio:0.5.6@sha256:588fe119082bb97e722f5e53fe7b0fe1a406885bf72a4c60889d3d03376d7768`.
`voicestudio/Dockerfile` beperkt uitsluitend Kittens ONNX-session tot één intra- en
inter-op thread en schakelt thread-spinning uit. De standaardruntime maakte pools
voor de fysieke host, waardoor de één-CPU-container ernstig werd vertraagd en
Incus-affiniteitsfouten logde. De build faalt als de verwachte upstream regel verandert.

`OMNIVOICE_DATA_DIR` staat expliciet op het permanente volume. De beheerspagina
is uitsluitend via 127.0.0.1:3900/SSH-tunnel bereikbaar. ASR- en watermark-preload
staan uit; het normale audiowatermerk tijdens generatie blijft behouden.

## Zwaardere modellen

Het optionele `podcast.gpu.compose.yml` geeft alleen CDI-device 0 door. Controleer
vooraf dat dit de A2 is: de hostcontrole meet de A2, dus een ander device maakt die
controle zinloos. Test nieuwe modellen afzonderlijk, inclusief koude laadpiek en
lange tekst; verhoog niet automatisch het geheugenmaximum. `PODCAST_VOICE_<MODELID>` kan een bestaand stemprofiel kiezen.

VoiceStudio kan geïnstalleerde OmniVoice-gewichten bij opstarten voorladen. Kitten
als actieve backend kiezen schakelt dit niet aantoonbaar uit. Meet herstarts opnieuw
nadat andere modellen zijn geïnstalleerd. De koppeling accepteert modellicenties
niet automatisch.

## Dagpodcast via Gemini TTS

Los van de testpagina hierboven: `services/podcast_daily.py` neemt een script met
een of twee sprekers op via de Gemini-API, op dezelfde manier als `render_gemini.py`
van Uitzoeklab (Interactions API, `gemini-3.8-flash-tts`, stukken van hooguit 450
woorden). Geen GPU, geen VoiceStudio. `services/podcast_script.py` schrijft het
script uit het materiaal van de dag (zie "Script schrijven" hieronder). De dagkiezer
en de speler in de app en de cron volgen nog.

Een script is platte tekst met per regel `Naam: tekst`; lege regels en regels met
`#` tellen niet mee. Hooguit twee sprekers, een beurt hooguit 450 woorden.

| Route | Doet |
|---|---|
| `GET /podcast-daily` | Laatste dertig afleveringen, verbruik van vandaag en het dagmaximum |
| `POST /podcast-daily` | Script in de rij: `{"script": "...", "day": "2026-12-24", "minutes": 30, "title": "...", "voices": {"Mirjam": "nl-nl-techagent-5", "Ruben": "nl-nl-storyteller-2"}}`; alleen `script` is verplicht |
| `GET /podcast-daily/material` | Wat er nu ligt voor een script, en welke lengte dat draagt |
| `GET /podcast-daily/feed` | Het adres van de podcastfeed, om in een podcastapp te plakken |
| `GET`, `PUT /podcast-daily/listener` | Bronnen die nooit naverteld worden: `{"always": ["Naam\|podcast"], "often": ["Naam"], "seldom": ["Naam"]}`; `seldom` valt niet af maar krijgt voorrang; het antwoord noemt onder `unmatched` regels zonder actieve bron |
| `GET`, `PUT /podcast-daily/editor` | De redacteur die de luisteraar kent: `{"enabled": true, "profile": "...", "news": ["Naam\|rss"]}`. Uit of zonder profiel kiest de oude redacteur |
| `GET /podcast-daily/preview?minutes=15` | Wat de redacteur nu zou kiezen, zonder script of opname; kost één modelaanroep |
| `PUT /podcast-daily/days/{dag}` | Lengtekeuze voor een dag: `{"minutes": 30, "auto_record": true}`; `"minutes": null` haalt de keuze weg |
| `POST /podcast-daily/days/{dag}/script` | Script laten schrijven; optioneel `{"minutes": 15, "model": "cloud-kimi", "auto_record": false}` |
| `POST /podcast-daily/{id}/record` | Een script dat op akkoord wachtte, naar de opname |
| `GET /podcast-daily/{id}` | Eén aflevering, met script en `script_meta` (indeling, bronnen, woorden per onderdeel) |
| `GET /podcast-daily/{id}/audio` | De MP3 (24 kHz mono, 64 kbit/s: een uur is ongeveer 29 MB) |
| `POST /podcast-daily/{id}/retry` | Mislukte opname opnieuw; stukken die af waren, komen uit de cache |
| `DELETE /podcast-daily/{id}` | Aflevering en audio weg |

`GET` en `POST /podcast-daily` werken ook met `x-stroom-internal-token` (cron,
proef); de rest vraagt een login. Met `day` is er één aflevering per dag: opnieuw
insturen vervangt het script en de audio. Zonder `day` is het een losse proef.

Kosten en grenzen:

- Audio kost 9 dollar per miljoen audiotokens, 25 tokens per seconde: ongeveer
  1,4 cent per minuut. Proef van 23 december 2026: 299 woorden, 1:28 audio, 28 s
  rekentijd, 2 cent.
- Google telt TTS-verzoeken per dag (Tier 1: 100, nieuwe dag rond 09:00 Nederlandse
  tijd) en Uitzoeklab gebruikt dezelfde sleutel. Stroom stopt daarom zelf bij
  `PODCAST_DAILY_MAX_REQUESTS` (standaard 40) per quotumdag; elke poging telt mee.
- Bij het eigen maximum of Googles daglimiet blijft de aflevering in de rij staan,
  met een melding, en probeert de worker het elk half uur opnieuw. Stukken die al
  zijn opgenomen staan in `/data/podcast-daily/cache/<id>/` en worden niet opnieuw
  betaald; dat geldt ook na een herstart.
- Per stuk wordt het tempo gecontroleerd (120 tot 235 woorden per minuut). Ligt het
  daarbuiten, dan volgt één herkansing en blijft de beste opname; de aflevering
  krijgt dan een melding. Er is geen controle op uitspraak of verkeerde stem.
- Eén opname tegelijk, hooguit drie in de rij. Er is nog geen opruimregel voor
  oude afleveringen.

### Script schrijven

De vorm komt van twee FD-podcasts. Geen teasers en geen begroeting: de aflevering
begint met het eerste verhaal.

| Lengte | Opbouw |
|---|---|
| Kwartier | Drie verhalen zoals Dagkoers ze brengt, en één aflevering om zelf te luisteren |
| Half uur | Dezelfde drie verhalen, dan één vraag die meerdere bronnen verbindt zoals in Toegevoegde Waarde, een kort slotonderwerp en de luistertip |
| Uur | Daarbovenop een navertelling van de beste lange aflevering van de dag en een stuk voor de vrije tijd |

Een verhaal is een gesprek tussen de presentator, die inleidt en korte vragen stelt,
en de redacteur, die de stukken heeft gelezen. De drie verhalen zijn niet even lang:
de redacteursstap geeft elk een belang van 1 tot 5 en het woordbudget volgt dat. In
de verdieping zijn de twee stemmen gelijkwaardig: ze leggen de bronnen naast elkaar,
zeggen wie wat beweert en zijn het soms oneens.

De keten, per aangevraagde dag:

1. **Materiaal.** Alle stukken van de laatste 24 uur met een samenvatting of
   beschrijving (actieve bron, niet gearchiveerd), plus de stukken van de twee dagen
   ervoor als achtergrond voor de verdieping, plus de dagdigests. Vooraf vallen af:
   herhalingen ("Best of", "From the Vault"), trailers en aankondigingen van een reeks,
   samenvattingen die alleen een cookiemelding beschrijven, en bronnen uit de
   luisterlijst (`/podcast-daily/listener`, opgeslagen in `app_settings`). De kop van
   een samenvatting (titelregel en Metadata) gaat eraf, want gast en datum kloppen daar
   vaak niet. Er wordt niet op `quality_score` gesorteerd: de
   redacteursstap ziet alles.
2. **Budget.** Doel in woorden = minuten maal het tempo. Dat tempo is de mediaan van
   de laatste vijf opnames, en 170 woorden per minuut zolang die er niet zijn. Draagt
   het materiaal de gekozen lengte niet, dan wordt de aflevering korter en vervalt zo
   nodig de verdieping; dat staat in de melding. Een artikel met volledige tekst draagt
   900 woorden, een lang gesprek tot 2.000. Woorden die een blok niet kan dragen, gaan
   naar de verhalen die nog ruimte hebben, en daarna naar de verdieping.
3. **Redacteur.** Eén modelaanroep met alle titels, 400 tekens van elk stuk en de digests
   kiest de drie verhalen met hun belang, de vraag voor de verdieping, het
   slotonderwerp en de luistertip. De code controleert de keuze: een verhaal bestaat
   uit stukken van vandaag, de verdieping uit minstens drie stukken van minstens twee
   bronnen. Zonder bruikbaar antwoord volgen de drie stukken met de meeste inhoud.
4. **Vervolg.** De onderwerpen van de afleveringen van de afgelopen twee weken gaan mee naar
   de redacteur. Geeft een stuk van vandaag nieuwe informatie over zo'n onderwerp, dan
   komt er een kort blok "nieuw bij een eerder onderwerp".
5. **Uitschrijven.** Per blok één aanroep, twee tegelijk. Het model krijgt van elk stuk
   de samenvatting en, als het transcript te lang is, fragmenten uit het hele gesprek:
   begin, slot, acht plekken daartussen en zinnen met getallen. De lengte is een
   maximum: een verhaal hooguit 750 woorden, een navertelling 1.600. Het model stopt
   zodra het punt gemaakt is; de aflevering mag dus korter uitvallen dan gekozen.
   Onder 45 procent van het maximum of 20 procent erboven volgt één herkansing.
6. **Getallen.** Het model schrijft getallen in cijfers. Elk getal vanaf 13 wordt
   teruggezocht in het transcript of de oorspronkelijke tekst; de samenvatting telt
   alleen als er geen transcript is, want die is door een model gemaakt en zit er soms
   naast. Wat niet terugkomt, gaat één keer terug naar het model. Wat dan nog niet
   klopt, staat in `script_meta.notes` en in de melding bij de aflevering.
7. **Vormcontrole.** Alleen regels van de twee presentatoren blijven; opmaak, links,
   haakjes en gedachtestreepjes gaan eruit en de getallen worden voluit geschreven.

Daarna gaat de aflevering naar de opname (`queued`), of wacht hij op akkoord
(`scripted`) als `auto_record` uit staat. De status loopt dus:
`planned` > `scripting` > (`scripted` >) `queued` > `rendering` > `ready`.

Wat de keten niet doet: namen en citaten nalopen, en beweringen zonder getal. Zet
`auto_record` uit zolang je de scripts eerst wilt lezen.

Het model kies je bij Beheer onder "Script van de dagpodcast" (`podcast_script` in de
modelinstellingen, standaard `cloud-kimi`), of per aanvraag met `model`.

#### De redacteur die de luisteraar kent

`services/podcast_editor.py`, aan met de instelling hierboven. Hij vervangt stap 3:

- De code geeft elk stuk een voorrang van 1 tot 10: de score (anders het gemiddelde van
  de bron over dertig dagen, anders 6), gecorrigeerd voor het gemiddelde van de vorm,
  0,4 per punt brongewicht boven of onder de 5, 1 erbij voor een reeks uit `seldom`, 2
  erbij voor een bewaard stuk, 2 eraf bij alleen een beschrijving en 1 eraf voor een
  fragment onder de vier minuten.
- Het model krijgt het profiel en de lijst op voorrang, bundelt en schrapt, en wijst los
  daarvan het nieuws van de dag aan op gevolgen.
- De code kiest: twee verhalen uit eigen bronnen en één nieuwsverhaal, elk van een andere
  bron. Een tweede verhaal uit dezelfde hoek moet een punt hoger staan. Ontbreekt nieuws,
  dan komt er een derde eigen verhaal. De tip en de lange navertelling komen uit wat
  overblijft.
- Sluit een aflevering uit een reeks die de luisteraar zelf volgt aan op een verhaal, dan
  verwijst het script er in één zin naar.
- Wat er gepasseerd en geschrapt is, staat in `script_meta.report`.

Bij beide redacteurs komt een behandeld stuk twee weken niet terug.

Instellingen (root-`.env`; de overlay geeft ze door aan `stroom-api`):

| Variabele | Standaard | Betekenis |
|---|---|---|
| `PODCAST_DAILY_ENABLED` | `0` | `1` start de worker en opent `POST` |
| `GEMINI_API_KEY` | | Komt in de container als `PODCAST_GEMINI_API_KEY`; moet op een betaald project zitten |
| `PODCAST_DAILY_MAX_REQUESTS` | `40` | Eigen dagmaximum aan TTS-verzoeken |
| `PODCAST_DAILY_VOICES` | `nl-nl-techagent-5,nl-nl-storyteller-2` | Stemmen voor de eerste en tweede spreker. Alle Nederlandstalige stemmen: `GET /v1beta/voices?languageCode=nl-NL` |
| `PODCAST_DAILY_STYLES` | leeg | Toonaanwijzing per spreker, gescheiden door een rechte streep; gaat mee als `style` in het verzoek |
| `PODCAST_DAILY_MODEL` | `gemini-3.8-flash-tts` | TTS-model |
| `PODCAST_DAILY_MP3_LEVEL` | `0.6` | 0.4 = 96, 0.6 = 64, 0.8 = 40 kbit/s |
| `PODCAST_DAILY_HOSTS` | `Mirjam,Ruben` | Namen: de eerste presenteert en krijgt de eerste stem, de tweede is de redacteur |
| `PODCAST_DAILY_HOURS` | `24` | Hoe ver het materiaal teruggaat |
| `PODCAST_DAILY_SCRIPT_CONCURRENCY` | `2` | Onderdelen die tegelijk geschreven worden |

### Elke dag een aflevering

De dagplanner (`services/podcast_plan.py`) maakt elke dag een aflevering zonder dat iemand de API aanroept.

- **20:00**: een melding via ntfy vraagt welke lengte de aflevering van morgen krijgt, met drie knoppen: kwartier, half uur, uur. Zonder antwoord blijft het een kwartier.
- **05:30**: de dag gaat naar de scriptworker en daarna naar de opname. Kiezen kan tot dat moment.
- **Klaar**: een melding met een link naar de audio. Mislukt het, dan staat de fout in de melding.

De knoppen zijn ondertekende links (`/podcast-daily/link/...`). De telefoon roept ze aan zonder in te loggen; de handtekening is een HMAC over de dag en de keuze, met `STROOM_INTERNAL_TOKEN` als sleutel. Een link werkt alleen voor die ene dag en die ene keuze: kiezen kan tot de dag zelf, luisteren zolang de aflevering bestaat. Met `PODCAST_DAILY_LINK_SECRET` krijgen de links een eigen sleutel; die vervangen trekt alle oude links in.

| Variabele | Standaard | |
|---|---|---|
| `PODCAST_DAILY_AUTO` | uit | `1` zet de planner aan, bovenop `PODCAST_DAILY_ENABLED` |
| `PODCAST_DAILY_PUBLIC_URL` | leeg | Adres van de API zoals de telefoon het ziet, bijvoorbeeld `https://stroom.example/api`. Zonder dit komt er geen vraag en geen luisterlink |
| `PODCAST_DAILY_ASK_AT` | `20:00` | Tijd van de avondvraag |
| `PODCAST_DAILY_MAKE_AT` | `05:30` | Start van het script; tot zes uur daarna begint de planner nog |
| `PODCAST_DAILY_DEFAULT_MINUTES` | `15` | Lengte zonder antwoord |
| `NTFY_ENDPOINT`, `NTFY_TOPIC`, `NTFY_TOKEN` | | Dezelfde als voor de melding van de scorer |

**Podcastfeed.** `GET /podcast-daily/feed` geeft na inloggen één vast, ondertekend adres. Een podcastapp haalt daar alle afleveringen op, zonder login. Er verdwijnt niets vanzelf. Wie het adres heeft, kan meeluisteren: deel het niet, en kies bij het toevoegen in Pocket Casts voor een privéfeed. De feed staat op `itunes:block`. `PODCAST_DAILY_LINK_SECRET` vervangen trekt het adres in; daarna moet de app het nieuwe krijgen.

**Korter dan gepland.** Een verhaal mag stoppen als het punt gemaakt is. Vallen de verhalen samen meer dan 300 woorden korter uit dan gepland, dan schrijft de keten er een onderwerp bij uit de kandidaten die overbleven, tot vijf verhalen (`fill` in `podcast_script.py`). De titel wordt pas gemaakt als vaststaat welke verhalen erin zitten.

**Wereldnieuws en betekenis.** Oorlog en wereldpolitiek worden alleen een verhaal als een stuk uitlegt wat er speelt. Anders noemt de aflevering hooguit één gebeurtenis kort (`brief`), met de kern van een aflevering of analyse erover, of niets. Wat alleen kort genoemd is, mag later nog een verhaal worden. De redacteur geeft per onderwerp in `meaning` aan wat het verandert voor de wereld, het werk of thuis; de makers brengen dat als inschatting.

**Shownotes en lessenpagina.** Elke opgenomen aflevering wordt ook een gewoon item in Stroom, met hetzelfde id (`services/podcast_page.py`). De shownotes beginnen met een korte inleiding en een link naar `/?item=<id>`: daar staan de samenvatting, de lessen (te waarderen en te bewaren), het script en de vragenknop. Daaronder volgen de onderdelen met hun bronnen als link. Het item hangt onder de bron `Stroom Dagpodcast`, die uit staat, en is gearchiveerd. Daardoor komt het niet in de lijsten en nooit in het materiaal voor een volgende aflevering. De samenvatting en de lessen van een dagelijkse aflevering komen uit de gewone samenvatrij en staan er dus een paar minuten na de opname. De lessen hebben een eigen opdracht (`LESSONS_SYSTEM`): het inzicht beschrijven, zonder raad aan de lezer. Een losse aflevering brengt ze zelf mee in `script_meta`: `origin`, `intro`, `summary`, `lessons` (`title`, `body`) en per blok `start` (seconden), `sources` en `links`. Na het invoegen of wijzigen van zo'n rij:

```bash
docker exec stroom-api python -c "import asyncio; from core.db import async_session_maker as m; from services.podcast_page import publish; print(asyncio.run(publish(m, '<id>')))"
```

Een dag overslaan: `PUT /podcast-daily/days/<dag>` met `{"minutes": null}` haalt de geplande dag weg, maar de planner zet hem om 05:30 terug. Wil je een tijd geen podcast, zet dan `PODCAST_DAILY_AUTO` uit.

Bij een mislukte aflevering komt er één melding. Probeer je daarna met de hand opnieuw en lukt het, dan komt er geen tweede melding.

Uitrollen:

1. Migraties 033, 034 en 036 vanuit `stroom-src`, in die volgorde:
   `docker exec -i stroom-db psql -U stroom -d stroom -v ON_ERROR_STOP=1 < schema/migrations/033-podcast-episodes.sql`
   en hetzelfde voor `034-podcast-script.sql` en `036-podcast-plan.sql`.
2. Audiomap, net als bij de testpagina: `docker exec --user 0 stroom-api sh -c 'mkdir -p /data/podcast-daily && chown 1000:1000 /data/podcast-daily && chmod 750 /data/podcast-daily'`.
3. `PODCAST_DAILY_ENABLED=1` in de root-`.env`, daarna vanuit `/opt/stacks/vps-stacks`:
   `docker compose up -d --no-deps stroom-api`.
4. Controleer `GET /podcast-daily`: `configured` moet `true` zijn. Schiet daarna een
   kort script in en luister het resultaat na.

Terugdraaien: `PODCAST_DAILY_ENABLED=0` en `stroom-api` opnieuw aanmaken. Tabellen
en audio kunnen blijven staan.

## Terugdraaien

Verwijder de podcast-overlay uit de root-include en hermaak alleen stroom-api.
Zonder PODCAST_VOICESTUDIO_URL start geen converterworker. Stop alleen stroom-voice
als dat nodig is; database en audio kunnen behouden blijven. De eerdere podcast-
en digestfunctionaliteit is ongewijzigd.

## Verificatie

175 unit-/databasetests geslaagd met tijdelijke Postgres; Python-lint, TypeScript en
productiebuild geslaagd. Desktop en 390 px browsercontrole: generatieverzoek,
wachtrij, gereedstatus, historie, concepttekst, verwijderen, navigatie en overflow.
Compose is tegen de bestaande serverconfiguratie gevalideerd.

Eerste echte proef na de ONNX-correctie: 8,376 seconden MP3 (134.060 bytes),
40,6 seconden inclusief eerste model-/watermark-load; circa 1,1 GiB container-RAM
na afloop. Geen nieuwe OOM-events in de guest. Dit is één korte proef, geen
benchmark of garantie voor lange teksten of de twee GPU-modellen.

De volledige Stroom-proef leverde een MP3 van 531.884 bytes op in 137,4 seconden
met circa 1,3 GiB container-RAM tijdens verwerking. De historie bleef bewaard;
ingelogd downloaden gaf 200, historie/catalogus/audio zonder login gaven 401.
Proef-ID: `649640da-6f76-4f62-a534-102b4d527b3d`. Begin met korte teksten;
langere teksten kunnen op één CPU de limiet van vijftien minuten bereiken.

Bronnen: [VoiceStudio Docker-installatie](https://github.com/debpalash/VoiceStudio/blob/main/docs/install/docker.md),
[VoiceStudio broncode](https://github.com/debpalash/VoiceStudio),
[Strongbad dashboard](https://strongbad.nl/dashboard.html).
