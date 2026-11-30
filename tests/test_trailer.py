"""Trailer reconstruction: exact matching, edit sheets and confirmation."""

from __future__ import annotations

import json

from tests.conftest import make_wav, upload


def create_order(
    client,
    trailer: bytes,
    candidates: list[dict],
    cuts: list[int] | None = None,
    name: str = "trailer.wav",
):
    payload = json.dumps({"cuts": cuts or [], "candidates": candidates})
    return client.post(
        "/trailer-orders",
        files={"file": (name, trailer, "audio/wav")},
        data={"payload": payload},
    )


def make_order(
    client,
    trailer: bytes,
    candidates: list[dict],
    cuts: list[int] | None = None,
):
    response = create_order(client, trailer, candidates, cuts)
    assert response.status_code == 201, response.text
    return response.json()


def test_trailer_resolves_unique_sheet_and_merges_touching_slices(client):
    # Recording A: distinct frames; the trailer is A[1:3] + A[3:5], which
    # are two slices that must merge into a single contiguous segment.
    a = upload(client, make_wav([10, 11, 12, 13, 14, 15, 16, 17]))
    trailer = make_wav([11, 12, 13, 14, 15])
    order = make_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 8}],
        cuts=[2],
    )
    assert order["status"] == "resolved"
    resolution = order["resolution"]
    assert resolution["segment_count"] == 1
    assert resolution["edit_sheet"] == [
        {
            "recording_id": a["id"],
            "start_sample": 1,
            "end_sample": 6,
            "slice_positions": [0, 1],
        }
    ]


def test_non_touching_slices_keep_separate_segments(client):
    a = upload(client, make_wav([1, 2, 3, 4, 5, 6, 7, 8]))
    # A[0:2] then A[4:6]: same recording but the source ranges do not touch.
    trailer = make_wav([1, 2, 5, 6])
    order = make_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 8}],
        cuts=[2],
    )
    assert order["status"] == "resolved"
    sheet = order["resolution"]["edit_sheet"]
    assert sheet == [
        {
            "recording_id": a["id"],
            "start_sample": 0,
            "end_sample": 2,
            "slice_positions": [0],
        },
        {
            "recording_id": a["id"],
            "start_sample": 4,
            "end_sample": 6,
            "slice_positions": [1],
        },
    ]
    assert order["resolution"]["segment_count"] == 2


def test_multi_recording_sheet_lists_sources_in_trailer_order(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    b = upload(client, make_wav([9, 8, 7, 6]))
    trailer = make_wav([3, 4, 9, 8])
    order = make_order(
        client,
        trailer,
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 4},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 4},
        ],
        cuts=[2],
    )
    assert order["status"] == "resolved"
    sheet = order["resolution"]["edit_sheet"]
    assert [segment["recording_id"] for segment in sheet] == [a["id"], b["id"]]
    assert sheet[0]["start_sample"] == 2 and sheet[0]["end_sample"] == 4
    assert sheet[1]["start_sample"] == 0 and sheet[1]["end_sample"] == 2


def test_unmatched_slice_is_reported(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    trailer = make_wav([1, 2, 99])
    order = make_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
        cuts=[2],
    )
    assert order["status"] == "unresolved"
    assert order["resolution"]["unmatched_slice_positions"] == [1]
    assert order["resolution"]["edit_sheet"] == []


def test_provenance_disagreement_across_recordings_is_reported(client):
    # Both recordings contain the identical middle slice.  Choosing either
    # keeps a two-segment sheet, so the minimum is not unique.
    a = upload(client, make_wav([1, 2, 3, 4, 5]))
    b = upload(client, make_wav([7, 2, 3, 4, 9]))
    trailer = make_wav([1, 2, 3, 4, 9])
    order = make_order(
        client,
        trailer,
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 5},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 5},
        ],
        cuts=[1, 3],
    )
    assert order["status"] == "unresolved"
    disagreement = order["resolution"]["disagreement"]
    assert disagreement is not None
    assert disagreement["slice_position"] == 1
    ids = {
        disagreement["option_a"]["recording_id"],
        disagreement["option_b"]["recording_id"],
    }
    assert ids == {a["id"], b["id"]}


def test_disagreement_within_one_recording_is_reported(client):
    # The single slice [7, 8] occurs twice inside the same recording.
    a = upload(client, make_wav([7, 8, 1, 7, 8, 9]))
    trailer = make_wav([7, 8])
    order = make_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 6}],
    )
    assert order["status"] == "unresolved"
    disagreement = order["resolution"]["disagreement"]
    assert disagreement["slice_position"] == 0
    assert disagreement["option_a"]["start_sample"] != (
        disagreement["option_b"]["start_sample"]
    )


def test_unique_sheet_despite_repeated_content_elsewhere(client):
    # A repeated pattern exists, but only one occurrence sits inside the
    # filled candidate window, so the sheet is unique.
    a = upload(client, make_wav([7, 8, 1, 7, 8, 9]))
    trailer = make_wav([7, 8])
    order = make_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 2, "end_sample": 6}],
    )
    assert order["status"] == "resolved"
    segment = order["resolution"]["edit_sheet"][0]
    assert segment["start_sample"] == 3 and segment["end_sample"] == 5


def test_confirmation_creates_draft_and_retry_is_idempotent(client):
    a = upload(client, make_wav([10, 11, 12, 13, 14]))
    trailer = make_wav([11, 12, 13])
    order = make_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 5}],
    )
    response = client.post(
        f"/trailer-orders/{order['id']}/confirm",
        json={"programme_name": "Rebuilt morning show"},
    )
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["idempotent_retry"] is False

    retry = client.post(
        f"/trailer-orders/{order['id']}/confirm",
        json={"programme_name": "Rebuilt morning show"},
    ).json()
    assert retry["idempotent_retry"] is True
    assert retry["programme_id"] == first["programme_id"]

    programme = client.get(f"/programmes/{first['programme_id']}").json()
    assert programme["status"] == "draft"
    assert programme["title"] == "Rebuilt morning show"
    assert programme["selections"] == [
        {
            "position": 0,
            "recording_id": a["id"],
            "original_filename": "take.wav",
            "start_sample": 1,
            "end_sample": 4,
            "byte_offset": 44 + 2,
            "byte_length": 6,
            "silenced": False,
        }
    ]


def test_revocation_before_confirmation_blocks_the_draft(client):
    a = upload(client, make_wav([10, 11, 12, 13]))
    trailer = make_wav([11, 12])
    order = make_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    assert order["status"] == "resolved"
    client.post(f"/recordings/{a['id']}/revoke")
    response = client.post(
        f"/trailer-orders/{order['id']}/confirm",
        json={"programme_name": "Should fail"},
    )
    assert response.status_code == 409
    assert a["id"] in response.json()["error"]["details"]["revoked_recording_ids"]
    # The order stays resolvable-but-unconfirmed and no draft appeared.
    refreshed = client.get(f"/trailer-orders/{order['id']}").json()
    assert refreshed["status"] == "resolved"
    assert client.get("/programmes").json() == []


def test_revocation_after_confirmation_does_not_change_retry(client):
    a = upload(client, make_wav([10, 11, 12, 13]))
    trailer = make_wav([11, 12])
    order = make_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    confirmed = client.post(
        f"/trailer-orders/{order['id']}/confirm",
        json={"programme_name": "Locked in"},
    ).json()
    client.post(f"/recordings/{a['id']}/revoke")
    retry = client.post(
        f"/trailer-orders/{order['id']}/confirm",
        json={"programme_name": "Locked in"},
    ).json()
    assert retry["programme_id"] == confirmed["programme_id"]
    assert retry["idempotent_retry"] is True


def test_unresolved_order_cannot_be_confirmed(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    trailer = make_wav([1, 99])
    order = make_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
        cuts=[1],
    )
    assert order["status"] == "unresolved"
    response = client.post(
        f"/trailer-orders/{order['id']}/confirm",
        json={"programme_name": "Nope"},
    )
    assert response.status_code == 409


def test_trailer_never_enters_recording_library(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    trailer = make_wav([2, 3])
    make_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    recordings = client.get("/recordings").json()
    assert len(recordings) == 1
    assert recordings[0]["id"] == a["id"]


def test_rejects_trailer_longer_than_thirty_seconds(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    long_trailer = make_wav([0] * (48_000 * 30 + 1))
    response = create_order(
        client,
        long_trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    assert response.status_code == 422
    assert "30 seconds" in response.json()["error"]["message"]


def test_candidate_windows_are_capped_at_sixty_seconds(client):
    a = upload(client, make_wav([0] * (48_000 * 61)))
    trailer = make_wav([0])
    response = create_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 48_000 * 61}],
    )
    assert response.status_code == 422
    assert "60 seconds" in response.json()["error"]["message"]


def test_more_than_twelve_slices_is_rejected(client):
    a = upload(client, make_wav([0] * 20))
    trailer = make_wav([0] * 13)
    response = create_order(
        client,
        trailer,
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 20}],
        cuts=list(range(1, 13)),
    )
    assert response.status_code == 422


def test_cut_beyond_trailer_length_is_rejected(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    response = create_order(
        client,
        make_wav([1, 2]),
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
        cuts=[5],
    )
    assert response.status_code == 422
    assert "inside the trailer" in response.json()["error"]["message"]


def test_more_than_six_candidates_is_rejected(client):
    ids = []
    for _ in range(7):
        ids.append(upload(client, make_wav([1, 2]))["id"])
    trailer = make_wav([1])
    response = create_order(
        client,
        trailer,
        [
            {"recording_id": recording_id, "start_sample": 0, "end_sample": 2}
            for recording_id in ids
        ],
    )
    assert response.status_code == 422


def test_revoked_recording_cannot_be_a_candidate(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    client.post(f"/recordings/{a['id']}/revoke")
    response = create_order(
        client,
        make_wav([1, 2]),
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    assert response.status_code == 409


def test_unknown_candidate_recording_is_404(client):
    response = create_order(
        client,
        make_wav([1]),
        [{"recording_id": "missing", "start_sample": 0, "end_sample": 1}],
    )
    assert response.status_code == 404


def test_bad_payload_json_is_422(client):
    response = client.post(
        "/trailer-orders",
        files={"file": ("t.wav", make_wav([1]), "audio/wav")},
        data={"payload": "{not json"},
    )
    assert response.status_code == 422


def test_non_wav_trailer_is_rejected(client):
    a = upload(client, make_wav([1, 2]))
    response = create_order(
        client,
        b"not a wav",
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 2}],
    )
    assert response.status_code == 415


def test_order_get_and_list_endpoints(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    order = make_order(
        client,
        make_wav([2, 3]),
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    fetched = client.get(f"/trailer-orders/{order['id']}").json()
    assert fetched["id"] == order["id"]
    assert fetched["cuts"] == []
    listed = client.get("/trailer-orders").json()
    assert [item["id"] for item in listed] == [order["id"]]
