"""Unit tests for the minimum-segment matching engine."""

from __future__ import annotations

from app.matching import (
    Provenance,
    SliceMatch,
    find_exact_matches,
    resolve_slices,
)


def slice_with(position, *options):
    return SliceMatch(
        position=position,
        trailer_start_sample=position * 2,
        trailer_end_sample=position * 2 + 2,
        options=tuple(
            Provenance(
                recording_id=recording_id,
                start_sample=start,
                end_sample=start + 2,
            )
            for recording_id, start in options
        ),
    )


def test_minimum_segments_merges_touching_chain():
    # One recording, three touching ranges -> one segment, unique.
    slices = [
        slice_with(0, ("A", 0)),
        slice_with(1, ("A", 2)),
        slice_with(2, ("A", 4)),
    ]
    result = resolve_slices(slices)
    assert result.status == "resolved"
    assert result.segment_count == 1
    assert result.edit_sheet[0].slice_positions == (0, 1, 2)
    assert result.edit_sheet[0].end_sample == 6


def test_assignment_that_merges_more_wins_even_with_extra_options():
    # Slice 1 can come from A (touching, merges) or B (extra segment).
    # The unique optimum takes A.
    slices = [
        slice_with(0, ("A", 0)),
        slice_with(1, ("A", 2), ("B", 0)),
        slice_with(2, ("A", 4)),
    ]
    result = resolve_slices(slices)
    assert result.status == "resolved"
    assert result.segment_count == 1
    assert result.edit_sheet[0].recording_id == "A"


def test_two_optimal_assignments_report_one_disagreement():
    # Both choices for slice 1 keep a two-segment sheet (no merge possible
    # either way because the surrounding slices are different recordings).
    slices = [
        slice_with(0, ("A", 0)),
        slice_with(1, ("B", 0), ("C", 0)),
        slice_with(2, ("A", 4)),
    ]
    result = resolve_slices(slices)
    assert result.status == "unresolved"
    assert result.disagreement is not None
    assert result.disagreement["slice_position"] == 1
    chosen = {
        result.disagreement["option_a"]["recording_id"],
        result.disagreement["option_b"]["recording_id"],
    }
    assert chosen == {"B", "C"}


def test_unmatched_short_circuits():
    slices = [
        slice_with(0, ("A", 0)),
        slice_with(1),  # no options
    ]
    result = resolve_slices(slices)
    assert result.status == "unresolved"
    assert result.unmatched_slice_positions == [1]
    assert result.disagreement is None


def test_find_exact_matches_reports_all_frame_aligned_offsets():
    import struct

    hay = b"".join(struct.pack("<h", v) for v in [1, 2, 1, 2, 3])
    needle = b"".join(struct.pack("<h", v) for v in [1, 2])
    assert find_exact_matches(
        needle, hay, window_start_sample=10, slice_frames=2
    ) == [10, 12]


def test_find_exact_matches_respects_window_bounds():
    import struct

    hay = b"".join(struct.pack("<h", v) for v in [1, 2, 3])
    needle = b"".join(struct.pack("<h", v) for v in [2, 3])
    assert find_exact_matches(
        needle, hay, window_start_sample=5, slice_frames=2
    ) == [6]
    assert (
        find_exact_matches(
            needle, b"", window_start_sample=0, slice_frames=2
        )
        == []
    )
