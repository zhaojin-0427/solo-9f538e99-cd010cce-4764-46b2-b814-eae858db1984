"""Trailer orders and their confirmed drafts survive process restarts."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import make_wav, upload


def create_order(client, trailer, candidates, cuts=None):
    payload = json.dumps({"cuts": cuts or [], "candidates": candidates})
    response = client.post(
        "/trailer-orders",
        files={"file": ("t.wav", trailer, "audio/wav")},
        data={"payload": payload},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_resolved_order_and_confirmation_survive_restart(settings_factory):
    settings = settings_factory()
    with TestClient(create_app(settings)) as client:
        a = upload(client, make_wav([10, 11, 12, 13, 14]))
        order = create_order(
            client,
            make_wav([11, 12, 13]),
            [{"recording_id": a["id"], "start_sample": 0, "end_sample": 5}],
        )
        order_id = order["id"]
        assert order["status"] == "resolved"

    with TestClient(create_app(settings_factory())) as client:
        fetched = client.get(f"/trailer-orders/{order_id}").json()
        assert fetched["status"] == "resolved"
        assert fetched["resolution"]["edit_sheet"] == [
            {
                "recording_id": a["id"],
                "start_sample": 1,
                "end_sample": 4,
                "slice_positions": [0],
            }
        ]
        confirmed = client.post(
            f"/trailer-orders/{order_id}/confirm",
            json={"programme_name": "After restart"},
        )
        assert confirmed.status_code == 200, confirmed.text
        programme_id = confirmed.json()["programme_id"]

    with TestClient(create_app(settings_factory())) as client:
        # Retrying after another restart still returns the same draft.
        retry = client.post(
            f"/trailer-orders/{order_id}/confirm",
            json={"programme_name": "After restart"},
        ).json()
        assert retry["programme_id"] == programme_id
        assert retry["idempotent_retry"] is True
        programme = client.get(f"/programmes/{programme_id}").json()
        assert programme["status"] == "draft"
        assert programme["selections"][0]["start_sample"] == 1


def test_unresolved_order_survives_restart(settings_factory):
    settings = settings_factory()
    with TestClient(create_app(settings)) as client:
        a = upload(client, make_wav([1, 2, 3, 4]))
        order = create_order(
            client,
            make_wav([1, 99]),
            [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
            cuts=[1],
        )
        order_id = order["id"]
        assert order["status"] == "unresolved"

    with TestClient(create_app(settings_factory())) as client:
        fetched = client.get(f"/trailer-orders/{order_id}").json()
        assert fetched["status"] == "unresolved"
        assert fetched["resolution"]["unmatched_slice_positions"] == [1]
        # Still cannot confirm after the restart.
        response = client.post(
            f"/trailer-orders/{order_id}/confirm",
            json={"programme_name": "Nope"},
        )
        assert response.status_code == 409
