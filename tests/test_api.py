from fastapi.testclient import TestClient

from app.api import app

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
c = TestClient(app)
c.__enter__()  # run the lifespan: opens the (in-memory) history store
H = {"X-Client-Id": "test-device"}


def test_health_config_and_static():
    assert c.get("/api/health").json() == {"ok": True}
    cfg = c.get("/api/config").json()
    assert cfg["default_models"]["gemini"] and cfg["server_browser_key"] is False
    assert "Brand Pulse" in c.get("/").text


def test_browser_endpoints_require_a_client_key():
    r = c.post("/api/browser/start")
    assert r.status_code == 400 and "Browserbase" in r.json()["detail"]


def test_chat_needs_llm_key_for_gemini_but_offline_works():
    r = c.post("/api/chat", json={"message": "hi", "provider": "gemini"})
    assert r.status_code == 400
    assert c.post("/api/chat", json={"message": "hi", "provider": "offline"}).status_code == 400  # no workspace
    r = c.post("/api/chat", headers=H, json={"message": "hi", "provider": "offline"})
    assert r.status_code == 200 and r.json()["mode"] == "offline"


def test_data_check_and_apply_roundtrip():
    csv = (ROOT / "data/samples/leads_messy.csv").read_bytes()
    r = c.post("/api/data/check", files={"file": ("leads.csv", csv, "text/csv")}, data={"default_country_code": "971"})
    body = r.json()
    assert r.status_code == 200 and body["rows"] == 7 and body["issue_count"] > 10
    ids = [i["id"] for i in body["issues"] if i["kind"] == "invalid_email" and i["fixable"]]
    out = c.post("/api/data/apply", json={"token": body["token"], "accepted": ids}).text
    assert "james.cole@gmail.com" in out and "gmial" not in out
    assert c.post("/api/data/apply", json={"token": "nope", "accepted": []}).status_code == 404


def test_posts_queue_and_approval_requires_browser_key():
    p = c.post("/api/posts", headers=H, json={"platform": "linkedin", "text": "Hello"}).json()
    assert any(x["id"] == p["id"] for x in c.get("/api/posts", headers=H).json())
    assert c.get("/api/posts", headers={"X-Client-Id": "someone-else"}).json() == []
    r = c.post(f"/api/posts/{p['id']}/approve", headers=H, json={})
    assert r.status_code == 400  # no Browserbase key -> nothing opened
    assert c.post(f"/api/posts/{p['id']}/reject", headers=H).json()["status"] == "rejected"
    assert c.post(f"/api/posts/{p['id']}/approve", headers=H, json={}).status_code == 409


def test_files_upload_list_delete_scoped():
    r = c.post("/api/files", headers=H, files={"file": ("cv.txt", b"Jane Doe, engineer", "text/plain")})
    assert r.status_code == 200
    assert [f["name"] for f in c.get("/api/files", headers=H).json()] == ["cv.txt"]
    assert c.get("/api/files", headers={"X-Client-Id": "other"}).json() == []
    assert c.delete("/api/files/cv.txt", headers=H).json() == {"deleted": True}


def test_keys_are_never_stored():
    import json
    from app import api as api_mod

    h = {"X-BB-API-Key": "bb_live_SECRET123", "X-LLM-API-Key": "AIzaSECRET456"}
    c.post("/api/posts", headers=h, json={"platform": "x", "text": "hi"})
    c.post("/api/chat", headers=h, json={"message": "hello", "provider": "offline"})
    st = api_mod.pool.store
    dump = json.dumps([st.contexts, st.messages, st.reports, st.posts], default=str)
    assert "SECRET123" not in dump and "SECRET456" not in dump


def test_chat_history_is_saved_and_listed():
    c.post("/api/chat", headers=H, json={"message": "open example.org please", "provider": "offline", "thread_id": "h1"})
    threads = c.get("/api/history/threads", headers=H).json()
    t = next(t for t in threads if t["thread_id"] == "h1")
    assert t["messages"] == 2 and t["title"].startswith("open example.org")
    msgs = c.get("/api/history/threads/h1", headers=H).json()
    assert [m["role"] for m in msgs] == ["user", "agent"]
    assert c.get("/api/history/threads", headers={"X-Client-Id": "other"}).json() == []
    assert c.delete("/api/history/threads/h1", headers=H).json()["deleted"] == 2
    assert c.get("/api/history/threads/h1", headers=H).json() == []


def test_history_workspace_matches_chat_even_with_server_browser_key(monkeypatch):
    monkeypatch.setenv("BROWSERBASE_API_KEY", "bb_server_fallback")
    h = {"X-Client-Id": "phone-42"}
    c.post("/api/chat", headers=h, json={"message": "news Figma", "provider": "offline", "thread_id": "w1"})
    assert any(t["thread_id"] == "w1" for t in c.get("/api/history/threads", headers=h).json())
