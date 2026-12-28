"""Stroom-specifieke kant van de modelkeuze.

Labels, verbergen en volgorde staan op één plek voor Stroom én Okavango: de
`model_info` per model in vps-stacks/litellm/config.yaml. LiteLLM geeft die
ongewijzigd terug via `GET /model/info` (zie routers/settings.py). Een repoint of
nieuw model is daarmee één edit in die config — geen code-edit hier meer.

Wat hier blijft is wat alleen Stroom weet:
- de Stroom-naam ↔ LiteLLM-alias-vertaling (in app_settings/DB staan namen als
  'qwen' en 'muse', niet de alias);
- de categorie (lokaal/embed) en welke modellen krediet-/quota-gevoelig zijn.
Onbekende aliassen zijn per conventie cloud, met de alias als Stroom-naam.
"""
from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass(frozen=True)
class CatalogEntry:
    name: str          # Stroom-naam (wat in app_settings/DB staat)
    litellm: str       # LiteLLM-alias (wat de proxy serveert)
    category: str      # 'local' | 'cloud' | 'embed'
    # Krediet-/quota-gevoelig: kan tijdelijk falen. De UI mag deze markeren en de
    # status live pollen. Nu nergens aan; bedoeld voor een model met eigen sleutel.
    flaky: bool = False


MODEL_CATALOG = [
    # Stroom-naam ≠ alias → vertaling nodig. Cloud-modellen via Ollama Turbo
    # gebruiken hun alias als naam en hoeven hier niet te staan.
    CatalogEntry("qwen", "stroom-bulk", "local"),
    # Muse Glimmer, het tweede model op dezelfde host. Staat hier omdat een
    # onbekende alias als cloud telt.
    CatalogEntry("muse", "lokaal-muse", "local"),
    # Embeddings — nooit in de chat-/digest-keuze tonen
    CatalogEntry("stroom-embed", "stroom-embed", "embed"),
]

# Uitgefaseerde namen → opvolger. Stroom weigert ze in een verzoek en zet een
# opgeslagen keuze om naar de opvolger (zie digest_model_map). Bewust hier en niet
# in de LiteLLM-config: deze regel moet ook gelden als LiteLLM even niet antwoordt,
# en ook als LiteLLM de alias al niet meer kent.
#
# Op 2026-12-28 teruggebracht naar vijf chatmodellen: qwen, muse, cloud-kimi,
# cloud-gemma en cloud-deepseek. Een opvolger staat nooit zelf in deze lijst, en
# een lokale naam gaat altijd naar een lokale opvolger.
RETIRED: Dict[str, str] = {
    # Anthropic en Gemini via de API: de Anthropic-sleutel was ongeldig, waardoor
    # Kimi al stil onder deze namen antwoordde.
    "sonnet": "cloud-kimi",
    "stroom-sonnet": "cloud-kimi",
    "opus": "cloud-kimi",
    "stroom-deep": "cloud-kimi",
    "long": "cloud-kimi",
    "stroom-long-context": "cloud-kimi",
    # Sinds 2026-12-24 is er bij de host nog maar één maat Qwen.
    "lokaal-klein": "qwen",
    "lokaal-midden": "qwen",
    "lokaal-groot": "qwen",
    # Ollama Cloud: nauwelijks gebruikt of overbodig naast de drie die blijven.
    "cloud-kimi-pro": "cloud-kimi",
    "cloud-kimi-code": "cloud-kimi",
    "cloud-qwen-coder": "cloud-kimi",
    "cloud-minimax": "cloud-kimi",
    "cloud-muse-spark": "cloud-kimi",
    "cloud-nemotron": "cloud-kimi",
    "cloud-beam": "cloud-kimi",
    "cloud-glm": "cloud-deepseek",
    "cloud-mistral": "cloud-deepseek",
    "cloud-mistral-4": "cloud-deepseek",
    "cloud-gpt-120b": "cloud-gemma",
    "cloud-gpt-20b": "cloud-gemma",
    # Mistral rechtstreeks, proef van 2026-11-24.
    "mistral-large": "cloud-kimi",
    "mistral-large-2512": "cloud-kimi",
    "mistral-medium": "cloud-kimi",
    "mistral-small": "cloud-gemma",
    "ministral-14b": "cloud-gemma",
    "ministral-8b": "cloud-gemma",
}

BY_NAME: Dict[str, CatalogEntry] = {e.name: e for e in MODEL_CATALOG}
BY_ALIAS: Dict[str, CatalogEntry] = {e.litellm: e for e in MODEL_CATALOG}


@dataclass(frozen=True)
class LiveModel:
    """Eén alias zoals LiteLLM 'm serveert, met de curatie uit config.yaml."""
    alias: str
    label: Optional[str]   # model_info.label; None → UI valt terug op de naam
    hidden: bool           # model_info.hidden: wel geserveerd, niet in de keuze


def parse_model_info(payload: dict) -> List[LiveModel]:
    """`GET /model/info` → één LiveModel per alias, in config-volgorde.

    LiteLLM geeft één regel per deployment; een alias met meerdere deployments
    telt één keer (de eerste bepaalt label/hidden)."""
    out: List[LiveModel] = []
    seen = set()
    for d in payload.get("data", []):
        alias = d.get("model_name")
        if not alias or alias in seen:
            continue
        seen.add(alias)
        info = d.get("model_info") or {}
        out.append(LiveModel(
            alias=alias,
            label=info.get("label") or None,
            hidden=bool(info.get("hidden", False)),
        ))
    return out


def entry_for_alias(alias: str) -> Optional[CatalogEntry]:
    return BY_ALIAS.get(alias)


def stroom_name_for_alias(alias: str) -> str:
    """LiteLLM-alias → Stroom-naam. Onbekende alias → identiteit (cloud-conventie)."""
    e = BY_ALIAS.get(alias)
    return e.name if e else alias


def is_local_alias(alias: str) -> bool:
    """Draait deze LiteLLM-alias op het eigen model van strongbad?"""
    e = BY_ALIAS.get(alias)
    return e is not None and e.category == "local"


def is_embedding_alias(alias: str) -> bool:
    """Embeddings horen niet thuis in de chat-/digest-keuze."""
    e = BY_ALIAS.get(alias)
    if e is not None:
        return e.category == "embed"
    return "embed" in alias.lower()
