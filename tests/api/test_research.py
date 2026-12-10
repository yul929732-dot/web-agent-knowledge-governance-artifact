"""研究API在本机Evidence边界上的离线行为。"""

from fastapi.testclient import TestClient

from web_agent_governance.api.app import create_app


def test_research_lists_and_usage_start_empty(tmp_path):
    client = TestClient(create_app(tmp_path), base_url="http://localhost:8000")

    for endpoint in ("comparisons", "policy", "flows"):
        response = client.get(f"/api/v1/research/{endpoint}")
        assert response.status_code == 200
        assert response.json()["items"] == []
        assert response.json()["next_cursor"] is None

    usage = client.get("/api/v1/research/usage")
    assert usage.status_code == 200
    assert usage.json()["row_count"] == 0
    assert usage.json()["rows"] == []


def test_missing_runs_cannot_become_a_research_result_or_causal_claim(tmp_path):
    client = TestClient(create_app(tmp_path), base_url="http://localhost:8000")
    request = {
        "protocol_id": "offline-missing-runs",
        "comparison_type": "knowledge_on_off",
        "pairs": [
            {
                "pair_key": "case-1",
                "control_run_id": "missing-control",
                "treatment_run_id": "missing-treatment",
            }
        ],
    }

    response = client.post("/api/v1/research/comparisons", json=request)

    assert response.status_code == 201
    result = response.json()["result"]
    assert result["status"] == "insufficient_evidence"
    assert result["causal_isolation"] == "unverified"
    assert result["causal_effect"] == "unknown"
    assert result["eligible_pair_count"] == 0
    assert client.get("/api/v1/research/comparisons").json()["items"][0]["result"] == result


def test_research_contracts_reject_extra_fields(tmp_path):
    client = TestClient(create_app(tmp_path), base_url="http://localhost:8000")
    response = client.post(
        "/api/v1/research/comparisons",
        json={
            "protocol_id": "offline",
            "comparison_type": "knowledge_on_off",
            "pairs": [],
            "ignored": True,
        },
    )
    assert response.status_code == 422
