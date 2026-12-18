"""Extra Module 8 tests (the original tests/test_api.py is untouched). All offline: in-memory DB, fake providers."""
import jwt  # to forge tokens for the negative tests
import pytest
from fastapi.testclient import TestClient

from aiapi.config import Settings
from aiapi.main import create_app
from aiapi.routers.deps import get_provider
from aiapi.providers import MockProvider

READER = {"X-API-Key": "demo-key-123"}  # reader credentials
EDITOR = {"X-API-Key": "demo-key-456"}  # editor credentials
ADMIN = {"X-API-Key": "demo-key-789"}  # admin credentials


def make_settings(tmp_path, **extra) -> Settings:
    """Fast settings: in-memory database, temp uploads, short provider timeout."""
    base = dict(database_url="sqlite://", upload_dir=tmp_path / "uploads", report_delay_seconds=0.0,
                provider_timeout_seconds=0.2, provider_retries=3)  # 3 attempts so retries are visible
    base.update(extra)  # tests can override anything
    return Settings(**base)


@pytest.fixture()
def client(tmp_path):
    """Fresh app + database for each test."""
    with TestClient(create_app(make_settings(tmp_path))) as c:
        yield c


class FlakyProvider:
    """Times out on the first `fail_times` calls, then answers: proves that retries work."""

    name = "flaky"

    def __init__(self, fail_times):
        self.calls, self.fail_times = 0, fail_times  # call counter

    def complete(self, question, passages):
        import time
        self.calls += 1  # count every attempt
        if self.calls <= self.fail_times:
            time.sleep(0.5)  # longer than the 0.2s timeout
        return "recovered answer"


class CountingBroken:
    """Always crashes; counts calls so we can prove a crash is NOT retried."""

    name = "broken"

    def __init__(self):
        self.calls = 0

    def complete(self, question, passages):
        self.calls += 1
        raise RuntimeError("db password is hunter2")  # must never reach the client


# ---------- provider reliability ----------
def test_retry_then_success(client):
    fake = FlakyProvider(fail_times=2)  # attempts 1 and 2 time out, attempt 3 works
    client.app.dependency_overrides[get_provider] = lambda: fake
    r = client.post("/v1/questions", json={"text": "leave policy"}, headers=READER)
    assert r.status_code == 201 and r.json()["answer"] == "recovered answer"
    assert fake.calls == 3  # proves retries happened


def test_all_attempts_time_out(client):
    fake = FlakyProvider(fail_times=99)
    client.app.dependency_overrides[get_provider] = lambda: fake
    r = client.post("/v1/questions", json={"text": "leave policy"}, headers=READER)
    assert r.status_code == 504 and fake.calls == 3  # gave up after exactly provider_retries attempts


def test_crash_is_not_retried_and_leaks_nothing(client):
    fake = CountingBroken()
    client.app.dependency_overrides[get_provider] = lambda: fake
    r = client.post("/v1/questions", json={"text": "leave policy"}, headers=READER)
    assert r.status_code == 502 and fake.calls == 1  # failed fast
    assert "hunter2" not in r.text and "RuntimeError" not in r.text


def test_stream_provider_failure_is_clean(client):
    client.app.dependency_overrides[get_provider] = lambda: CountingBroken()
    r = client.post("/v1/ask/stream", json={"text": "leave policy"}, headers=READER)
    assert r.status_code == 502 and "hunter2" not in r.text


# ---------- auth ----------
def test_token_signed_with_wrong_secret_is_rejected(client):
    forged = jwt.encode({"sub": "demo-admin", "role": "admin"}, "not-the-real-secret-0123456789abcdef", algorithm="HS256")
    r = client.get("/v1/documents", headers={"Authorization": f"Bearer {forged}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "BAD_TOKEN"


def test_unsigned_token_is_rejected(client):
    none_token = jwt.encode({"sub": "demo-admin", "role": "admin"}, key=None, algorithm="none")  # alg=none attack
    r = client.get("/v1/documents", headers={"Authorization": f"Bearer {none_token}"})
    assert r.status_code == 401


def test_jwt_carries_role(client):
    token = client.post("/v1/auth/token", headers=ADMIN).json()["access_token"]
    me = client.get("/v1/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert me == {"name": "demo-admin", "role": "admin"}


def test_me_with_api_key(client):
    assert client.get("/v1/me", headers=READER).json() == {"name": "demo-reader", "role": "reader"}


# ---------- authorization ----------
def test_editor_cannot_cleanup_or_delete(client):
    assert client.post("/v1/admin/cleanup", headers=EDITOR).status_code == 403
    assert client.delete("/v1/questions/1", headers=EDITOR).status_code == 403


def test_reader_can_read_jobs_but_not_start(client):
    job_id = client.post("/v1/reports", json={"topic": "leave policy"}, headers=EDITOR).json()["id"]
    assert client.get(f"/v1/jobs/{job_id}", headers=READER).status_code == 200
    assert client.post("/v1/reports", json={"topic": "leave policy"}, headers=READER).status_code == 403


def test_admin_cleanup_removes_finished_jobs(client):
    job_id = client.post("/v1/reports", json={"topic": "leave policy"}, headers=EDITOR).json()["id"]
    assert client.post("/v1/admin/cleanup", headers=ADMIN).json() == {"deleted_jobs": 1}
    assert client.get(f"/v1/jobs/{job_id}", headers=READER).status_code == 404


# ---------- rate limiting ----------
def test_rate_limit_has_retry_after_and_standard_error(tmp_path):
    with TestClient(create_app(make_settings(tmp_path, rate_limit_per_minute=2))) as c:
        for _ in range(2):
            assert c.get("/v1/questions", headers=READER).status_code == 200
        r = c.get("/v1/questions", headers=READER)
        assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"
        assert int(r.headers["Retry-After"]) >= 1 and r.json()["error"]["request_id"]


def test_rate_limit_is_per_caller(tmp_path):
    with TestClient(create_app(make_settings(tmp_path, rate_limit_per_minute=1))) as c:
        assert c.get("/v1/questions", headers=READER).status_code == 200
        assert c.get("/v1/questions", headers=READER).status_code == 429  # reader is out
        assert c.get("/v1/questions", headers=EDITOR).status_code == 200  # editor has own allowance


def test_rate_limit_window_slides(monkeypatch):
    from aiapi import security
    from aiapi.errors import AppError
    now = [1000.0]
    monkeypatch.setattr(security.time, "time", lambda: now[0])  # fake clock
    lim = security.RateLimiter(limit=2, window_seconds=60)
    lim.check("a"); lim.check("a")  # allowance used up
    with pytest.raises(AppError):
        lim.check("a")
    now[0] += 61  # a minute later the window has slid past the old calls
    lim.check("a")  # allowed again


# ---------- uploads ----------
def test_upload_is_stored_under_random_name_inside_upload_dir(tmp_path):
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as c:
        r = c.post("/v1/documents", files={"file": ("../../etc/passwd.md", b"# hi\nhello", "text/markdown")}, headers=EDITOR)
        assert r.status_code == 201 and r.json()["original_name"] == "passwd.md"
    saved = list(settings.upload_dir.iterdir())
    assert len(saved) == 1 and saved[0].name != "passwd.md" and saved[0].suffix == ".md"  # random name, safe place
    assert not (tmp_path / "etc").exists()  # nothing escaped


def test_windows_path_is_stripped(client):
    r = client.post("/v1/documents", files={"file": ("C:\\Users\\x\\notes.txt", b"hello", "text/plain")}, headers=EDITOR)
    assert r.status_code == 201 and r.json()["original_name"] == "notes.txt"


def test_double_extension_and_no_extension_rejected(client):
    for name in ("shell.md.exe", "README", ".md"):
        r = client.post("/v1/documents", files={"file": (name, b"hello", "text/plain")}, headers=EDITOR)
        assert r.status_code in (415, 422), name


def test_binary_content_with_txt_extension_rejected(client):
    r = client.post("/v1/documents", files={"file": ("fake.txt", b"\xff\xfe\x00\x01", "text/plain")}, headers=EDITOR)
    assert r.status_code == 422 and r.json()["error"]["code"] == "NOT_TEXT"


def test_overlong_filename_rejected(client):
    r = client.post("/v1/documents", files={"file": ("a" * 150 + ".md", b"hello", "text/markdown")}, headers=EDITOR)
    assert r.status_code == 422 and r.json()["error"]["code"] == "BAD_FILENAME"


def test_missing_file_is_validation_error(client):
    r = client.post("/v1/documents", headers=EDITOR)
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"


# ---------- idempotency / jobs ----------
def test_idempotent_repeat_runs_work_once(client):
    h = {**EDITOR, "Idempotency-Key": "once-only"}
    a = client.post("/v1/reports", json={"topic": "leave policy"}, headers=h)
    b = client.post("/v1/reports", json={"topic": "leave policy"}, headers=h)
    assert a.json()["id"] == b.json()["id"]
    assert client.post("/v1/admin/cleanup", headers=ADMIN).json() == {"deleted_jobs": 1}  # only ONE job exists


def test_no_key_means_new_job_each_time(client):
    a = client.post("/v1/reports", json={"topic": "leave policy"}, headers=EDITOR).json()["id"]
    b = client.post("/v1/reports", json={"topic": "leave policy"}, headers=EDITOR).json()["id"]
    assert a != b


def test_key_reused_with_different_topic_is_409(client):
    h = {**EDITOR, "Idempotency-Key": "k1"}
    client.post("/v1/reports", json={"topic": "leave policy"}, headers=h)
    r = client.post("/v1/reports", json={"topic": "something else"}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def test_key_cannot_read_another_callers_job(client):
    client.post("/v1/reports", json={"topic": "leave policy"}, headers={**EDITOR, "Idempotency-Key": "shared"})
    r = client.post("/v1/reports", json={"topic": "leave policy"}, headers={**ADMIN, "Idempotency-Key": "shared"})
    assert r.status_code == 409  # admin is not handed the editor's job


def test_job_timeout_is_recorded_safely(client):
    client.app.dependency_overrides[get_provider] = lambda: FlakyProvider(fail_times=99)
    job_id = client.post("/v1/reports", json={"topic": "leave policy"}, headers=EDITOR).json()["id"]
    job = client.get(f"/v1/jobs/{job_id}", headers=READER).json()
    assert job["status"] == "failed" and job["error"] == "The model took too long"


# ---------- errors ----------
def test_unknown_url_uses_standard_error_shape(client):
    r = client.get("/v1/nope")
    err = r.json()["error"]
    assert r.status_code == 404 and err["code"] == "HTTP_404" and err["request_id"] == r.headers["X-Request-ID"]


def test_validation_error_has_request_id(client):
    r = client.post("/v1/questions", json={"text": "hello", "top_k": 99}, headers=READER)
    assert r.status_code == 422 and r.json()["error"]["request_id"] == r.headers["X-Request-ID"]


def test_unhandled_exception_returns_safe_500(tmp_path):
    app = create_app(make_settings(tmp_path))  # build the app

    @app.get("/boom")  # a route that has a bug on purpose
    def boom():
        raise ValueError("internal table name users_secret")

    with TestClient(app, raise_server_exceptions=False) as c:  # let the handler answer instead of re-raising
        r = c.get("/boom")
    assert r.status_code == 500 and r.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "users_secret" not in r.text and r.json()["error"]["request_id"]  # no internals, but traceable


def test_provider_keyerror_is_wrapped_as_502(client):
    class Exploding(MockProvider):
        def complete(self, question, passages):
            raise KeyError("internal table name")

    client.app.dependency_overrides[get_provider] = lambda: Exploding()
    r = client.post("/v1/questions", json={"text": "leave policy"}, headers=READER)
    assert r.status_code == 502 and "internal table name" not in r.text


# ---------- persistence ----------
def test_data_survives_restart(tmp_path):
    url = f"sqlite:///{tmp_path / 'test.db'}"  # a real file this time
    with TestClient(create_app(make_settings(tmp_path, database_url=url))) as c:
        qid = c.post("/v1/questions", json={"text": "annual leave days"}, headers=READER).json()["id"]
    with TestClient(create_app(make_settings(tmp_path, database_url=url))) as c2:  # "restart" the server
        assert c2.get(f"/v1/questions/{qid}", headers=READER).status_code == 200


def test_stale_running_jobs_fail_on_restart(tmp_path):
    from sqlmodel import Session
    from aiapi.repo import Repo
    url = f"sqlite:///{tmp_path / 'jobs.db'}"
    app = create_app(make_settings(tmp_path, database_url=url))
    with TestClient(app):  # first start creates tables
        with Session(app.state.engine) as s:
            jid = Repo(s).add_job("report", "x", "demo-editor", None).id  # a job a crash left 'queued'
    with TestClient(create_app(make_settings(tmp_path, database_url=url))) as c2:
        assert c2.get(f"/v1/jobs/{jid}", headers=READER).json()["status"] == "failed"


# ---------- readiness ----------
def test_ready_returns_503_when_database_is_down(client):
    from aiapi.routers import health
    original = health.db_ok
    health.db_ok = lambda session: False  # simulate the database check failing
    try:
        r = client.get("/ready")
    finally:
        health.db_ok = original  # always restore
    assert r.status_code == 503 and r.json()["status"] == "not_ready"


def test_ready_reports_names_not_secrets(client):
    body = client.get("/ready").json()
    assert body["status"] == "ready" and "key" not in str(body).lower()


def test_cors_and_health_need_no_auth(client):
    assert client.get("/health").status_code == 200 and client.get("/ready").status_code == 200
