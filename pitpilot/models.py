"""Modelli dati: programmi di cottura, fasi, ricette."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class Phase(BaseModel):
    """Una fase della cottura.

    La fase finisce alla prima condizione soddisfatta tra quelle impostate:
    temperatura al cuore (probe_target_c), durata (duration_min) o conferma
    manuale (wait_confirm). Se nessuna condizione e' impostata la fase
    finisce subito (utile per un solo cambio di temperatura).
    """

    name: str = "Fase"
    grill_temp_c: int = Field(ge=60, le=290)
    probe: Literal[1, 2] = 1
    probe_target_c: float | None = Field(default=None, ge=20, le=110)
    duration_min: float | None = Field(default=None, gt=0, le=48 * 60)
    count_from_reached: bool = False
    """Se vero, il tempo parte quando il grill raggiunge la temperatura."""
    wait_confirm: bool = False
    """La fase aspetta che tu prema OK (es. 'avvolgi nella carta')."""
    note: str = ""
    """Istruzione mostrata all'inizio della fase."""


class Program(BaseModel):
    name: str = "Cottura"
    phases: list[Phase] = Field(min_length=1)
    end_action: Literal["off", "keep_warm", "hold"] = "off"
    """Alla fine: spegni, mantieni caldo (temperatura minima) o lascia com'e'."""
    keep_warm_c: int = 82


class Ingredient(BaseModel):
    name: str
    quantity: float | None = None
    unit: str = ""
    note: str = ""


class Step(BaseModel):
    text: str
    phase_index: int | None = None
    """A quale fase di cottura e' legato il passaggio (None = preparazione)."""


class Recipe(BaseModel):
    title: str
    servings: float | None = None
    main_weight_kg: float | None = None
    ingredients: list[Ingredient] = []
    prep_steps: list[Step] = []
    program: Program
    warnings: list[str] = []
    source: str = ""


def scale_ingredients(recipe: Recipe, factor: float) -> list[Ingredient]:
    """Ingredienti moltiplicati per un fattore (es. 2 = doppia dose)."""
    out = []
    for ing in recipe.ingredients:
        q = None if ing.quantity is None else round(ing.quantity * factor, 2)
        out.append(ing.model_copy(update={"quantity": q}))
    return out
