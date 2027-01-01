from types import SimpleNamespace as NS
from app.main import app
from app.routers.chat import get_client
from tests.conftest import H
from tests.test_ai import FakeClient


def _limits(monkeypatch, **kw):
    base = dict(llm_calls_per_account_per_day=200, llm_calls_per_org_per_day=2000,
                llm_tokens_per_account_per_day=0, llm_tokens_per_org_per_day=0)
    monkeypatch.setattr("app.services.llm_budget.get_settings", lambda: NS(**{**base, **kw}))


def test_account_daily_llm_call_cap_returns_clear_error(client, child, monkeypatch):
    _limits(monkeypatch, llm_calls_per_account_per_day=1)
    app.dependency_overrides[get_client] = lambda: FakeClient([])
    first = client.post("/ai/dialogue", headers=H(), json={"message": "안녕", "mode": "knowledge"})
    assert first.status_code == 200
    blocked = client.post("/ai/dialogue", headers=H(), json={"message": "다시", "mode": "knowledge"})
    assert blocked.status_code == 429
    assert "이 계정" in blocked.json()["detail"]
    other = client.post("/ai/dialogue", headers=H(uid="u2"), json={"message": "다른 계정", "mode": "knowledge"})
    assert other.status_code == 200  # a different account keeps its own daily budget


def test_org_daily_llm_call_cap_is_shared(client, repo, child, monkeypatch):
    _limits(monkeypatch, llm_calls_per_account_per_day=50, llm_calls_per_org_per_day=1)
    repo.create("users", "orgA", {"uid": "u2", "email": "u2@example.com", "name": "다른치료사", "role": "therapist"}, doc_id="u2")
    app.dependency_overrides[get_client] = lambda: FakeClient([])
    assert client.post("/ai/dialogue", headers=H(), json={"message": "첫 호출", "mode": "knowledge"}).status_code == 200
    blocked = client.post("/ai/dialogue", headers=H(uid="u2"), json={"message": "기관 한도", "mode": "knowledge"})
    assert blocked.status_code == 429
    assert "이 기관" in blocked.json()["detail"]


def test_token_budget_blocks_the_next_call(client, child, monkeypatch):
    _limits(monkeypatch, llm_tokens_per_account_per_day=10)

    class TokenClient(FakeClient):
        def create(self, **kw):
            resp = super().create(**kw)
            resp.usage = NS(total_tokens=10)
            return resp

    app.dependency_overrides[get_client] = lambda: TokenClient([])
    assert client.post("/ai/dialogue", headers=H(), json={"message": "토큰", "mode": "knowledge"}).status_code == 200
    blocked = client.post("/ai/dialogue", headers=H(), json={"message": "다음", "mode": "knowledge"})
    assert blocked.status_code == 429
    assert "이 계정" in blocked.json()["detail"]
