import threading

import pytest
from fastapi.testclient import TestClient

from app import service
from app.main import create_app
from app.solver import InfeasibleError
from app.store import Store


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def sheet(**overrides):
    payload = {
        "roster": ["A", "B", "C", "D", "E", "F", "G", "H"],
        "starters": ["A", "B", "C", "D", "E"],
        "total_seconds": 1000,
        "target_player": "B",
        "required_seconds": 750,
        "events": [
            {
                "kind": "substitution",
                "time": 100,
                "pairs": [
                    {"off_player": "C", "on_player": "F"},
                    {"off_player": "B", "on_player": "F"},
                ],
            },
            {
                "kind": "substitution",
                "time": 500,
                "pairs": [
                    {"off_player": "B", "on_player": "H"},
                    {"off_player": "E", "on_player": "G"},
                ],
            },
        ],
    }
    payload.update(overrides)
    return payload


def test_health_and_docs(client):
    assert client.get("/health").json() == {"status": "ok"}
    docs = client.get("/openapi.json")
    assert docs.status_code == 200
    paths = docs.json()["paths"]
    assert "/submissions" in paths
    assert "/submissions/{submission_id}/confirmations" in paths


def test_create_passed(client):
    payload = sheet(
        events=[
            {
                "kind": "substitution",
                "time": 100,
                "pairs": [
                    {"off_player": "C", "on_player": "F"},
                    {"off_player": "D", "on_player": "F"},
                ],
            }
        ],
        required_seconds=900,
    )
    response = client.post("/submissions", json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "passed"
    assert body["result"]["qualified"] is True
    assert body["result"]["clips"] == []
    assert body["revision"] == 0
    assert [e["index"] for e in body["events"]] == [0]
    assert body["events"][0]["selected_option"] is None


def test_create_failed(client):
    payload = sheet(
        events=[
            {
                "kind": "substitution",
                "time": 900,
                "pairs": [{"off_player": "B", "on_player": "H"}],
            }
        ],
        required_seconds=950,
    )
    response = client.post("/submissions", json=payload)
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "failed"
    assert body["result"]["qualified"] is False
    assert body["result"]["target_seconds_min"] == 900
    assert body["result"]["clips"] == []


def test_create_needs_confirmation_with_clips(client):
    response = client.post("/submissions", json=sheet())
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "needs_confirmation"
    assert body["result"]["qualified"] is None
    assert body["result"]["min_confirmations"] == 2
    assert [(c["event_index"], c["time"]) for c in body["result"]["clips"]] == [
        (0, 100),
        (1, 500),
    ]
    clip = body["result"]["clips"][0]
    assert clip["substitution_number"] == 1
    assert [c["option"] for c in clip["candidates"]] == [1, 2]
    assert body["result"]["counts"]["feasible_records"] == 3


def test_validation_rejections(client):
    cases = [
        (sheet(roster=["A"] * 3), "重复"),
        (sheet(starters=["Z"]), "不在名单中"),
        (sheet(target_player="Z"), "不在名单中"),
        (
            sheet(
                events=[
                    {
                        "kind": "substitution",
                        "time": 10,
                        "pairs": [{"off_player": "B", "on_player": "B"}],
                    }
                ]
            ),
            "不能相同",
        ),
        (
            sheet(
                events=[
                    {
                        "kind": "goal",
                        "time": 10,
                        "scorer": "B",
                        "pairs": [{"off_player": "B", "on_player": "F"}],
                    }
                ]
            ),
            "进球事件不能填写换人候选",
        ),
        (
            sheet(events=[{"kind": "substitution", "time": 10, "pairs": []}]),
            "必须填写 1 对或 2 对",
        ),
        (
            sheet(
                events=[
                    {
                        "kind": "substitution",
                        "time": 5000,
                        "pairs": [{"off_player": "B", "on_player": "F"}],
                    }
                ]
            ),
            "超过比赛总时长",
        ),
    ]
    for payload, needle in cases:
        response = client.post("/submissions", json=payload)
        assert response.status_code == 422, (needle, response.text)
        assert needle in response.text
    assert client.get("/submissions").json() == []


def test_limits_players_substitutions_ambiguous(client):
    roster = [f"P{i}" for i in range(13)]
    starters = roster[:5]
    too_many_players = sheet(roster=roster, starters=starters, target_player="P0")
    assert client.post("/submissions", json=too_many_players).status_code == 422

    roster12 = [f"P{i}" for i in range(12)]
    starters12 = roster12[:5]
    subs = [
        {
            "kind": "substitution",
            "time": 1,
            "pairs": [{"off_player": "P0", "on_player": "P5"}],
        }
        for _ in range(17)
    ]
    too_many_subs = sheet(
        roster=roster12, starters=starters12, target_player="P0", events=subs
    )
    response = client.post("/submissions", json=too_many_subs)
    assert response.status_code == 422
    assert "换人最多 16 笔" in response.text

    pairs = [
        {"off_player": "P0", "on_player": "P5"},
        {"off_player": "P1", "on_player": "P6"},
    ]
    ambiguous = [
        {"kind": "substitution", "time": i + 1, "pairs": pairs} for i in range(9)
    ]
    too_many_ambiguous = sheet(
        roster=roster12,
        starters=starters12,
        target_player="P0",
        events=ambiguous,
    )
    response = client.post("/submissions", json=too_many_ambiguous)
    assert response.status_code == 422
    assert "最多 8 笔" in response.text


def test_infeasible_rejected_and_nothing_persisted(client):
    payload = sheet(
        events=[
            {
                "kind": "substitution",
                "time": 100,
                "pairs": [{"off_player": "F", "on_player": "G"}],
            }
        ]
    )
    response = client.post("/submissions", json=payload)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "infeasible"
    assert any("下场球员 F" in reason for reason in detail["reasons"])
    assert client.get("/submissions").json() == []


def test_goal_validation_and_feasibility(client):
    payload = sheet(
        events=[{"kind": "goal", "time": 100, "scorer": "B"}],
        required_seconds=1000,
    )
    assert client.post("/submissions", json=payload).status_code == 201

    infeasible = sheet(
        events=[
            {
                "kind": "substitution",
                "time": 100,
                "pairs": [{"off_player": "B", "on_player": "H"}],
            },
            {"kind": "goal", "time": 100, "scorer": "B"},
        ]
    )
    response = client.post("/submissions", json=infeasible)
    assert response.status_code == 422
    assert any(
        "进球者 B" in reason
        for reason in response.json()["detail"]["reasons"]
    )


def test_confirmation_flow_recomputes(client):
    created = client.post("/submissions", json=sheet()).json()
    submission_id = created["id"]
    assert created["status"] == "needs_confirmation"

    response = client.post(
        f"/submissions/{submission_id}/confirmations",
        json={"event_index": 0, "option": 1},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["events"][0]["selected_option"] == 1
    assert body["revision"] == 1
    # B now stays on until the second substitution decides 500 vs 1000.
    assert body["status"] == "needs_confirmation"
    assert body["result"]["min_confirmations"] == 1
    assert [c["event_index"] for c in body["result"]["clips"]] == [1]

    response = client.post(
        f"/submissions/{submission_id}/confirmations",
        json={"event_index": 1, "option": 2},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "passed"
    assert body["revision"] == 2
    assert body["result"]["clips"] == []


def test_confirmation_errors_do_not_change_record(client):
    created = client.post("/submissions", json=sheet()).json()
    submission_id = created["id"]

    # Confirming a non-substitution event.
    response = client.post(
        f"/submissions/{submission_id}/confirmations",
        json={"event_index": 99, "option": 1},
    )
    assert response.status_code == 422

    # Deterministic substitution cannot be confirmed.
    deterministic = sheet(
        events=[
            {
                "kind": "substitution",
                "time": 100,
                "pairs": [{"off_player": "C", "on_player": "F"}],
            }
        ]
    )
    other = client.post("/submissions", json=deterministic).json()
    response = client.post(
        f"/submissions/{other['id']}/confirmations",
        json={"event_index": 0, "option": 1},
    )
    assert response.status_code == 422

    # Out-of-range option.
    response = client.post(
        f"/submissions/{submission_id}/confirmations",
        json={"event_index": 0, "option": 2},  # valid, use it
    )
    assert response.status_code == 200

    response = client.post(
        f"/submissions/{submission_id}/confirmations",
        json={"event_index": 0, "option": 1},
    )
    assert response.status_code == 409

    latest = client.get(f"/submissions/{submission_id}").json()
    assert latest["revision"] == 1
    assert latest["events"][0]["selected_option"] == 2

    missing = client.post(
        "/submissions/does-not-exist/confirmations",
        json={"event_index": 0, "option": 1},
    )
    assert missing.status_code == 404


def test_invalid_option_does_not_change_record(client):
    created = client.post("/submissions", json=sheet()).json()
    submission_id = created["id"]
    response = client.post(
        f"/submissions/{submission_id}/confirmations",
        json={"event_index": 0, "option": 0},
    )
    assert response.status_code == 422
    latest = client.get(f"/submissions/{submission_id}").json()
    assert latest["revision"] == 0
    assert latest["status"] == "needs_confirmation"


def test_get_and_list(client):
    created = client.post("/submissions", json=sheet()).json()
    got = client.get(f"/submissions/{created['id']}")
    assert got.status_code == 200
    assert got.json()["id"] == created["id"]
    assert client.get("/submissions/nope").status_code == 404

    listing = client.get("/submissions").json()
    assert len(listing) == 1
    assert listing[0]["id"] == created["id"]
    assert listing[0]["status"] == "needs_confirmation"


def test_persistence_across_restart(tmp_path):
    db = str(tmp_path / "persist.db")
    app1 = create_app(db)
    with TestClient(app1) as c1:
        created = c1.post("/submissions", json=sheet()).json()
        c1.post(
            f"/submissions/{created['id']}/confirmations",
            json={"event_index": 0, "option": 1},
        )
    app2 = create_app(db)
    with TestClient(app2) as c2:
        row = c2.get(f"/submissions/{created['id']}").json()
        assert row["events"][0]["selected_option"] == 1
        assert row["revision"] == 1
        assert row["result"]["min_confirmations"] == 1


def test_same_second_submission_order_over_http(client):
    payload = sheet(
        starters=["A", "B", "C", "D", "E"],
        target_player="G",
        required_seconds=500,
        events=[
            {
                "kind": "substitution",
                "time": 500,
                "pairs": [{"off_player": "B", "on_player": "F"}],
            },
            {
                "kind": "substitution",
                "time": 500,
                "pairs": [{"off_player": "F", "on_player": "G"}],
            },
        ],
    )
    response = client.post("/submissions", json=payload)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "passed"

    reversed_payload = dict(payload)
    reversed_payload["events"] = list(reversed(payload["events"]))
    response = client.post("/submissions", json=reversed_payload)
    assert response.status_code == 422


def test_openapi_served(client):
    html = client.get("/docs")
    assert html.status_code == 200
    assert "swagger" in html.text.lower()


def test_zero_and_total_second_boundaries(client):
    payload = sheet(
        events=[
            {
                "kind": "substitution",
                "time": 0,
                "pairs": [{"off_player": "B", "on_player": "H"}],
            }
        ],
        target_player="B",
        required_seconds=0,
    )
    response = client.post("/submissions", json=payload)
    assert response.status_code == 201, response.text
    assert response.json()["result"]["target_seconds_min"] == 0
    assert response.json()["status"] == "passed"

    payload = sheet(
        events=[
            {
                "kind": "goal",
                "time": 1000,
                "scorer": "B",
            }
        ]
    )
    response = client.post("/submissions", json=payload)
    assert response.status_code == 201, response.text


def test_exact_threshold_is_inclusive(client):
    payload = sheet(
        events=[
            {
                "kind": "substitution",
                "time": 300,
                "pairs": [{"off_player": "B", "on_player": "H"}],
            }
        ],
        target_player="B",
        required_seconds=300,
    )
    response = client.post("/submissions", json=payload)
    assert response.status_code == 201
    assert response.json()["status"] == "passed"


def test_infeasible_confirmation_leaves_record_untouched(client):
    # The second candidate can never have happened: G is not on the pitch at
    # second 100 under any completion, so only option 1 is feasible and the
    # verdict is unanimous even though the entry is ambiguous.
    payload = sheet(
        target_player="B",
        required_seconds=500,
        events=[
            {
                "kind": "substitution",
                "time": 100,
                "pairs": [
                    {"off_player": "B", "on_player": "F"},
                    {"off_player": "G", "on_player": "F"},
                ],
            }
        ],
    )
    created = client.post("/submissions", json=payload)
    assert created.status_code == 201, created.text
    submission_id = created.json()["id"]
    before = client.get(f"/submissions/{submission_id}").json()
    assert before["result"]["status"] == "failed"
    assert before["result"]["counts"]["feasible_records"] == 1
    assert before["result"]["counts"]["unresolved_ambiguous_substitutions"] == 1

    # Confirming the impossible alternative has no feasible record: reject and
    # leave the stored events + result byte-for-byte unchanged.
    response = client.post(
        f"/submissions/{submission_id}/confirmations",
        json={"event_index": 0, "option": 2},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "infeasible"
    after = client.get(f"/submissions/{submission_id}").json()
    assert after == before

    # Confirming the real branch is accepted and bumps the revision.
    ok = client.post(
        f"/submissions/{submission_id}/confirmations",
        json={"event_index": 0, "option": 1},
    )
    assert ok.status_code == 200
    assert ok.json()["revision"] == before["revision"] + 1
    assert ok.json()["result"]["counts"]["unresolved_ambiguous_substitutions"] == 0

    # Re-confirming an already fixed entry is a conflict.
    duplicate = client.post(
        f"/submissions/{submission_id}/confirmations",
        json={"event_index": 0, "option": 1},
    )
    assert duplicate.status_code == 409
    assert client.get(f"/submissions/{submission_id}").json() == ok.json()


def test_max_sheet_limits_accepted(client):
    roster = [f"P{i}" for i in range(12)]
    starters = roster[:6]
    on = set(starters)
    events = []
    t = 0
    for _ in range(8):
        t += 10
        onlist = sorted(on)
        bench = [p for p in roster if p not in on]
        off1, off2 = onlist[0], onlist[1]
        on1 = bench[0]
        on.remove(off1)
        on.add(on1)
        events.append(
            {
                "kind": "substitution",
                "time": t,
                "pairs": [
                    {"off_player": off1, "on_player": on1},
                    {"off_player": off2, "on_player": on1},
                ],
            }
        )
    for _ in range(8):
        t += 10
        onlist = sorted(on)
        bench = [p for p in roster if p not in on]
        events.append(
            {
                "kind": "substitution",
                "time": t,
                "pairs": [{"off_player": onlist[0], "on_player": bench[0]}],
            }
        )
        on.remove(onlist[0])
        on.add(bench[0])
    payload = {
        "roster": roster,
        "starters": starters,
        "total_seconds": 1000,
        "target_player": "P0",
        "required_seconds": 300,
        "events": events,
    }
    response = client.post("/submissions", json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    assert len(body["events"]) == 16
    assert body["result"]["counts"]["ambiguous_substitutions"] == 8


def test_same_second_mixed_goal_and_substitution(client):
    # Goal at 100 is listed before the substitution, so the scorer B is on.
    payload = sheet(
        target_player="B",
        required_seconds=1000,
        events=[
            {"kind": "goal", "time": 100, "scorer": "B"},
            {
                "kind": "substitution",
                "time": 100,
                "pairs": [{"off_player": "B", "on_player": "H"}],
            },
        ],
    )
    response = client.post("/submissions", json=payload)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "failed"

    # If the substitution is listed first, B is off when the goal is processed.
    payload["events"] = list(reversed(payload["events"]))
    response = client.post("/submissions", json=payload)
    assert response.status_code == 422
    assert "进球者 B" in response.text


def test_decision_table_matches_confirmation_outcomes(client):
    created = client.post("/submissions", json=sheet()).json()
    table = {
        tuple((o["event_index"], o["option"]) for o in row["options"]): row["verdict"]
        for row in created["result"]["decision_table"]
    }
    assert table[((0, 1), (1, 2))] == "passed"
    assert table[((0, 2), (1, 1))] == "infeasible"
    assert table[((0, 2), (1, 2))] == "failed"

    # Every row's verdict must match what actually happens if those candidates
    # are confirmed; infeasible rows are rejected with 422.
    for (first, second), verdict in table.items():
        fresh = client.post("/submissions", json=sheet()).json()
        sid = fresh["id"]
        event_0 = first[1] if first[0] == 0 else second[1]
        event_1 = second[1] if second[0] == 1 else first[1]
        r1 = client.post(
            f"/submissions/{sid}/confirmations",
            json={"event_index": 0, "option": event_0},
        )
        if verdict == "infeasible" and r1.status_code == 422:
            assert client.get(f"/submissions/{sid}").json() == fresh
            continue
        assert r1.status_code == 200, r1.text
        r2 = client.post(
            f"/submissions/{sid}/confirmations",
            json={"event_index": 1, "option": event_1},
        )
        if verdict == "infeasible":
            assert r2.status_code == 422
            assert r2.json()["detail"]["code"] == "infeasible"
            assert client.get(f"/submissions/{sid}").json() == r1.json()
        else:
            assert r2.status_code == 200
            assert r2.json()["status"] == verdict


def test_concurrent_confirmations_do_not_clobber(tmp_path):
    payload = sheet()
    app = create_app(str(tmp_path / "concurrent.db"))
    with TestClient(app) as c:
        created = c.post("/submissions", json=payload).json()
    sid = created["id"]

    store = Store(str(tmp_path / "concurrent.db"))

    def solve(row, records):
        analysis, result = service.solve_records(
            roster=row["roster"],
            starters=row["starters"],
            total_seconds=row["total_seconds"],
            target_player=row["target_player"],
            required_seconds=row["required_seconds"],
            records=records,
        )
        return analysis.status, result

    outcomes = []

    def attempt(index, option):
        try:
            outcomes.append(
                store.prepare_confirmation(sid, index, option, solve)[0]
            )
        except InfeasibleError:
            outcomes.append("infeasible")

    threads = [
        threading.Thread(target=attempt, args=(0, 1)),
        threading.Thread(target=attempt, args=(0, 2)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Exactly one confirmation wins; the other sees a conflict.
    assert sorted(outcomes) == ["conflict", "updated"]
    row = store.get_submission(sid)
    assert row["revision"] == 1
    assert row["events"][0]["selected_option"] in (1, 2)
    store.close()
