"""Profile-scoped, instruction-only skill discovery, selection and measurement."""

import json
import re
from dataclasses import dataclass

from pydantic import BaseModel

from . import reliability
from .config import Name, Settings
from .domain import JobRequest, Purpose, RelayError, SkillDigest, SkillVariant
from .skill_files import Skill
from .store import Store


class SkillInfo(BaseModel):
    name: Name
    description: str
    license: str | None = None
    attribution: str | None = None
    version: SkillDigest
    full_tokens_estimate: int
    compact_tokens_estimate: int
    preset: bool
    endpoints: list[Name]


def render(item: Skill, variant: SkillVariant) -> str:
    content = item.compact if variant == "compact" else item.full
    return f"\n\nReview procedure ({item.name})\n{content}"


def catalog(settings: Settings, workspace: str, profile: str) -> list[SkillInfo]:
    ws = settings.workspaces.get(workspace)
    if not ws or profile not in ws.profiles:
        raise RelayError("profile unavailable for this workspace")
    preset = settings.profiles[profile].preset_skill
    return [
        SkillInfo(
            name=name,
            description=item.description,
            license=item.license,
            attribution=item.attribution,
            version=item.version,
            full_tokens_estimate=reliability.estimate(render(item, "full")),
            compact_tokens_estimate=reliability.estimate(render(item, "compact")),
            preset=name == preset,
            endpoints=ws.skill_endpoints or ws.endpoints,
        )
        for name in ws.skills.get(profile, [])
        for item in [settings.skill(name)]
    ]


def relevance(item: SkillInfo, task: str) -> int:
    """Rank public metadata locally. No inference, logging, lookup or automatic selection."""

    def words(value):
        return set(re.findall(r"\w{3,}", value.casefold().replace("_", " "))) - {
            "the",
            "and",
            "for",
            "this",
            "that",
            "with",
            "from",
            "use",
            "when",
            "are",
            "you",
            "review",
            "verify",
            "check",
            "task",
            "work",
        }

    terms = words(task)

    return 2 * len(terms & words(item.name)) + len(terms & words(item.description))


def recommend(items: list[SkillInfo], task: str) -> list[SkillInfo]:
    def score(item):
        return relevance(item, task)

    preset = [item for item in items if item.preset]
    return preset or sorted((i for i in items if score(i)), key=score, reverse=True)[:3]


@dataclass(frozen=True)
class Selection:
    prompt: str
    versions: dict[str, str]
    variant: SkillVariant | None


def resolve(settings: Settings, request: JobRequest, *, compact: bool = False) -> Selection:
    a = request.assignment
    if not a:
        return Selection("", {}, None)
    ws = settings.workspaces.get(request.workspace)
    if not ws or a.profile not in ws.profiles:
        raise RelayError("profile unavailable for this workspace")
    preset = settings.profiles[a.profile].preset_skill
    names = a.skills or ([preset] if preset else [])
    if (
        len(names) != len(set(names))
        or set(names) - set(ws.skills.get(a.profile, ()))
        or (preset and names != [preset])
        or (a.skill_variant and not names)
    ):
        raise RelayError("skill selection unavailable for this profile")
    versions = {name: settings.skill(name).version for name in names}
    if a.skill_versions and a.skill_versions != versions:
        raise RelayError("skill versions changed or incomplete; refresh skill details")
    variant = a.skill_variant or ("compact" if compact else "full")
    prompt = "".join(render(settings.skill(name), variant) for name in names)
    return Selection(prompt, dict(sorted(versions.items())), variant if names else None)


class Performance(BaseModel):
    endpoint: str
    model: str
    mode: str
    skill_versions: dict[str, str]
    variant: SkillVariant | None
    samples: int
    succeeded: int
    failed: int
    average_skill_tokens_estimate: float
    average_runtime_s: float


def performance(
    store: Store,
    workspace: str,
    profile: str,
    days: int,
    purpose: Purpose,
    *,
    owner: str | None,
    operator: bool,
    allowed: set[str],
) -> list[Performance]:
    # Each bundle is one cohort. Never credit the same result to several skills.
    scope = "" if operator else " AND owner IS NOT DISTINCT FROM ?"
    with store.connect() as conn:
        end = store.database_now(conn)
        rows = conn.execute(
            """SELECT endpoint, model, mode,
               json_extract(routing, '$.skill_versions'),
               json_extract(routing, '$.skill_variant'), COUNT(*),
               SUM(CASE WHEN status='succeeded' THEN 1 ELSE 0 END),
               AVG(COALESCE(CAST(json_extract(routing, '$.skill_input_tokens_estimate')
                   AS INTEGER),0)),
               AVG(finished_at-started_at)
               FROM jobs WHERE workspace=? AND submitted_at BETWEEN ? AND ?
               AND status IN ('succeeded','failed') AND routing IS NOT NULL
               AND endpoint IS NOT NULL AND model IS NOT NULL
               AND json_extract(request, '$.assignment.profile')=?
               AND json_extract(request, '$.purpose')=?
               AND json_extract(request, '$.evaluation') IS NULL"""
            + scope
            + " GROUP BY 1,2,3,4,5 ORDER BY COUNT(*) DESC, 1,2,3,4,5 LIMIT 100",
            (workspace, end - days * 86400, end, profile, purpose, *(() if operator else (owner,))),
        ).fetchall()
    result = []
    for endpoint, model, mode, raw, variant, total, ok, tokens, seconds in rows:
        versions = json.loads(raw) if raw else {}
        if set(versions) <= allowed:
            result.append(
                Performance(
                    endpoint=endpoint,
                    model=model,
                    mode=mode,
                    skill_versions=versions,
                    variant=variant,
                    samples=total,
                    succeeded=ok,
                    failed=total - ok,
                    average_skill_tokens_estimate=round(tokens, 2),
                    average_runtime_s=round(seconds, 2),
                )
            )
    return result
