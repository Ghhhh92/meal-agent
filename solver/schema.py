"""Shared, serializable contracts for the pure-function solver.

This module is the only Python source of truth for values crossing the solver
boundary.  It intentionally contains data models only: session lifecycle,
normalization, hard filtering, retrieval, and presentation belong elsewhere.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = "1.0"

PreferenceWeight = Annotated[float, Field(ge=-1.0, le=1.0)]
NutritionScore = Annotated[int, Field(ge=-2, le=2)]

SourceMode = Literal["explicit", "rebuilt_from_messages", "rebuilt_from_profile"]
ClinicalLevel = Literal["normal", "low", "strict_low", "high"]
PeopleSource = Literal["explicit", "from_phrase", "inferred_default"]
MealSlot = Literal["早餐", "午餐", "晚餐", "下午茶", "夜宵", "未指定"]
ServiceStyle = Literal["单人简餐", "家常", "便当", "宴请"]
TargetType = Literal["dish_name", "ingredient", "cuisine", "slot"]
ExclusionScope = Literal["dish", "slot", "whole_plan"]
RecipeSource = Literal["library", "generated"]
ConflictKind = Literal["hard_hard", "hard_soft", "soft_soft", "resource"]
ConflictResolution = Literal[
    "explained",
    "sacrificed_hard",
    "narrowed_scope",
    "auto_resolved_latest_wins",
]
MeatVeg = Literal["荤", "素", "不确定"]
Temperature = Literal["冷", "热", "不确定"]
RecipeRole = Literal["主食", "汤羹", "甜点", "凉菜", "热菜", "其他"]


class ContractModel(BaseModel):
    """Strict base model used by every solver boundary object."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class SessionMeta(ContractModel):
    session_id: str
    turn: int = Field(default=1, ge=1)
    trace_id: str
    source_mode: SourceMode
    created_at: str
    updated_at: str


class ProfileRef(ContractModel):
    profile_id: int | None = Field(default=None, ge=1, le=50)
    bound: bool = False
    fallback_used: bool = True
    raw_fields_seen: list[str] = Field(default_factory=list)


class HardConstraints(ContractModel):
    allergens: list[str] = Field(default_factory=list)
    allergen_source: list[str] = Field(default_factory=list)
    forbidden_ingredients: list[str] = Field(default_factory=list)
    forbidden_tags: list[str] = Field(default_factory=list)
    clinical: dict[str, ClinicalLevel] = Field(default_factory=dict)
    clinical_source: dict[str, str] = Field(default_factory=dict)
    religious: list[str] = Field(default_factory=list)
    locked: bool = False


class SoftPreferences(ContractModel):
    taste: dict[str, PreferenceWeight] = Field(default_factory=dict)
    taste_source: dict[str, str] = Field(default_factory=dict)
    cuisine_pref: dict[str, PreferenceWeight] = Field(default_factory=dict)
    efficacy: list[str] = Field(default_factory=list)
    texture: list[str] = Field(default_factory=list)
    difficulty_pref: int | None = Field(default=None, ge=1, le=5)
    novelty_pref: PreferenceWeight = 0.0


class RatioTarget(ContractModel):
    target: str
    tolerance: int = Field(default=1, ge=0)


class MethodDiversity(ContractModel):
    min_distinct: int = Field(default=2, ge=1)


class AudienceMember(ContractModel):
    role: str
    constraints: list[str] = Field(default_factory=list)
    source_turn: int = Field(ge=1)


class StructureConstraints(ContractModel):
    people: int = Field(default=1, ge=1, le=20)
    people_source: PeopleSource = "inferred_default"
    meal_slot: MealSlot = "未指定"
    dish_count: int | None = Field(default=None, ge=1)
    role_plan: dict[str, int] = Field(default_factory=dict)
    service_style: ServiceStyle = "家常"
    meat_veg_ratio: RatioTarget = Field(
        default_factory=lambda: RatioTarget(target="3:2", tolerance=1)
    )
    cold_hot_ratio: RatioTarget = Field(
        default_factory=lambda: RatioTarget(target="1:4", tolerance=1)
    )
    method_diversity: MethodDiversity = Field(default_factory=MethodDiversity)
    audience_members: list[AudienceMember] = Field(default_factory=list)
    formality: int = Field(default=3, ge=1, le=5)


class TimeBudget(ContractModel):
    max_minutes: int | None = Field(default=None, ge=1)
    per_dish_max_minutes: int | None = Field(default=None, ge=1)
    max_difficulty: int | None = Field(default=None, ge=1, le=5)
    prep_ahead_ok: bool = True


class InventoryConstraints(ContractModel):
    must_use: list[str] = Field(default_factory=list)
    available: list[str] = Field(default_factory=list)
    strict: bool = False


class SharedPreferences(ContractModel):
    prefer_shared_ingredients: bool = False
    main_protein_hint: list[str] = Field(default_factory=list)


class Exclusion(ContractModel):
    target: str
    target_type: TargetType
    scope: ExclusionScope
    slot_id: str | None = None
    reason_raw: str
    reason_code: str
    turn: int = Field(ge=1)
    expires_at_turn: int | None = Field(default=None, ge=1)


class PlanSlot(ContractModel):
    slot_id: str
    role: str
    dish_name: str
    recipe_id: str
    source: RecipeSource
    content_hash: str
    servings: int = Field(ge=1)
    reason_codes: list[str] = Field(default_factory=list)


class GlobalMetrics(ContractModel):
    meat_veg: str = "0:0"
    cold_hot: str = "0:0"
    methods: list[str] = Field(default_factory=list)
    total_minutes: int | None = Field(default=None, ge=0)


class PlanVersion(ContractModel):
    version: int = Field(ge=1)
    turn: int = Field(ge=1)
    slots: list[PlanSlot] = Field(default_factory=list)
    global_metrics: GlobalMetrics = Field(default_factory=GlobalMetrics)
    superseded_by: int | None = Field(default=None, ge=1)


class Conflict(ContractModel):
    conflict_id: str
    kind: ConflictKind
    parties: list[str] = Field(min_length=2)
    detected_at_turn: int = Field(ge=1)
    resolution: ConflictResolution
    resolution_note: str
    must_surface: bool = True


class ProvenanceEntry(ContractModel):
    turn: int = Field(ge=1)
    utterance: str | None = None
    via: str


class NutritionMember(ContractModel):
    name: str = Field(min_length=1, max_length=24, pattern=r"^[^：:\r\n]+$")
    profile_id: int | None = Field(default=None, strict=True, ge=1, le=50)
    share: float = Field(default=1, gt=0, le=1000, allow_inf_nan=False)
    max_sodium_mg: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    min_protein_g: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class ConstraintStack(ContractModel):
    """Canonical input shared by dialog, solver, and verifier modules."""

    schema_version: Literal[SCHEMA_VERSION] = SCHEMA_VERSION
    meta: SessionMeta
    profile_ref: ProfileRef = Field(default_factory=ProfileRef)
    hard: HardConstraints = Field(default_factory=HardConstraints)
    soft: SoftPreferences = Field(default_factory=SoftPreferences)
    structure: StructureConstraints = Field(default_factory=StructureConstraints)
    time_budget: TimeBudget = Field(default_factory=TimeBudget)
    inventory: InventoryConstraints = Field(default_factory=InventoryConstraints)
    shared: SharedPreferences = Field(default_factory=SharedPreferences)
    exclusions: list[Exclusion] = Field(default_factory=list)
    plan_versions: list[PlanVersion] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    provenance: dict[str, ProvenanceEntry] = Field(default_factory=dict)
    nutrition_members: list[NutritionMember] = Field(default_factory=list)
    asked_meal_details: bool = False
    allergy_unconfirmed: bool = False


class Ingredient(ContractModel):
    segment: str | None = None
    name: str
    normalized: str
    amount: float | None = Field(default=None, ge=0)
    amount_text: str | None = None


class RecipeCard(ContractModel):
    """Normalized retrieval result consumed by the solver."""

    dish_id: str
    name: str
    ingredients: list[Ingredient] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    duration_min: int | None = Field(default=None, ge=0)
    raw_label: list[str] = Field(default_factory=list)
    meat_veg: MeatVeg = "不确定"
    temp: Temperature = "不确定"
    cook_method: list[str] = Field(default_factory=list)
    role: RecipeRole = "其他"
    allergens: list[str] = Field(default_factory=list)
    nutrition_tendency: dict[str, NutritionScore | None] = Field(default_factory=dict)
    retrieval_score: float = Field(default=0.0, allow_inf_nan=False)


class ScoredRecipe(ContractModel):
    """A candidate plus transparent, machine-readable scoring evidence."""

    recipe: RecipeCard
    score: float
    component_scores: dict[str, float] = Field(default_factory=dict)
    reason_codes: list[str] = Field(default_factory=list)
    penalty_codes: list[str] = Field(default_factory=list)


class MealPlan(ContractModel):
    """Public solver output; presentation layers may render but not reinterpret it."""

    version: int = Field(ge=1)
    turn: int = Field(ge=1)
    slots: list[PlanSlot] = Field(default_factory=list)
    global_metrics: GlobalMetrics = Field(default_factory=GlobalMetrics)
    conflicts: list[Conflict] = Field(default_factory=list)
    total_score: float = 0.0
