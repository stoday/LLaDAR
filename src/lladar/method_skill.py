"""Shared local-skill boundary for run, evaluation, and reporting methods."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from .exceptions import LladarError, ProviderError
from .model_profiles import resolve_model_profile
from .language import language_prompt
from .live_status import status_activity


SkillAgentFactory = Callable[..., Any]


@status_activity("Loading workflow skill")
def resolve_skill(skill: str | Path | None, builtin: Path) -> Path:
    """Return one validated local skill directory, never a prompt fallback."""
    path = Path(skill) if skill is not None else builtin
    path = path.resolve()
    if not (path / "SKILL.md").is_file():
        raise FileNotFoundError(f"skill is missing SKILL.md: {path}")
    from akasha.agent.skills.loader import load_skill_directory
    selected = load_skill_directory(path)
    if not selected.instructions.strip():
        raise ValueError("SKILL.md must contain method instructions")
    return path


def _invoke_skill(
    *,
    skill: Path,
    tools: dict[str, Callable[..., Any]],
    request: dict[str, Any],
    model: str,
    env_file: str | Path,
    system_prompt: str,
    agent_factory: SkillAgentFactory | None = None,
    max_input_tokens: int | None = None,
    max_output_tokens: int | None = None,
    temperature: float | None = None,
    debug: bool = False,
    verbose: bool | None = None,
    host_scoped: bool = False,
    batch_complete: Callable[[], bool] | None = None,
    model_timeout: float | None = None,
    model_events: str | Path | None = None,
    model_round_limit: int | None = None,
) -> dict[str, Any]:
    """Run a local skill or host-scoped method and require its recorded evidence."""
    runtime_options = {}
    if agent_factory is None:
        from .skill_agent import AkashaSkillAgent
        agent_factory = AkashaSkillAgent
        if host_scoped:
            runtime_options.update(host_scoped=True, batch_complete=batch_complete)
        if model_timeout is not None and model_events is not None:
            runtime_options.update(model_timeout=model_timeout, model_events=model_events,
                                   model_stage=request.get("stage", "evaluation"))
        if model_round_limit is not None:
            runtime_options["round_limit"] = model_round_limit
    profile = resolve_model_profile(model, max_input_tokens=max_input_tokens,
                                    max_output_tokens=max_output_tokens)
    agent = agent_factory(
        skills=[str(skill)], tools=tools, model=model, env_file=str(env_file),
        system_prompt=language_prompt(system_prompt), max_input_tokens=profile.max_input_tokens,
        max_output_tokens=profile.max_output_tokens,
        **({"temperature": temperature} if temperature is not None else {}),
        **runtime_options,
        **({"verbose": verbose} if verbose is not None else {"verbose": True} if debug else {}),
    )
    evidence = agent(request)
    if not isinstance(evidence, dict) or skill.name not in evidence.get("loaded_skills", []):
        raise LladarError("agent did not load the selected skill")
    files = evidence.get("skill_files", {})
    if not isinstance(files, dict) or "SKILL.md" not in files:
        raise LladarError("skill execution did not provide SKILL.md evidence")
    return evidence


@status_activity("Running workflow model and tools")
def invoke_skill(**options) -> dict[str, Any]:
    """Bound provider retries without retrying target-Agent requests."""
    attempts = options.pop("provider_attempts", 3)
    if type(attempts) is not int or not 1 <= attempts <= 3:
        raise ValueError("provider_attempts must be 1..3")
    for attempt in range(1, attempts + 1):
        try:
            return _invoke_skill(**options)
        except ProviderError:
            if attempt == attempts:
                raise
