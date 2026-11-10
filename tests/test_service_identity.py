from test_conversion import client as client


def test_delegated_file_and_job_handles_are_isolated(client, monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "internal-test")

    def headers(user):
        return {"Authorization": "Bearer internal-test", "X-User-ID": user}

    assert client.get("/api/capabilities", headers={"X-User-ID": "alice"}).status_code == 401
    response = client.post(
        "/api/files", headers=headers("alice"), files={"file": ("a.txt", b"hello", "text/plain")}
    )
    assert response.status_code == 201, response.text
    identifier = response.json()["id"]
    assert client.get("/api/files/" + identifier, headers=headers("bob")).status_code == 404
    assert client.get("/api/files/" + identifier).status_code == 404
    assert (
        client.post(
            "/api/files/" + identifier + "/convert", headers=headers("bob"), json={"target": "html"}
        ).status_code
        == 404
    )
    response = client.post(
        "/api/files/" + identifier + "/convert", headers=headers("alice"), json={"target": "html"}
    )
    assert response.status_code == 202, response.text
    job = response.json()["id"]
    assert client.get("/api/jobs/" + job, headers=headers("bob")).status_code == 404
    assert client.get("/api/jobs/" + job, headers=headers("alice")).status_code == 200
