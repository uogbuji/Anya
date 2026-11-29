'''
The inference() library call: the one entry point controllers use to ask an
LLM something. Text-in / text-or-JSON-out, no tool calls.

A controller process picks up its prompts file and config from env vars that
the executor sets before spawning it:

- ANYA_PROMPTS_FILE: path to the WordLoom prompts file
- ANYA_CONFIG_FILE: path to the Anya config.toml (optional)
- ANYA_JOB_ID, ANYA_JOB_PATH: informational, also passed through

A model alias may name a fallback chain (a list of backends in config.toml); see
anya.cascade. Pass third-party text wrapped in untrusted() to have it fenced.

Usage from a controller:

    from anya import inference

    text = await inference('summarize-page', context={'page': page_markdown})
    is_match = await inference(
        'significant-update-filter',
        context={'new_content': site.markdown},
        model='cheapest',
        response_schema={'type': 'object', 'properties': {'significant': {'type': 'boolean'}}},
    )
'''

import os
from datetime import date
from pathlib import Path
from typing import Any

from anya.cascade import run_chain
from anya.config import AnyaConfig, BackendConfig, get_config
from anya.llm import InferenceProtocolError, UpstreamAPIError, _check_kwargs, complete
from anya.prompts import package_prompt, render_prompt, untrusted


def default_system_prompt() -> str:
    '''The packaged default system prompt (anya/resources/inference.loom.toml).'''
    return package_prompt('inference', 'inference-sysprompt')


def _augment_system_prompt(sys_prompt: str, now: date) -> str:
    '''
    Append the current date to the system prompt. Inference providers don't set
    it and the model's training prior guesses an earlier year, so any prompt that
    reasons about time (deadlines, "recent", relative dates) goes wrong without it.
    Making it ambient here means no job has to plumb the date into its prompts.
    '''
    return f'{sys_prompt}\nThe current date is {now.isoformat()}.'


def _get_config() -> AnyaConfig:
    '''Process-wide Anya config (delegates to the shared, cached accessor).'''
    return get_config()


def _prompts_path() -> Path:
    '''Resolve the prompts file path from env, falling back to <job>/anya.loom.toml.'''
    explicit = os.environ.get('ANYA_PROMPTS_FILE')
    if explicit:
        return Path(explicit)
    job_path = Path(os.environ.get('ANYA_JOB_PATH', '.'))
    return job_path / 'anya.loom.toml'


async def inference(
    promptid: str,
    context: dict[str, Any] | None = None,
    *,
    model: str | None = None,
    system: str | None = None,
    response_schema: dict | None = None,
    max_tokens: int = 4096,
    temperature: float | None = None,
    now: date | None = None,
    **extra: Any,
) -> str | dict:
    '''
    Run a single inference call.

    - promptid: WordLoom key in the job's prompts file
    - context:  template params for the prompt; consumed by str.format
    - model:    alias or backend name (resolved via config.toml). Optional;
                falls back to the config's [models] default, then to a backend
                named "default". An alias naming a list is a fallback chain;
                decision backends (api = "decisions") in it are skipped.
    - system:   override the default safety/system prompt (packaged in
                anya/resources/inference.loom.toml)
    - response_schema: when given, the call returns a parsed JSON dict
    - now:      override "today" (defaults to date.today()); the current date is
                appended to the system prompt so prompts can reason about time.
                Pass a fixed date for deterministic tests/replay.
    - extra:    forbidden tool-call kwargs raise InferenceProtocolError;
                anything else is currently ignored
    '''
    _check_kwargs(extra)  # before the chain, so a refused kwarg never looks like a backend failure
    context = context or {}
    cfg = _get_config()
    chain: list[BackendConfig] = [b for b in cfg.resolve_chain(model) if getattr(b, 'api', 'chat') == 'chat']
    if not chain:
        raise ValueError(f'Model selector {model!r} names only decision backends; use anya.decide for those')

    user = render_prompt(_prompts_path(), promptid, context)
    base_system = system if system is not None else default_system_prompt()
    sys_prompt = _augment_system_prompt(base_system, now or date.today())

    async def attempt(backend: BackendConfig, *, max_retries: int | None, budget: float | None) -> str | dict:
        return await complete(
            backend,
            sys_prompt,
            user,
            response_schema=response_schema,
            max_tokens=max_tokens,
            temperature=temperature,
            max_retries=max_retries,
            budget=budget,
            **extra,
        )

    return await run_chain(chain, attempt, what=f'inference({promptid!r})')


__all__ = ['inference', 'untrusted', 'InferenceProtocolError', 'UpstreamAPIError']
