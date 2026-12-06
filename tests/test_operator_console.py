"""M6 exercises one real fixture API, ledger and long-running local supervisor."""
from pathlib import Path
from time import monotonic, sleep

from fastapi.testclient import TestClient

from devo.operator_runner import application
from devo.task_ledger import TaskLedger

HEAD = {"X-Devo-Operator": "1"}


def make(tmp_path):
    root = tmp_path / "fixtures"
    root.mkdir(exist_ok=True)
    return TaskLedger(tmp_path / "operator.db", fixture_root=root)


def state(client):
    rsp = client.get("/api/automation/state")
    assert rsp.status_code == 200, rsp.text
    return rsp.json()


def post(client, action, body, wanted=200):
    rsp = client.post("/api/automation/" + action, headers=HEAD, json=body)
    assert rsp.status_code == wanted, rsp.text
    return rsp.json()


def wait(client, match):
    deadline = monotonic() + 85
    while monotonic() < deadline:
        result = state(client)
        if match(result):
            return result
        sleep(0.25)
    raise AssertionError(result)


def test_operator_fixture_round_trip_and_persistence(tmp_path):
    ledger = make(tmp_path)
    with TestClient(application(ledger, test_hosts=("testserver",))) as client:
        assert client.post("/api/automation/projects", json={"id":"bad","confirm":True}).status_code == 403
        assert client.post("/api/actions/execute", headers=HEAD, json={}).status_code == 403
        assert client.get("/api/automation/state", headers={"Origin": "http://localhost:5173"}).status_code == 403
        assert client.post("/api/automation/projects", headers=HEAD | {"Origin":"http://example.invalid"},
                           json={"id":"bad","confirm":True}).status_code == 403
        post(client, "projects", {"id":"timers","confirm":True})
        post(client, "projects", {"id":"labels","confirm":True})
        tasks = [{"id":"T01", "objective":"Choose format", "criteria":["Record the format"], "fixture":"ask"},
                 {"id":"T02", "objective":"Normalize labels", "criteria":["Use READY"]},
                 {"id":"T03", "objective":"Catch validation failures", "criteria":["Use READY"], "fixture":"correction"}]
        draft = post(client, "batches", {"project":"timers","tasks":tasks,"correction_retries":1})
        post(client, "batches/" + draft["batch"] + "/approve", {"fingerprint":"0"*64,"confirm":True}, 409)
        assert all(t["display_status"] == "needs approval" for t in client.get("/api/automation/state?project=timers").json()["tasks"])
        post(client, "batches/" + draft["batch"] + "/approve", {"fingerprint":draft["fingerprint"],"confirm":True})
        assert not state(client)["running"]
        post(client, "queue", {"running":True,"confirm":True})
        deadline = monotonic() + 85
        while monotonic() < deadline:
            p = client.get("/api/automation/state?project=timers").json()
            summary = {t["id"].split("/")[1]:t["display_status"] for t in p["tasks"]}
            if summary == {"T01":"waiting_decision","T02":"validated","T03":"validated"}:
                break
            sleep(0.25)
        assert summary == {"T01":"waiting_decision","T02":"validated","T03":"validated"}, p
        d = [x for x in p["inbox"] if x["category"] == "requirement"][0]
        post(client, "answers", {"attempt":d["attempt_id"],"request":d["request_id"],"workspace":d["workspace_token"],
                                 "digest":"0"*64,"answer":"unpadded"}, 409)
        post(client, "queue", {"running":False,"confirm":True})
        assert p["worker"]["windows"][0]["primary"]["duration_minutes"] == 300
    with TestClient(application(make(tmp_path), test_hosts=("testserver",))) as client:
        assert not state(client)["running"]
        assert any(x["request_id"] == d["request_id"] for x in state(client)["inbox"])
        post(client, "answers", {"attempt":d["attempt_id"],"request":d["request_id"],"workspace":d["workspace_token"],
                                 "digest":d["candidate_digest"],"answer":"unpadded"})
        post(client, "queue", {"running":True,"confirm":True})
        deadline = monotonic() + 55
        while monotonic() < deadline:
            p = client.get("/api/automation/state?project=timers").json()
            if p["tasks"][0]["display_status"] == "validated":
                break
            sleep(0.25)
        assert p["tasks"][0]["display_status"] == "validated", p
        assert p["tasks"][2]["corrections"] == 1
        assert len({row["thread_id"] for row in p["attempts"] if row["task_id"] == "timers/T01"}) == 1
        assert client.get("/api/automation/state?project=labels").json()["tasks"] == []
        approved = []
        for row in p["tasks"][:2]:
            candidate = client.get("/api/automation/candidates/" + row["candidate_attempt_id"]).json()
            assert "+READY" in candidate["diff"]
            assert candidate["validation"][0]["status"] == "passed"
            approved.append({"attempt": candidate["attempt"], "digest": candidate["digest"]})
        output = post(client, "publish", {"candidates":approved,"confirm":True})
        assert all(row["state"] == "published" for row in output)
        assert len({row["commit_id"] for row in output}) == 2


def test_approval_does_not_cover_modified_task(tmp_path):
    ledger = make(tmp_path)
    with TestClient(application(ledger, test_hosts=("testserver",))) as client:
        post(client, "projects", {"id":"timers","confirm":True})
        draft = post(client, "batches", {"project":"timers","tasks":[{"id":"T01","objective":"First","criteria":["One"]}]})
        with ledger._write() as sql:
            sql.execute("UPDATE tasks SET objective='Different'")
        post(client, "batches/" + draft["batch"] + "/approve", {"fingerprint":draft["fingerprint"],"confirm":True}, 409)
        assert state(client)["tasks"][0]["display_status"] == "needs approval"
