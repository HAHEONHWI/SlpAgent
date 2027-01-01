"""Daily LLM call and token budgets, stored per account and per organization.

Limits come from environment variables. 0 means that particular limit is not enforced.
Usage is kept in the organization-scoped `llm_usage` collection so Cloud Run instances share one ledger.
The day boundary is Korea Standard Time.
"""
from datetime import datetime, timedelta, timezone
from fastapi import HTTPException
from ..config import get_settings
from ..repo.base import NotFound

KST = timezone(timedelta(hours=9))
ACCOUNT_LIMIT = "오늘 이 계정의 AI 사용 한도에 도달했습니다. 내일 다시 시도해 주세요."
ORG_LIMIT = "오늘 이 기관의 AI 사용 한도에 도달했습니다. 내일 다시 시도해 주세요."


def _now() -> datetime:
    return datetime.now(KST)


def _day(now: datetime | None = None) -> str:
    return (now or _now()).strftime("%Y%m%d")


def _get(repo, org_id: str, doc_id: str) -> dict:
    try:
        return repo.get("llm_usage", org_id, doc_id)
    except NotFound:
        return {}


def _add(repo, org_id: str, doc_id: str, **inc) -> dict:
    cur = _get(repo, org_id, doc_id)
    data = {k: int(cur.get(k, 0)) + int(v) for k, v in inc.items()}
    data["day"] = doc_id.split("-", 1)[0]
    if cur:
        return repo.update("llm_usage", org_id, doc_id, data)
    return repo.create("llm_usage", org_id, data, doc_id=doc_id)


def _account_id(day: str, uid: str) -> str:
    return f"{day}-account-{uid}"


def _org_id(day: str) -> str:
    return f"{day}-org"


def check(repo, org_id: str, uid: str, *, calls: int = 1, now: datetime | None = None) -> None:
    """Reject the next model call when the account or organization is already at its daily cap."""
    settings = get_settings()
    day = _day(now)
    account = _get(repo, org_id, _account_id(day, uid))
    org = _get(repo, org_id, _org_id(day))
    if settings.llm_calls_per_account_per_day and int(account.get("calls", 0)) + calls > settings.llm_calls_per_account_per_day:
        raise HTTPException(429, ACCOUNT_LIMIT)
    if settings.llm_tokens_per_account_per_day and int(account.get("tokens", 0)) >= settings.llm_tokens_per_account_per_day:
        raise HTTPException(429, ACCOUNT_LIMIT)
    if settings.llm_calls_per_org_per_day and int(org.get("calls", 0)) + calls > settings.llm_calls_per_org_per_day:
        raise HTTPException(429, ORG_LIMIT)
    if settings.llm_tokens_per_org_per_day and int(org.get("tokens", 0)) >= settings.llm_tokens_per_org_per_day:
        raise HTTPException(429, ORG_LIMIT)


def record(repo, org_id: str, uid: str, *, calls: int = 0, tokens: int = 0, now: datetime | None = None) -> None:
    day = _day(now)
    if calls or tokens:
        _add(repo, org_id, _account_id(day, uid), calls=calls, tokens=tokens)
        _add(repo, org_id, _org_id(day), calls=calls, tokens=tokens)


def usage_tokens(response) -> int:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0
    total = getattr(usage, "total_tokens", None)
    if total is not None:
        return int(total)
    return int(getattr(usage, "input_tokens", 0) or 0) + int(getattr(usage, "output_tokens", 0) or 0)


class _Budget:
    def __init__(self, repo, org_id: str, uid: str):
        self.repo, self.org_id, self.uid = repo, org_id, uid

    def before(self) -> None:
        check(self.repo, self.org_id, self.uid, calls=1)

    def after(self, response) -> None:
        record(self.repo, self.org_id, self.uid, calls=1, tokens=usage_tokens(response))


class _Responses:
    def __init__(self, inner, budget: _Budget):
        self._inner, self._budget = inner, budget

    def create(self, **kwargs):
        self._budget.before()
        response = self._inner.create(**kwargs)
        self._budget.after(response)
        return response

    def parse(self, **kwargs):
        self._budget.before()
        response = self._inner.parse(**kwargs)
        self._budget.after(response)
        return response

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _Embeddings:
    def __init__(self, inner, budget: _Budget):
        self._inner, self._budget = inner, budget

    def create(self, **kwargs):
        self._budget.before()
        response = self._inner.create(**kwargs)
        self._budget.after(response)
        return response

    def __getattr__(self, name):
        return getattr(self._inner, name)


class BudgetedClient:
    """Count every Responses or Embeddings call against the account and organization daily caps."""

    def __init__(self, inner, repo, org_id: str, uid: str):
        self._inner = inner
        budget = _Budget(repo, org_id, uid)
        self.responses = _Responses(inner.responses, budget) if hasattr(inner, "responses") else None
        self.embeddings = _Embeddings(inner.embeddings, budget) if hasattr(inner, "embeddings") else None

    def __getattr__(self, name):
        return getattr(self._inner, name)


def with_llm_budget(client, repo, org_id: str, uid: str):
    if client is None or isinstance(client, BudgetedClient):
        return client
    return BudgetedClient(client, repo, org_id, uid)
