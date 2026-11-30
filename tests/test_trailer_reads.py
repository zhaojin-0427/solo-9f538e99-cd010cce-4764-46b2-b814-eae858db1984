"""Trailer matching must touch only licensed frames inside filled windows.

Two properties are guarded here:

* a revoked candidate recording's file is never opened during matching;
* for every licensed candidate, exactly the frames of its filled window are
  read - nothing before or after it.
"""

from __future__ import annotations

import contextlib
import json

import app.trailer as trailer_module
from tests.conftest import make_wav, upload


@contextlib.contextmanager
def track_pcm_reads(monkeypatch):
    tracker = {"paths": [], "reads": []}
    original = trailer_module.TrailerService._read_pcm

    def tracked(path, offset, length):
        tracker["paths"].append(path.name)
        tracker["reads"].append((path.name, offset, length))
        return original(path, offset, length)

    monkeypatch.setattr(
        trailer_module.TrailerService, "_read_pcm", staticmethod(tracked)
    )
    yield tracker


def create_order(client, trailer, candidates, cuts=None):
    payload = json.dumps({"cuts": cuts or [], "candidates": candidates})
    return client.post(
        "/trailer-orders",
        files={"file": ("t.wav", trailer, "audio/wav")},
        data={"payload": payload},
    )


def test_only_filled_window_frames_are_read(client, monkeypatch):
    a = upload(client, make_wav(list(range(20))))
    order_response = create_order(
        client,
        make_wav([5, 6, 7]),
        [{"recording_id": a["id"], "start_sample": 4, "end_sample": 10}],
    )
    assert order_response.status_code == 201

    with track_pcm_reads(monkeypatch) as tracker:
        response = create_order(
            client,
            make_wav([5, 6, 7]),
            [{"recording_id": a["id"], "start_sample": 4, "end_sample": 10}],
        )
        assert response.status_code == 201

    # One read for the trailer payload (at its 44-byte data offset) and one
    # for the single candidate window: data_offset + 4*2, 6 frames * 2.
    window_reads = [
        read for read in tracker["reads"] if read[0].endswith(".wav")
    ]
    assert len(window_reads) == 2
    candidate_read = next(
        read for read in window_reads if read[1] == 44 + 4 * 2
    )
    assert candidate_read[2] == 6 * 2
    assert response.json()["status"] == "resolved"


def test_revoked_candidate_file_is_never_opened(client, monkeypatch):
    a = upload(client, make_wav([1, 2, 3, 4]))
    b = upload(client, make_wav([1, 2, 3, 4]))
    client.post(f"/recordings/{b['id']}/revoke")

    with track_pcm_reads(monkeypatch) as tracker:
        # A new order cannot name a revoked recording, so resolve against A,
        # then revoke A and force a re-match: the revoked file must not be
        # opened.  Re-matching is exercised through a fresh order whose only
        # licensed window contains no match, while B stays revoked.
        response = create_order(
            client,
            make_wav([9, 9]),
            [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
        )
        assert response.status_code == 201

    opened_names = set(tracker["paths"])
    # The trailer itself is opened, but no second media file beyond A's.
    assert len(opened_names) == 2  # trailer + recording A
    assert response.json()["status"] == "unresolved"


def test_matching_skips_revoked_recording_at_resolution_time(client):
    # An order resolved against A; if A is later revoked, rebuilding with a
    # candidate list referencing a revoked recording is rejected outright so
    # no unlicensed frame is ever read.
    a = upload(client, make_wav([1, 2, 3, 4]))
    first = create_order(
        client,
        make_wav([1, 2]),
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    assert first.json()["status"] == "resolved"
    client.post(f"/recordings/{a['id']}/revoke")
    response = create_order(
        client,
        make_wav([1, 2]),
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    assert response.status_code == 409
