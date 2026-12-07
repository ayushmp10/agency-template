"""Structured-output schemas for each Claude step.

The API enforces these shapes (output_config.format), so the pipeline no
longer has to strip markdown fences or hope the model returned valid JSON.
"""

from typing import Literal, Optional

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- qualifier
class LeadEvaluation(BaseModel):
    verdict: Literal["QUALIFIED", "DISQUALIFIED"]
    opportunity_score: int = Field(description="1 = modern site / no need, 10 = broken or urgent need")
    justification: str
    primary_deficiency: Literal[
        "NO_WEBSITE", "SOCIAL_MEDIA_ONLY", "PDF_MENU_ONLY", "NON_RESPONSIVE_MOBILE",
        "OUTDATED_LEGACY_DESIGN", "POOR_CONVERSION_CTAS", "CORPORATE_CHAIN_OR_MODERN_SITE",
    ]
    target_client_pitch: str


# ------------------------------------------------------------------ curator
class StoryBlock(BaseModel):
    badge: str = Field(description="Real detail such as 'Since 2016'; empty if not in the source")
    headline: str
    narrative: str


class CatalogItem(BaseModel):
    name: str
    price: str = Field(description="Exactly as published, e.g. '$12.50'. Empty string if the source shows no price.")
    description: str
    image: str = Field(description="URL from the discovered photography, or empty string")
    badge: str = Field(description="Only if the source marks it (e.g. 'Signature'); otherwise empty")
    tags: list[str]


class CatalogCategory(BaseModel):
    category_id: str
    category_name: str
    description: str
    items: list[CatalogItem]


class CustomizerStep(BaseModel):
    step_name: str
    options: list[str]


class Customizer(BaseModel):
    title: str
    steps: list[CustomizerStep]


class Catalog(BaseModel):
    catalog_title: str
    catalog_subtitle: str
    categories: list[CatalogCategory]
    interactive_customizer: Optional[Customizer] = Field(
        description="Only when the business really offers build-your-own steps; otherwise null"
    )


class CuratorOutput(BaseModel):
    authentic_story: Optional[StoryBlock] = Field(description="null when the source has no real story")
    comprehensive_catalog: Catalog
    data_gaps: list[str] = Field(description="Facts the page would need but the source does not contain")


# ------------------------------------------------------------- Hallmark plan
class PlannedSection(BaseModel):
    name: str
    job: str = Field(description="What this section does for a visitor")
    composition: str = Field(description="Layout and what carries it, in the theme's material")
    content: str = Field(description="Which real material it uses (photo file, reviews, catalog, hours...)")


class AuditDossier(BaseModel):
    friction_points: list[str]
    email_problem: str = Field(
        description="One plain sentence that completes 'I came across your business and noticed ...', "
        "lower-case start, about the main problem a customer hits on their current site or listing, under 25 words"
    )
    email_outreach: str
    ig_dm: str


class HallmarkPlan(BaseModel):
    theme: str = Field(description="Slug of the chosen dealt theme")
    why_theme: str
    shape: str = Field(description="The macrostructure, e.g. 'Split Studio'")
    draw_swaps: str = Field(description="Any pick from the draw you swapped and why, or 'none'")
    signature: str = Field(description="The one thing a visitor would remember, shown on the first screen")
    hero_headline: str = Field(description="Seven words or fewer")
    hero_sentence: str = Field(description="Twelve words or fewer")
    primary_action: str = Field(description="Button label naming the job's action")
    nav_action: str
    sections: list[PlannedSection] = Field(description="Six to nine sections, hero and footer included")
    material_real: str
    material_pictures: str = Field(description="Which photo goes where")
    material_absent: str
    picks_block: str = Field(description="Hallmark's Picks block in markdown")
    audit_dossier: AuditDossier


class FinishFinding(BaseModel):
    where: str
    defect: str = Field(description="The gate or plain defect")
    action: str = Field(description="What you would do")


class FinishReview(BaseModel):
    verdict: Literal["recapture", "rebuild", "fix", "ship"]
    findings: list[FinishFinding]
    idea_gap: str
    protect: str = Field(description="What must not be diluted while fixing")


# ----------------------------------------------------------------- outreach
class ProblemLine(BaseModel):
    email_problem: str = Field(description="Completes 'I came across your business and noticed ...': lower-case start, under 25 words, ends with a full stop")


class ReplyTriage(BaseModel):
    label: Literal["interested", "question", "not_interested", "other"]
    summary: str = Field(description="One short line for the owner's notification, e.g. 'asking about pricing'")
