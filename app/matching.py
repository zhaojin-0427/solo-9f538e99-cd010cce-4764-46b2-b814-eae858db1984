"""Exact sample matching for externally produced trailer reconstruction.

A trailer is cut into ordered slices.  For every slice the engine searches
only the candidate sample windows the operator filled in, and only inside
recordings whose licence is still valid, for a run of *byte-identical*
samples.  Adjacent slices whose provenance is the same recording and whose
source sample ranges touch are treated as one merged segment.

The edit sheet is produced only when:

* every slice has at least one exact provenance, and
* the minimum possible number of merged segments is reached by exactly one
  per-slice provenance assignment.

The minimum-segment problem is a shortest-path problem over the slice
sequence, solved with dynamic programming over every per-slice provenance
option; a bounded backtracking pass over the DP table enumerates the (at
most two reported) optimal assignments so a provenance disagreement can be
reported with a concrete example.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .wav import BLOCK_ALIGN

#: A trailer may run at most 30 seconds at 48 kHz.
MAX_TRAILER_FRAMES = 48_000 * 30

#: At most twelve slices, i.e. at most eleven internal cut points.
MAX_SLICES = 12

#: No more than six original recordings may be offered as candidates.
MAX_CANDIDATES = 6

#: The candidate windows together may cover at most 60 seconds of audio.
MAX_CANDIDATE_FRAMES = 48_000 * 60


@dataclass(frozen=True)
class Provenance:
    """One exact match of a trailer slice inside a source recording."""

    recording_id: str
    start_sample: int
    end_sample: int

    @property
    def frames(self) -> int:
        return self.end_sample - self.start_sample


@dataclass(frozen=True)
class SliceMatch:
    position: int
    trailer_start_sample: int
    trailer_end_sample: int
    options: tuple[Provenance, ...]


@dataclass(frozen=True)
class EditSegment:
    """One line of an edit sheet: a contiguous range of one recording."""

    recording_id: str
    start_sample: int
    end_sample: int
    slice_positions: tuple[int, ...]


@dataclass
class Resolution:
    """Outcome of matching one trailer order."""

    status: str  # "resolved" | "unresolved"
    slices: list[SliceMatch] = field(default_factory=list)
    edit_sheet: list[EditSegment] = field(default_factory=list)
    segment_count: int = 0
    unmatched_slice_positions: list[int] = field(default_factory=list)
    ambiguous_slice_positions: list[int] = field(default_factory=list)
    #: A concrete pair of optimal assignments proving non-uniqueness.
    disagreement: dict | None = None
    reason: str | None = None


def find_exact_matches(
    needle: bytes,
    haystack: bytes,
    *,
    window_start_sample: int,
    slice_frames: int,
) -> list[int]:
    """Return every sample offset where ``needle`` matches exactly.

    Both buffers are raw little-endian 16-bit PCM beginning at a frame
    boundary.  Every returned offset is a frame-aligned sample index inside
    the source recording (window offset included).
    """

    matches: list[int] = []
    if not needle or len(needle) > len(haystack):
        return matches
    window_frames = len(haystack) // BLOCK_ALIGN
    limit = len(haystack) - len(needle)
    offset = 0
    while offset <= limit:
        found = haystack.find(needle, offset)
        if found < 0:
            break
        if found % BLOCK_ALIGN == 0:
            sample = window_start_sample + found // BLOCK_ALIGN
            if sample + slice_frames <= window_start_sample + window_frames:
                matches.append(sample)
        offset = found + 1
    return matches


def _touches(previous: Provenance, current: Provenance) -> bool:
    """Whether two adjacent slices merge into one segment."""

    return (
        previous.recording_id == current.recording_id
        and previous.end_sample == current.start_sample
    )


def _merge(assignment: list[Provenance], positions: list[int]):
    segments: list[EditSegment] = []
    for index, provenance in enumerate(assignment):
        position = positions[index]
        if (
            segments
            and segments[-1].recording_id == provenance.recording_id
            and segments[-1].end_sample == provenance.start_sample
        ):
            previous = segments[-1]
            segments[-1] = EditSegment(
                recording_id=previous.recording_id,
                start_sample=previous.start_sample,
                end_sample=provenance.end_sample,
                slice_positions=previous.slice_positions + (position,),
            )
        else:
            segments.append(
                EditSegment(
                    recording_id=provenance.recording_id,
                    start_sample=provenance.start_sample,
                    end_sample=provenance.end_sample,
                    slice_positions=(position,),
                )
            )
    return segments


def resolve_slices(slices: list[SliceMatch]) -> Resolution:
    """Minimize merged segments over all provenance assignments.

    The order is resolvable only when every slice has an exact match and the
    minimum segment count is achieved by exactly one assignment.  Otherwise
    the response names the unmatched slice, or presents one concrete
    provenance disagreement between two equally optimal assignments.
    """

    unmatched = [
        slice_match.position
        for slice_match in slices
        if not slice_match.options
    ]
    if unmatched:
        return Resolution(
            status="unresolved",
            slices=slices,
            unmatched_slice_positions=unmatched,
            reason=f"slice(s) {unmatched} have no exact match in any "
            "licensed candidate window",
        )

    ambiguous = [
        slice_match.position
        for slice_match in slices
        if len(slice_match.options) > 1
    ]

    choices = [list(slice_match.options) for slice_match in slices]
    count = len(slices)

    # DP over (slice index, chosen option).  Cost is the number of merged
    # segments in the prefix ending with that choice.
    # table[i][k] = (minimum cost, parents as list of (prev option index)).
    table: list[list[tuple[int, list[int]]]] = []
    for i in range(count):
        row: list[tuple[int, list[int]]] = []
        for k, provenance in enumerate(choices[i]):
            if i == 0:
                row.append((1, [-1]))
                continue
            best = count + 1
            parents: list[int] = []
            for j, previous in enumerate(choices[i - 1]):
                added = 1
                if _touches(previous, provenance):
                    added = 0
                cost = table[i - 1][j][0] + added
                if cost < best:
                    best = cost
                    parents = [j]
                elif cost == best:
                    parents.append(j)
            row.append((best, parents))
        table.append(row)

    minimum_segments = min(cost for cost, _ in table[-1])
    terminal_options = [
        k for k, (cost, _) in enumerate(table[-1]) if cost == minimum_segments
    ]

    def enumerate_optimal(limit: int) -> list[list[Provenance]]:
        """Backtrack through parent links, capped at ``limit`` results."""

        results: list[list[Provenance]] = []
        stack: list[tuple[int, int, list[Provenance]]] = [
            (count - 1, k, [choices[count - 1][k]])
            for k in terminal_options
        ]
        while stack and len(results) < limit:
            i, option_index, chosen = stack.pop()
            if i == 0:
                results.append(list(reversed(chosen)))
                continue
            for parent in table[i][option_index][1]:
                stack.append((i - 1, parent, chosen + [choices[i - 1][parent]]))
        return results

    optimal = enumerate_optimal(2)
    if len(optimal) > 1:
        first, second = optimal[0], optimal[1]
        divergence = next(
            i for i in range(count) if first[i] != second[i]
        )
        disagreement = {
            "slice_position": slices[divergence].position,
            "option_a": _provenance_dict(first[divergence]),
            "option_b": _provenance_dict(second[divergence]),
        }
        return Resolution(
            status="unresolved",
            slices=slices,
            ambiguous_slice_positions=ambiguous,
            disagreement=disagreement,
            reason=(
                "the minimum-segment edit sheet is not unique: slice "
                f"{slices[divergence].position} can be sourced from more "
                "than one recording while keeping the same minimum segment "
                f"count of {minimum_segments}"
            ),
        )

    assignment = optimal[0]
    positions = [slice_match.position for slice_match in slices]
    sheet = _merge(assignment, positions)
    return Resolution(
        status="resolved",
        slices=slices,
        edit_sheet=sheet,
        segment_count=len(sheet),
        ambiguous_slice_positions=ambiguous,
    )


def _provenance_dict(provenance: Provenance) -> dict:
    return {
        "recording_id": provenance.recording_id,
        "start_sample": provenance.start_sample,
        "end_sample": provenance.end_sample,
    }
