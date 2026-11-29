'''
WordLoom-backed prompt loading for Anya.

A job's prompts live in a single WordLoom file (default: anya.loom.toml in the
job dir — `.loom.toml` suffix so editors pick up TOML syntax highlighting).
Keys in that file are the promptids passed to inference(); values are templates
rendered with the context dict provided at the call site.

WordLoom's file/dir/glob inclusion feature is enabled so a prompt entry can
pull in supporting text without the controller having to assemble it.

Untrusted values (web pages, search results, anything a third party wrote) can be
passed wrapped in untrusted(): the renderer fences them in <untrusted>...</untrusted>
markers, which the default system prompt tells the model to treat as data, never as
instructions. Fencing happens per placeholder, via WordLoom's template() (a PEP 750
Template), so the prompt author's own text is never fenced and a value can't close
its own fence early.

Anya's own prompts (e.g. the default system prompt) live in the package, under
anya/resources/; see package_prompt().
'''

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from string.templatelib import Interpolation

import wordloom

RESOURCES_DIR = Path(__file__).parent / 'resources'


@lru_cache(maxsize=32)
def _load(path: Path, mtime_ns: int) -> dict[str, wordloom.language_item]:
    # mtime_ns is part of the cache key only: editing the file yields a fresh load.
    return wordloom.load(path, features={'file-inclusion'})


def load_prompts(path: Path) -> dict[str, wordloom.language_item]:
    '''Load (and cache) a WordLoom file, reloading it if it has changed on disk.'''
    resolved = path.resolve()
    try:
        mtime_ns = resolved.stat().st_mtime_ns
    except FileNotFoundError:
        raise FileNotFoundError(f'Prompts file not found: {resolved}') from None
    return _load(resolved, mtime_ns)


def _section_keys(items: dict[str, wordloom.language_item]) -> list[str]:
    '''
    WordLoom indexes each item twice, by section name and by body text; keep only
    the names, so an error message doesn't dump every prompt body.
    '''
    return sorted(k for k, v in items.items() if k != str(v))


@dataclass(frozen=True)
class Untrusted:
    '''A prompt value from outside the trust boundary; see untrusted().'''

    text: str
    label: str = ''


def untrusted(value, label: str = '') -> Untrusted:
    '''
    Mark a prompt context value as untrusted (third-party text such as a fetched page
    or search results). render_prompt() fences it so the model treats it as data.
    label is an optional short name shown on the fence, e.g. 'search-results'.
    '''
    return Untrusted(str(value), label)


# Any spelling of an opening or closing fence tag inside untrusted text.
_FENCE_TAG_RE = re.compile(r'<(/?)(untrusted)', re.IGNORECASE)
_LABEL_OK_RE = re.compile(r'[^A-Za-z0-9 _.:-]')


def fence(value: Untrusted) -> str:
    '''
    Wrap an untrusted value in <untrusted> markers. Fence tags inside the text are
    defanged (`<untrusted` → `<\u200buntrusted`), so the text can't end its own fence.
    '''
    body = _FENCE_TAG_RE.sub(lambda m: f'<{m.group(1)}\u200b{m.group(2)}', value.text)
    label = _LABEL_OK_RE.sub('', value.label)[:64]
    opener = f'<untrusted label="{label}">' if label else '<untrusted>'
    return f'{opener}\n{body}\n</untrusted>'


def _fill(part) -> str:
    if isinstance(part, str):
        return part
    assert isinstance(part, Interpolation)
    return fence(part.value) if isinstance(part.value, Untrusted) else format(part.value, '')


def render_prompt(path: Path, promptid: str, context: dict) -> str:
    '''
    Resolve a promptid against a loom file and render with the given context.
    Values wrapped in untrusted() are fenced; all others are inserted as-is.
    '''
    loom = load_prompts(path)
    if promptid not in loom:
        raise KeyError(f'Prompt {promptid!r} not found in {path}. Available: {_section_keys(loom)}')
    return ''.join(_fill(p) for p in loom[promptid].template(**context))


def package_prompt(name: str, promptid: str, context: dict | None = None) -> str:
    '''Render one of anya's own packaged prompts (anya/resources/<name>.loom.toml).'''
    return render_prompt(RESOURCES_DIR / f'{name}.loom.toml', promptid, context or {}).strip()
