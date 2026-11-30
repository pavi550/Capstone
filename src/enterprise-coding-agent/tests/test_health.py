from coding_agent.main import app
from fastapi.testclient import TestClient


def test_health():
    assert TestClient(app).get("/health").json() == {"status": "ok"}
