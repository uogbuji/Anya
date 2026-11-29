'''
Model fallback chains: try each backend in an alias's chain until one answers.

config.toml can map an alias to a list of backends:

    [models.aliases]
    sturdy = ["or-deepseek-free", "or-haiku", "local-qwen"]

inference() and decide() resolve the alias to that chain and hand it to run_chain(),
which tries each backend in turn. The rules:

- Any UpstreamAPIError (HTTP error, timeout, no connection) or InferenceProtocolError
  (e.g. no valid JSON after the repair retry) moves on to the next backend.
- A backend that failed as *unavailable* (timeout, no connection, 401/402/403/404/408/429
  or 5xx) is skipped for the rest of this process, i.e. the rest of the job run, so a
  rate-limited free model doesn't make every later call wait for it to fail again.
  A 400 or 413 says this request was bad, not the backend, so it isn't remembered.
- Every link but the last runs with no SDK retries: the chain is the retry. The last
  link gets the usual retries.
- The whole chain shares one time budget (CHAIN_BUDGET), well under the executor's
  600s controller ceiling.

A chain of one backend behaves exactly as a plain backend always has: its own error
propagates unchanged, with the usual retries and per-call budget.
'''

import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

import structlog

from anya.config import BackendConfig
from anya.llm import CALL_BUDGET, InferenceProtocolError, UpstreamAPIError

logger = structlog.get_logger()

T = TypeVar('T')

CHAIN_BUDGET = 360.0  # seconds for a whole chain, across all its links
_MIN_LINK_BUDGET = 5.0  # don't start a link with less time than this left

# HTTP statuses meaning "this backend can't serve us right now", as opposed to "this
# request was malformed". None (timeout / no connection) counts as unavailable too.
_UNAVAILABLE_STATUSES = frozenset({401, 402, 403, 404, 408, 429})

# Backends that failed as unavailable in this process: name → error message.
_tripped: dict[str, str] = {}


def is_unavailable(err: Exception) -> bool:
    '''Whether an error says the backend is unavailable (vs. the request being bad).'''
    if not isinstance(err, UpstreamAPIError):
        return False
    status = err.status
    return status is None or status in _UNAVAILABLE_STATUSES or status >= 500


def tripped() -> dict[str, str]:
    '''Backends skipped for the rest of this process, with the error that tripped each.'''
    return dict(_tripped)


def reset_tripped() -> None:
    '''Forget tripped backends (for tests, or a long-lived process starting fresh work).'''
    _tripped.clear()


async def run_chain(chain: list[BackendConfig], attempt: Callable[..., Awaitable[T]], *,
                    what: str = 'inference') -> T:
    '''
    Run attempt(backend, max_retries=..., budget=...) on each backend in chain until
    one returns. Raises the sole error for a one-backend chain, otherwise an
    UpstreamAPIError listing every link's failure.
    '''
    if not chain:
        raise ValueError(f'{what}: empty backend chain')
    if len(chain) == 1:  # plain backend: exactly the pre-chain behavior (module defaults apply)
        return await attempt(chain[0], max_retries=None, budget=None)

    failures: list[str] = [f'{b.name}: skipped (failed earlier this run: {_tripped[b.name]})'
                           for b in chain if b.name in _tripped]
    usable = [b for b in chain if b.name not in _tripped]
    deadline = time.monotonic() + CHAIN_BUDGET
    last_status: int | None = None
    for i, backend in enumerate(usable):
        remaining = deadline - time.monotonic()
        if remaining < _MIN_LINK_BUDGET:
            failures.append(f'{backend.name}: skipped (chain time budget of {CHAIN_BUDGET:.0f}s used up)')
            break
        is_last = i == len(usable) - 1
        try:
            result = await attempt(backend, max_retries=None if is_last else 0,
                                   budget=min(CALL_BUDGET, remaining))
        except (UpstreamAPIError, InferenceProtocolError) as e:
            last_status = getattr(e, 'status', None)
            failures.append(f'{backend.name}: {e}')
            if is_unavailable(e):
                _tripped[backend.name] = str(e)
            logger.warning(f'{what}: backend failed; trying the next in its chain' if not is_last
                           else f'{what}: last backend in chain failed', backend=backend.name, error=str(e))
            continue
        if failures:
            logger.info(f'{what}: served by fallback backend', backend=backend.name, failed=len(failures))
        return result
    raise UpstreamAPIError(f'{what}: every backend in the chain failed — ' + '; '.join(failures),
                           status=last_status)
