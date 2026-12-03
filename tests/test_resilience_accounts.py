import asyncio

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage

from app import auth, llm
from app.llm import LLMChoice, ResilientLLM, describe_error, make_llm


# ---------------------------------------------------------------- resilient LLM
class Flaky(GenericFakeChatModel):
    fail_with: str = ""
    calls: int = 0

    def bind_tools(self, tools, **kw):
        return self

    def _generate(self, *a, **kw):
        object.__setattr__(self, "calls", self.calls + 1)
        if self.fail_with:
            raise RuntimeError(self.fail_with)
        return super()._generate(*a, **kw)


def test_falls_back_when_primary_is_overloaded():
    primary = Flaky(messages=iter([]), fail_with="503 UNAVAILABLE high demand")
    backup = Flaky(messages=iter([AIMessage("from backup")]))
    chain = ResilientLLM([("gemini:a", primary), ("groq:b", backup)]).bind_tools([])
    out = asyncio.run(chain.ainvoke([HumanMessage("hi")]))
    assert out.content == "from backup"
    assert primary.calls == 2  # retried once before falling back


def test_make_llm_builds_gemini_chain_plus_backup():
    r = make_llm(LLMChoice("gemini", "gemini-x"), "g-key", LLMChoice("groq", None), "groq-key")
    assert r.labels[0] == "gemini:gemini-x"
    assert all(f"gemini:{m}" in r.labels for m in llm.GEMINI_FALLBACK_MODELS)
    assert r.labels[-1] == f"groq:{llm.DEFAULT_MODELS['groq']}"


def test_backup_alone_is_enough():
    r = make_llm(LLMChoice("gemini", None), None, LLMChoice("openrouter", None), "or-key")
    assert r.labels == [f"openrouter:{llm.DEFAULT_MODELS['openrouter']}"]
    with pytest.raises(llm.MissingAPIKey):
        make_llm(LLMChoice("gemini", None), None)
    assert make_llm(LLMChoice("offline"), None) is None


def test_errors_are_described_for_humans():
    assert "overloaded" in describe_error(RuntimeError("503 UNAVAILABLE"))
    assert "not found" in describe_error(RuntimeError("404 NOT_FOUND models/gemini-3.7-argon"))
    assert "quota" in describe_error(RuntimeError("429 RESOURCE_EXHAUSTED"))


def test_list_models_filters_gemini(monkeypatch):
    import httpx

    payload = {"models": [
        {"name": "models/gemini-3.8-flash", "displayName": "Flash", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/text-embedding-9", "supportedGenerationMethods": ["embedContent"]},
        {"name": "models/gemini-3.8-flash-image", "supportedGenerationMethods": ["generateContent"]},
    ]}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    out = asyncio.run(llm.list_models("gemini", "k"))
    assert [m["id"] for m in out] == ["gemini-3.8-flash"]


# ---------------------------------------------------------------- auth primitives
def test_password_hash_and_vault(monkeypatch):
    h = auth.hash_password("s3cret!")
    assert auth.verify_password("s3cret!", h) and not auth.verify_password("nope", h)
    assert "s3cret" not in h
    monkeypatch.delenv("APP_SECRET", raising=False)
    with pytest.raises(auth.AuthError):
        auth.encrypt_creds({"llm_key": "x"})
    monkeypatch.setenv("APP_SECRET", "test-secret")
    blob = auth.encrypt_creds({"llm_key": "AIzaVERYSECRET1234"})
    assert b"VERYSECRET" not in blob
    assert auth.decrypt_creds(blob)["llm_key"] == "AIzaVERYSECRET1234"
    assert auth.public_view({"llm_key": "AIzaVERYSECRET1234"})["llm_key"] == "••••••1234"


# ---------------------------------------------------------------- account API
@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("ALLOW_MEMORY_ACCOUNTS", "1")
    from app.api import app
    with TestClient(app) as c:
        yield c


def test_register_login_save_and_use_credentials(client):
    r = client.post("/api/auth/register", json={"username": "guest", "password": "password"})
    assert r.status_code == 200
    assert client.post("/api/auth/register", json={"username": "GUEST", "password": "password"}).status_code == 400
    assert client.post("/api/auth/login", json={"username": "guest", "password": "wrong"}).status_code == 401
    tok = client.post("/api/auth/login", json={"username": "guest", "password": "password"}).json()["token"]
    H = {"Authorization": f"Bearer {tok}"}

    saved = client.put("/api/credentials", headers=H, json={
        "llm_key": "AIzaSAVEDKEY9999", "provider": "offline", "profile": "Name: Guest"}).json()["credentials"]
    assert saved["llm_key"] == "••••••9999" and saved["profile"] == "Name: Guest"
    me = client.get("/api/auth/me", headers=H).json()
    assert me["user"]["username"] == "guest" and "SAVEDKEY" not in str(me)

    # saved provider (offline) is used when the request doesn't name one; history is per account
    r = client.post("/api/chat", headers=H, json={"message": "news Figma", "thread_id": "a1"})
    assert r.status_code == 200 and r.json()["mode"] == "offline"
    assert [t["thread_id"] for t in client.get("/api/history/threads", headers=H).json()] == ["a1"]
    assert client.get("/api/history/threads", headers={"X-Client-Id": "someone"}).json() == []

    # "" clears a saved secret
    assert client.put("/api/credentials", headers=H, json={"llm_key": ""}).json()["credentials"]["llm_key"] is None

    client.post("/api/auth/logout", headers=H)
    assert client.get("/api/auth/me", headers=H).status_code == 401


def test_credentials_need_sign_in(client):
    assert client.put("/api/credentials", json={"llm_key": "x"}).status_code == 401
    assert client.get("/api/auth/me").status_code == 401


def test_chat_reports_all_models_failed_readably(client, monkeypatch):
    from app import api as api_mod

    async def boom(*a, **k):
        raise RuntimeError("503 UNAVAILABLE: This model is currently experiencing high demand")

    monkeypatch.setattr(api_mod.agent, "chat", boom)
    r = client.post("/api/chat", headers={"X-Client-Id": "d", "X-LLM-API-Key": "k"},
                    json={"message": "hi", "provider": "gemini"})
    assert r.status_code == 502
    d = r.json()["detail"]
    assert "overloaded" in d and "backup model" in d and "gemini:" in d
