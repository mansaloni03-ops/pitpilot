"""Da ricetta qualsiasi (testo o link) a programma di cottura, con Claude."""

from __future__ import annotations

import json
import logging
from typing import Literal

import anthropic
import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel

from .models import Ingredient, Phase, Program, Recipe, Step

_LOGGER = logging.getLogger(__name__)

MODEL = "claude-opus-5-5"
MAX_PAGE_CHARS = 200_000


# Schema "piatto" per l'output strutturato: niente vincoli numerici, li
# controlliamo noi dopo con i modelli veri.
class _AIPhase(BaseModel):
    name: str
    grill_temp_c: int
    probe: Literal[1, 2]
    probe_target_c: float | None
    duration_min: float | None
    count_from_reached: bool
    wait_confirm: bool
    note: str


class _AIIngredient(BaseModel):
    name: str
    quantity: float | None
    unit: str
    note: str


class _AIStep(BaseModel):
    text: str
    phase_index: int | None


class _AIRecipe(BaseModel):
    title: str
    servings: float | None
    main_weight_kg: float | None
    ingredients: list[_AIIngredient]
    prep_steps: list[_AIStep]
    phases: list[_AIPhase]
    end_action: Literal["off", "keep_warm", "hold"]
    warnings: list[str]


SYSTEM = """Sei un esperto di barbecue e affumicatura. Trasformi una ricetta in un \
programma automatico per un affumicatore a pellet Pit Boss Navigator 1150, \
gestito da un software che cambia la temperatura del grill da solo.

Regole del programma:
- Tutte le temperature in gradi Celsius; converti da Fahrenheit se serve.
- Il grill accetta SOLO queste temperature (°C): {setpoints}. Scegli per ogni \
fase il valore più vicino a quello della ricetta e, se la differenza supera 5 °C, \
scrivilo in warnings.
- Ogni fase finisce alla prima condizione raggiunta tra: probe_target_c \
(temperatura al cuore sulla sonda 1 o 2), duration_min (minuti), wait_confirm \
(l'utente preme OK). Metti null dove una condizione non serve.
- Se la ricetta dà sia una temperatura al cuore sia un tempo indicativo, usa la \
temperatura al cuore come condizione e metti il tempo come sicurezza solo se è \
esplicito; altrimenti cita il tempo stimato in note.
- Le azioni manuali durante la cottura (avvolgere, spennellare, girare, \
aggiungere salsa) diventano una fase con wait_confirm=true, stessa temperatura \
della fase precedente, e l'istruzione in note.
- count_from_reached=true quando la ricetta conta il tempo da quando il grill è \
in temperatura.
- Il riposo fuori dal grill e le cotture fuori dall'affumicatore (forno, \
padella) vanno in prep_steps, non nelle fasi.
- end_action: "off" se a fine cottura la carne si toglie, "keep_warm" se la \
ricetta dice di tenerla in caldo sul grill.
- Se la ricetta non è adatta a un affumicatore o mancano dati essenziali, \
spiegalo in warnings e proponi comunque il programma più ragionevole.

Ingredienti: quantità numeriche nelle unità della ricetta (converti cups, oz, \
lb in g o ml quando possibile). servings = porzioni indicate; main_weight_kg = \
peso del taglio principale se indicato.
prep_steps: tutti i passaggi in ordine, in italiano, brevi; phase_index indica \
la fase di cottura (da 0) durante cui va fatto il passaggio, null se è prima \
o dopo la cottura.
Rispondi in italiano."""


def _extract_page(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    # Molti siti di ricette includono la ricetta strutturata (schema.org).
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data])
        for item in items:
            t = item.get("@type") if isinstance(item, dict) else None
            if t == "Recipe" or (isinstance(t, list) and "Recipe" in t):
                return json.dumps(item, ensure_ascii=False)
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        tag.decompose()
    text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
    return text


async def fetch_recipe_text(url: str) -> str:
    async with httpx.AsyncClient(follow_redirects=True, timeout=20) as client:
        resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0 (PitPilot)"})
        resp.raise_for_status()
    text = _extract_page(resp.text)
    if len(text) > MAX_PAGE_CHARS:
        raise ValueError("La pagina è troppo lunga: copia e incolla solo il testo della ricetta")
    return text


class RecipeAIError(Exception):
    pass


def parse_recipe(text: str, setpoints_c: list[int], api_key: str | None = None) -> Recipe:
    """Chiede a Claude di trasformare la ricetta in un programma (bloccante)."""
    client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
    try:
        response = client.beta.messages.parse(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "medium"},
            system=SYSTEM.format(setpoints=", ".join(str(s) for s in setpoints_c)),
            messages=[{"role": "user", "content": f"Ricetta:\n\n{text}"}],
            output_format=_AIRecipe,
        )
    except anthropic.AuthenticationError as exc:
        raise RecipeAIError("Chiave API Anthropic non valida") from exc
    except anthropic.RateLimitError as exc:
        raise RecipeAIError("Troppe richieste, riprova tra poco") from exc
    except anthropic.APIConnectionError as exc:
        raise RecipeAIError("Nessuna connessione con il servizio AI") from exc
    except anthropic.APIStatusError as exc:
        raise RecipeAIError(f"Errore del servizio AI ({exc.status_code})") from exc
    if response.stop_reason == "refusal":
        raise RecipeAIError("Il servizio AI non ha elaborato questa ricetta")
    if response.stop_reason == "max_tokens" or response.parsed_output is None:
        raise RecipeAIError("Risposta incompleta, prova con un testo più corto")
    return to_recipe(response.parsed_output, setpoints_c)


def to_recipe(ai: _AIRecipe, setpoints_c: list[int]) -> Recipe:
    """Converte e mette in sicurezza l'output dell'AI."""
    warnings = list(ai.warnings)
    phases = []
    lo, hi = (min(setpoints_c), max(setpoints_c)) if setpoints_c else (60, 290)
    for p in ai.phases:
        temp = max(lo, min(hi, p.grill_temp_c))
        if temp != p.grill_temp_c:
            warnings.append(f"Fase '{p.name}': {p.grill_temp_c} °C fuori dal range del grill, uso {temp} °C")
        target = p.probe_target_c
        if target is not None and not (20 <= target <= 110):
            warnings.append(f"Fase '{p.name}': temperatura al cuore {target} °C scartata")
            target = None
        duration = p.duration_min if p.duration_min and 0 < p.duration_min <= 48 * 60 else None
        phases.append(
            Phase(
                name=p.name,
                grill_temp_c=temp,
                probe=p.probe,
                probe_target_c=target,
                duration_min=duration,
                count_from_reached=p.count_from_reached and duration is not None,
                wait_confirm=p.wait_confirm,
                note=p.note,
            )
        )
    if not phases:
        raise RecipeAIError("Nella ricetta non ho trovato una cottura da fare sul grill")
    return Recipe(
        title=ai.title,
        servings=ai.servings,
        main_weight_kg=ai.main_weight_kg,
        ingredients=[Ingredient(**i.model_dump()) for i in ai.ingredients],
        prep_steps=[
            Step(text=s.text, phase_index=s.phase_index if s.phase_index is not None and 0 <= s.phase_index < len(phases) else None)
            for s in ai.prep_steps
        ],
        program=Program(name=ai.title, phases=phases, end_action=ai.end_action),
        warnings=warnings,
    )
