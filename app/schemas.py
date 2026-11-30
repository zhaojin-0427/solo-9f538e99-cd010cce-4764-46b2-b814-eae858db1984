"""Pydantic request/response models (these drive the OpenAPI docs)."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class SelectionIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "recording_id": "9f2c...",
                "start_sample": 48000,
                "end_sample": 96000,
            }
        }
    )

    recording_id: Annotated[
        str, Field(description="Identifier returned by POST /recordings")
    ]
    start_sample: Annotated[
        int,
        Field(
            ge=0,
            description="First sample included (0-based, inclusive)",
        ),
    ]
    end_sample: Annotated[
        int,
        Field(
            gt=0,
            description="First sample excluded; must be > start_sample",
        ),
    ]


class ProgrammeCreate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "title": "Evening transmission",
                "selections": [
                    {
                        "recording_id": "9f2c...",
                        "start_sample": 0,
                        "end_sample": 96000,
                    }
                ],
            }
        }
    )

    title: Annotated[str, Field(min_length=1, max_length=500)]
    selections: Annotated[
        list[SelectionIn],
        Field(min_length=1, description="Ordered programme grid"),
    ]


class SelectionReplace(BaseModel):
    selections: Annotated[list[SelectionIn], Field(min_length=1)]


class RevokeRequest(BaseModel):
    """An empty body; withdrawal is recorded server-side with a timestamp."""

    model_config = ConfigDict(extra="forbid")


class ResumeRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "version": 1,
                "received_prefix_bytes": 131072,
                "max_bytes": 65536,
            }
        }
    )

    version: Annotated[
        int,
        Field(
            ge=0,
            description=(
                "Version the listener currently holds. Use 0 (or omit) for a "
                "first-time listener that holds nothing."
            ),
        ),
    ] = 0
    received_prefix_bytes: Annotated[
        int,
        Field(
            ge=0,
            description=(
                "Number of bytes of the programme file the listener has "
                "already received (the prefix begins at byte 0)."
            ),
        ),
    ] = 0
    max_bytes: Annotated[
        int,
        Field(
            ge=1,
            description=(
                "Maximum number of new bytes to return in this call. The "
                "server may return fewer (up to the configured per-response "
                "limit); consult chunk.next_offset to continue."
            ),
        ),
    ]
    include_bytes: Annotated[
        bool,
        Field(
            description=(
                "When true (default) the new bytes are returned inline as "
                "base64. When false only metadata and a version-pinned stream "
                "URL are returned."
            ),
        ),
    ] = True


class IntervalOut(BaseModel):
    start: Annotated[int, Field(description="Inclusive byte offset")]
    end: Annotated[int, Field(description="Exclusive byte offset")]


class ChunkOut(BaseModel):
    offset: Annotated[int, Field(description="Offset of the first byte returned")]
    length: Annotated[int, Field(description="Number of bytes returned")]
    next_offset: Annotated[
        int,
        Field(
            description=(
                "Offset the listener holds after applying the chunk and "
                "zero ranges. When include_bytes is false this equals "
                "offset and the bytes must be fetched from stream_url."
            ),
        ),
    ]
    base64: Annotated[
        str | None,
        Field(
            description=(
                "Base64-encoded bytes of this chunk; null when "
                "include_bytes is false"
            )
        ),
    ] = None


class ResumeResponse(BaseModel):
    programme_id: str
    held_version: int
    current_version: Annotated[
        int,
        Field(
            description=(
                "Version every field and byte in this response belongs to"
            ),
        ),
    ]
    file_size: int
    received_prefix_bytes: int
    zero_ranges: Annotated[
        list[IntervalOut],
        Field(
            description=(
                "Ranges inside the already-received prefix that are silence "
                "in the current version but were audio in the held version. "
                "Overwrite these bytes with zeros; all other prefix bytes "
                "are unchanged."
            ),
        ),
    ]
    silenced_ranges: Annotated[
        list[IntervalOut],
        Field(
            description=(
                "All silent byte ranges in the current version (for "
                "transparency; includes ranges already silent when held)"
            ),
        ),
    ]
    chunk: ChunkOut
    stream_url: Annotated[
        str,
        Field(description="Version-pinned endpoint for raw chunk bytes"),
    ]


class RecordingOut(BaseModel):
    id: str
    original_filename: str
    sha256: str
    sample_rate: int
    channels: int
    bits_per_sample: int
    frame_count: int
    duration_seconds: float
    file_size: int
    created_at: str
    revoked: bool
    revoked_at: str | None


class SelectionOut(BaseModel):
    position: int
    recording_id: str
    original_filename: str
    start_sample: int
    end_sample: int
    byte_offset: int
    byte_length: int
    silenced: bool


class VersionOut(BaseModel):
    version: int
    created_at: str
    reason: str
    silenced_ranges: list[list[int]]
    revoked_recording_ids: list[str]
    byte_size: int


class ProgrammeOut(BaseModel):
    id: str
    title: str
    status: str
    created_at: str
    published_at: str | None
    current_version: int
    total_frames: int
    duration_seconds: float
    pcm_bytes: int
    byte_size: int
    selections: list[SelectionOut]
    versions: list[VersionOut]


class AffectedProgramme(BaseModel):
    programme_id: str
    previous_version: int
    new_version: int


class RevokeOut(BaseModel):
    recording_id: str
    revoked_at: str
    affected_programmes: list[AffectedProgramme]


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: dict = {}


class ErrorOut(BaseModel):
    error: ErrorDetail


# ---------------------------------------------------------------------------
# Trailer reconstruction
# ---------------------------------------------------------------------------


class CandidateWindowIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "recording_id": "9f2c...",
                "start_sample": 1000,
                "end_sample": 2000,
            }
        }
    )

    recording_id: Annotated[
        str, Field(description="Identifier of a library recording")
    ]
    start_sample: Annotated[
        int, Field(ge=0, description="First sample of the window (inclusive)")
    ]
    end_sample: Annotated[
        int,
        Field(
            gt=0,
            description="First sample excluded; must be > start_sample",
        ),
    ]


class TrailerOrderCreate(BaseModel):
    """JSON part of the multipart trailer-order upload."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "cuts": [48000, 96000],
                "candidates": [
                    {
                        "recording_id": "9f2c...",
                        "start_sample": 0,
                        "end_sample": 144000,
                    }
                ],
            }
        }
    )

    cuts: Annotated[
        list[int],
        Field(
            max_length=11,
            description=(
                "Internal cut sample numbers, strictly increasing and "
                "strictly inside the trailer. 0 and the trailer length are "
                "implicit boundaries, so k cuts produce k+1 slices "
                "(at most 12)."
            ),
        ),
    ] = []
    candidates: Annotated[
        list[CandidateWindowIn],
        Field(
            min_length=1,
            max_length=6,
            description=(
                "One candidate sample window per source recording (at most "
                "six recordings); the windows together span at most 60 s."
            ),
        ),
    ]


class TrailerConfirmRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"example": {"programme_name": "Morning show rebuild"}}
    )

    programme_name: Annotated[
        str,
        Field(
            min_length=1,
            max_length=500,
            description="Title for the ordinary draft programme to create",
        ),
    ]


class ProvenanceOut(BaseModel):
    recording_id: str
    start_sample: int
    end_sample: int


class TrailerSliceOut(BaseModel):
    position: int
    start_sample: int
    end_sample: int


class TrailerSliceResolutionOut(BaseModel):
    position: int
    trailer_start_sample: int
    trailer_end_sample: int
    options: list[ProvenanceOut]


class TrailerCandidateOut(BaseModel):
    position: int
    recording_id: str
    original_filename: str
    start_sample: int
    end_sample: int
    revoked: bool


class EditSegmentOut(BaseModel):
    recording_id: str
    start_sample: int
    end_sample: int
    slice_positions: list[int]


class DisagreementOut(BaseModel):
    slice_position: int
    option_a: ProvenanceOut
    option_b: ProvenanceOut


class TrailerResolutionOut(BaseModel):
    reason: str | None = None
    unmatched_slice_positions: list[int] = []
    ambiguous_slice_positions: Annotated[
        list[int],
        Field(
            description=(
                "Slices that had more than one raw exact match. They are "
                "only blocking when the minimum-segment assignment is not "
                "unique; see disagreement for the concrete conflict."
            ),
        ),
    ] = []
    disagreement: DisagreementOut | None = None
    segment_count: int = 0
    edit_sheet: list[EditSegmentOut] = []
    slices: list[TrailerSliceResolutionOut] = []


class TrailerOrderOut(BaseModel):
    id: str
    original_filename: str
    sha256: str
    frame_count: int
    duration_seconds: float
    file_size: int
    cuts: list[int]
    status: Annotated[
        str,
        Field(
            description=(
                "resolved = unique minimum-segment edit sheet available; "
                "unresolved = a slice is missing/ambiguous; confirmed = a "
                "draft programme has been created"
            )
        ),
    ]
    created_at: str
    confirmed_at: str | None
    programme_id: str | None
    programme_title: str | None
    slices: list[TrailerSliceOut]
    candidates: list[TrailerCandidateOut]
    resolution: TrailerResolutionOut


class TrailerConfirmOut(BaseModel):
    order_id: str
    status: str
    programme_id: str
    idempotent_retry: bool
