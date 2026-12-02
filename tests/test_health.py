from fastapi.testclient import TestClient

from coding_agent.main import app


def test_health():
    assert TestClient(app).get("/health").json() == {"status": "ok"}
