# Automatische updates

Dependabot houdt de afhankelijkheden bij; kleine updates mergen vanzelf als de
CI groen is. Wat op `main` staat rolt strongbad 's nachts uit.

## Wat er vanzelf gebeurt

- **Versie-updates** elke maandagochtend (`.github/dependabot.yml`), pas 5 dagen
  na een release (14 bij een major). Patch en minor zitten per map in één PR.
- **Beveiligingsupdates** meteen, zonder wachttijd.
- **Auto-merge** (`.github/workflows/dependabot-automerge.yml`) voor PR's met
  alleen patch- en minor-updates in `api/` (pip) en `web/` (npm), zodra beide
  CI-checks groen zijn. Ook versies `0.x` tellen zo: `0.115 → 0.116` is minor.

## Wat voor jou blijft

| Wat | Waarom |
|-----|--------|
| Major-updates | Kunnen gedrag breken. |
| PR zonder leesbare update-type | Bijvoorbeeld als er alleen iets verdwijnt; telt als major. |
| `embed/` | Niet getest in de CI, wordt niet vanzelf uitgerold. |
| ML-pakketten voor de modelexport | Geen versie-PR's; het int8-model hangt eraan. |
| Dockerfiles | Python-versie kies je zelf (`ci.yml` moet mee). |
| GitHub Actions | Het token van een workflow mag geen workflowbestanden mergen. |
| `deploy/voicestudio/` | GPU-image met patches; geen versie-PR's. |

**Let op:** `web/` wordt niet vanzelf live. Een gemergede web-update staat pas
online na het opnieuw bouwen en kopiëren van `web/dist`.

## Waarop de merge leunt

De CI draait `ruff`, de unit- en db-tests (met Postgres + pgvector), bouwt het
`api`-image, start het en vraagt `/health` op, en voor `web/` typecheck, tests en
build. Niet gedekt: integratietests, echte LLM- en TTS-aanroepen en het klikken
door de UI.

## Pauzeren

Geen nieuwe auto-merges meer:

```bash
gh workflow disable dependabot-automerge.yml
```

Wat al klaarstaat om te mergen ook intrekken:

```bash
gh pr list --repo hanrusman/stroom --author "app/dependabot" --json number --jq '.[].number' | xargs -I{} gh pr merge {} --repo hanrusman/stroom --disable-auto
```

Weer aanzetten met `gh workflow enable dependabot-automerge.yml`. Een PR die
intussen openstond pak je op met een commentaar `@dependabot rebase`.

Eén PR tegenhouden: `gh pr merge <nr> --disable-auto`, of commentaar
`@dependabot ignore this major version` (of `minor`, `dependency`).

Geen nieuwe versie-PR's meer: zet bij een ecosysteem
`open-pull-requests-limit: 0` in `dependabot.yml`.

## Instellingen op GitHub

De workflow weigert te mergen zolang de twee checks niet verplicht zijn. Het
moet klassieke branch protection zijn (geen ruleset), want die leest hij uit.

```bash
gh api -X PUT repos/hanrusman/stroom/branches/main/protection --input - <<'JSON'
{
  "required_status_checks": {
    "strict": false,
    "checks": [
      {"context": "API (ruff + unit tests)", "app_id": 15368},
      {"context": "Web (typecheck + build)", "app_id": 15368}
    ]
  },
  "enforce_admins": false,
  "required_pull_request_reviews": null,
  "restrictions": null
}
JSON
```

```bash
gh api -X PATCH repos/hanrusman/stroom -F allow_auto_merge=true
```

`app_id` 15368 is GitHub Actions: een status met dezelfde naam van iets anders
telt niet. `enforce_admins: false` laat jou als eigenaar nog rechtstreeks pushen
en mergen. Wijzig je de naam van een CI-job, pas dan ook de protection en de
workflow aan.
