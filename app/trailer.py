"""Trailer reconstruction orders.

An externally produced trailer is uploaded (never entering the recording
library), cut into at most twelve slices at operator-supplied sample
positions, and matched byte-for-byte against at most six licensed candidate
windows whose combined length stays within sixty seconds.  Only audio frames
inside the filled windows of recordings that are still licensed are read.

A resolved order carries an edit sheet of minimum-segment, uniquely sourced
recording ranges.  Confirming an order with its id and a programme name
creates an ordinary draft programme; confirmation is refused if any cited
recording was withdrawn in the meantime, and a repeated confirmation returns
the original draft id even if a recording is revoked afterwards.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import matching
from .db import Database
from .errors import ConflictError, NotFoundError, StorageError, ValidationError
from .matching import (
    MAX_CANDIDATE_FRAMES,
    MAX_CANDIDATES,
    MAX_SLICES,
    MAX_TRAILER_FRAMES,
    Provenance,
    SliceMatch,
)
from .service import ArchiveService, SelectionInput, utcnow
from .storage import TrailerStorage
from .wav import BLOCK_ALIGN, parse_wav_path


@dataclass(frozen=True)
class CandidateInput:
    recording_id: str
    start_sample: int
    end_sample: int


class TrailerService:
    def __init__(
        self,
        db: Database,
        storage: TrailerStorage,
        archive: ArchiveService,
        media_root: Path,
    ):
        self.db = db
        self.storage = storage
        self.archive = archive
        self.media_root = Path(media_root)

    # ------------------------------------------------------------------
    # Order creation
    # ------------------------------------------------------------------
    def create_order(
        self,
        upload,
        filename: str,
        cuts: list[int],
        candidates: list[CandidateInput],
    ) -> dict:
        cuts = [int(c) for c in cuts]
        self._validate_cuts(cuts)
        self._validate_candidates(candidates)

        relative_path, sha256, uploaded_bytes, info = self.storage.store_upload(
            upload
        )
        if info.frame_count > MAX_TRAILER_FRAMES:
            self.storage.delete(relative_path)
            raise ValidationError(
                "trailer must be at most 30 seconds long "
                f"({MAX_TRAILER_FRAMES} frames at 48 kHz)",
                details={"frame_count": info.frame_count},
            )
        if any(cut >= info.frame_count for cut in cuts):
            self.storage.delete(relative_path)
            raise ValidationError(
                "every cut sample must be strictly inside the trailer",
                details={
                    "frame_count": info.frame_count,
                    "cuts": cuts,
                },
            )

        boundaries = [0, *cuts, info.frame_count]
        slices = [
            (boundaries[i], boundaries[i + 1])
            for i in range(len(boundaries) - 1)
        ]

        order_id = uuid.uuid4().hex
        created_at = utcnow()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO trailer_orders (
                    id, original_filename, relative_path, sha256,
                    frame_count, file_size, cuts, status, resolution,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'unresolved', '{}', ?)
                """,
                (
                    order_id,
                    filename or "trailer.wav",
                    relative_path,
                    sha256,
                    info.frame_count,
                    uploaded_bytes,
                    json.dumps(cuts),
                    created_at,
                ),
            )
            for position, (start, end) in enumerate(slices):
                conn.execute(
                    "INSERT INTO trailer_slices (order_id, position, "
                    "start_sample, end_sample) VALUES (?, ?, ?, ?)",
                    (order_id, position, start, end),
                )
            for position, candidate in enumerate(candidates):
                conn.execute(
                    "INSERT INTO trailer_order_candidates (order_id, "
                    "position, recording_id, start_sample, end_sample) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        order_id,
                        position,
                        candidate.recording_id,
                        candidate.start_sample,
                        candidate.end_sample,
                    ),
                )

        self._match(order_id)
        return self.get_order(order_id)

    @staticmethod
    def _validate_cuts(cuts: list[int]) -> None:
        if len(cuts) > MAX_SLICES - 1:
            raise ValidationError(
                f"a trailer can be cut into at most {MAX_SLICES} slices "
                f"({MAX_SLICES - 1} internal cut points)"
            )
        if any(cut <= 0 for cut in cuts):
            raise ValidationError("cut sample numbers must be positive")
        if cuts != sorted(cuts) or len(set(cuts)) != len(cuts):
            raise ValidationError("cut sample numbers must be strictly increasing")

    def _validate_candidates(self, candidates: list[CandidateInput]) -> None:
        if not 1 <= len(candidates) <= MAX_CANDIDATES:
            raise ValidationError(
                f"provide between 1 and {MAX_CANDIDATES} candidate windows"
            )
        recording_ids = [candidate.recording_id for candidate in candidates]
        if len(set(recording_ids)) != len(recording_ids):
            raise ValidationError(
                "each source recording may have only one candidate window"
            )
        total_frames = 0
        with self.db.read() as conn:
            for candidate in candidates:
                row = conn.execute(
                    "SELECT id, frame_count, revoked_at FROM recordings "
                    "WHERE id = ?",
                    (candidate.recording_id,),
                ).fetchone()
                if row is None:
                    raise NotFoundError(
                        f"recording {candidate.recording_id!r} was not found"
                    )
                if row["revoked_at"] is not None:
                    raise ConflictError(
                        f"recording {candidate.recording_id!r} has been "
                        "revoked; its frames are not licensed"
                    )
                start, end = candidate.start_sample, candidate.end_sample
                if start < 0 or end <= start:
                    raise ValidationError(
                        "candidate windows must be non-empty half-open "
                        "sample ranges"
                    )
                if end > int(row["frame_count"]):
                    raise ValidationError(
                        "candidate window exceeds recording length",
                        details={
                            "recording_id": candidate.recording_id,
                            "frame_count": row["frame_count"],
                        },
                    )
                total_frames += end - start
        if total_frames > MAX_CANDIDATE_FRAMES:
            raise ValidationError(
                "candidate windows must together span at most 60 seconds "
                f"({MAX_CANDIDATE_FRAMES} frames)",
                details={"total_frames": total_frames},
            )

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------
    def _match(self, order_id: str) -> matching.Resolution:
        with self.db.read() as conn:
            order = conn.execute(
                "SELECT * FROM trailer_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise NotFoundError(f"trailer order {order_id!r} was not found")
            slice_rows = conn.execute(
                "SELECT * FROM trailer_slices WHERE order_id = ? "
                "ORDER BY position",
                (order_id,),
            ).fetchall()
            candidate_rows = conn.execute(
                "SELECT c.*, r.relative_path, r.revoked_at, r.data_offset, "
                "r.block_align, r.frame_count AS recording_frames "
                "FROM trailer_order_candidates c "
                "JOIN recordings r ON r.id = c.recording_id "
                "WHERE c.order_id = ? ORDER BY c.position",
                (order_id,),
            ).fetchall()

            trailer_path = self._resolve(order["relative_path"])
            trailer_info = self._wav_info(trailer_path)
            trailer_bytes = self._read_pcm(
                trailer_path,
                offset=trailer_info.data_offset,
                length=int(order["frame_count"]) * BLOCK_ALIGN,
            )

            # Only licensed recordings are opened, and only the frames inside
            # each filled candidate window are read.
            windows: list[dict] = []
            for candidate in candidate_rows:
                if candidate["revoked_at"] is not None:
                    continue
                start = int(candidate["start_sample"])
                end = int(candidate["end_sample"])
                length = (end - start) * BLOCK_ALIGN
                source_path = self._resolve(candidate["relative_path"])
                byte_offset = (
                    int(candidate["data_offset"]) + start * BLOCK_ALIGN
                )
                pcm = self._read_pcm(source_path, byte_offset, length)
                windows.append(
                    {
                        "recording_id": candidate["recording_id"],
                        "window_start": start,
                        "pcm": pcm,
                    }
                )

            slice_matches: list[SliceMatch] = []
            for row in slice_rows:
                start = int(row["start_sample"])
                end = int(row["end_sample"])
                needle = trailer_bytes[
                    start * BLOCK_ALIGN : end * BLOCK_ALIGN
                ]
                options: list[Provenance] = []
                for window in windows:
                    offsets = matching.find_exact_matches(
                        needle,
                        window["pcm"],
                        window_start_sample=window["window_start"],
                        slice_frames=end - start,
                    )
                    for sample in offsets:
                        options.append(
                            Provenance(
                                recording_id=window["recording_id"],
                                start_sample=sample,
                                end_sample=sample + (end - start),
                            )
                        )
                slice_matches.append(
                    SliceMatch(
                        position=int(row["position"]),
                        trailer_start_sample=start,
                        trailer_end_sample=end,
                        options=tuple(options),
                    )
                )

        resolution = matching.resolve_slices(slice_matches)
        self._persist_resolution(order_id, resolution)
        return resolution

    @staticmethod
    def _read_pcm(path: Path, offset: int, length: int) -> bytes:
        try:
            with open(path, "rb") as fp:
                fp.seek(offset)
                payload = fp.read(length)
        except FileNotFoundError as exc:
            raise StorageError(f"media file is missing: {path.name}") from exc
        if len(payload) != length:
            raise StorageError(
                f"media file {path.name} is shorter than the requested range"
            )
        return payload

    def _persist_resolution(
        self, order_id: str, resolution: matching.Resolution
    ) -> None:
        payload = {
            "reason": resolution.reason,
            "unmatched_slice_positions": resolution.unmatched_slice_positions,
            "ambiguous_slice_positions": resolution.ambiguous_slice_positions,
            "disagreement": resolution.disagreement,
            "segment_count": resolution.segment_count,
            "edit_sheet": [
                {
                    "recording_id": segment.recording_id,
                    "start_sample": segment.start_sample,
                    "end_sample": segment.end_sample,
                    "slice_positions": list(segment.slice_positions),
                }
                for segment in resolution.edit_sheet
            ],
            "slices": [
                {
                    "position": slice_match.position,
                    "trailer_start_sample": slice_match.trailer_start_sample,
                    "trailer_end_sample": slice_match.trailer_end_sample,
                    "options": [
                        {
                            "recording_id": option.recording_id,
                            "start_sample": option.start_sample,
                            "end_sample": option.end_sample,
                        }
                        for option in slice_match.options
                    ],
                }
                for slice_match in resolution.slices
            ],
        }
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE trailer_orders SET status = ?, resolution = ? "
                "WHERE id = ?",
                (resolution.status, json.dumps(payload), order_id),
            )

    # ------------------------------------------------------------------
    # Confirmation
    # ------------------------------------------------------------------
    def confirm_order(self, order_id: str, programme_title: str) -> dict:
        if not programme_title or not programme_title.strip():
            raise ValidationError("programme name must be a non-empty string")
        with self.db.transaction() as conn:
            order = conn.execute(
                "SELECT * FROM trailer_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise NotFoundError(
                    f"trailer order {order_id!r} was not found"
                )

            if order["status"] == "confirmed":
                programme_id = order["programme_id"]
                programme = conn.execute(
                    "SELECT id FROM programmes WHERE id = ?", (programme_id,)
                ).fetchone()
                if programme is None:  # pragma: no cover - data invariant
                    raise StorageError("confirmed order lost its programme")
                return {
                    "order_id": order_id,
                    "status": "confirmed",
                    "programme_id": programme_id,
                    "idempotent_retry": True,
                }

            if order["status"] != "resolved":
                raise ConflictError(
                    "the trailer order has no unique edit sheet; it cannot "
                    "be confirmed"
                )

            resolution = json.loads(order["resolution"])
            selections = [
                SelectionInput(
                    recording_id=segment["recording_id"],
                    start_sample=segment["start_sample"],
                    end_sample=segment["end_sample"],
                )
                for segment in resolution["edit_sheet"]
            ]
            revoked_ids = [
                selection.recording_id
                for selection in selections
                if conn.execute(
                    "SELECT 1 FROM recordings WHERE id = ? "
                    "AND revoked_at IS NOT NULL",
                    (selection.recording_id,),
                ).fetchone()
                is not None
            ]
            if revoked_ids:
                raise ConflictError(
                    "a recording on the edit sheet has been withdrawn since "
                    "the order was resolved; re-check the sources and rebuild "
                    "the order",
                    details={"revoked_recording_ids": sorted(set(revoked_ids))},
                )

            programme_id = uuid.uuid4().hex
            self.archive.insert_draft_programme(
                conn,
                programme_title.strip(),
                selections,
                programme_id=programme_id,
            )
            conn.execute(
                "UPDATE trailer_orders SET status = 'confirmed', "
                "programme_id = ?, programme_title = ?, confirmed_at = ? "
                "WHERE id = ?",
                (
                    programme_id,
                    programme_title.strip(),
                    utcnow(),
                    order_id,
                ),
            )
        return {
            "order_id": order_id,
            "status": "confirmed",
            "programme_id": programme_id,
            "idempotent_retry": False,
        }

    # ------------------------------------------------------------------
    # Read models
    # ------------------------------------------------------------------
    def list_orders(self) -> list[dict]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id FROM trailer_orders ORDER BY created_at DESC, id"
            ).fetchall()
        return [self.get_order(row["id"]) for row in rows]

    def get_order(self, order_id: str) -> dict:
        with self.db.read() as conn:
            order = conn.execute(
                "SELECT * FROM trailer_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise NotFoundError(
                    f"trailer order {order_id!r} was not found"
                )
            slices = conn.execute(
                "SELECT * FROM trailer_slices WHERE order_id = ? "
                "ORDER BY position",
                (order_id,),
            ).fetchall()
            candidates = conn.execute(
                "SELECT c.position, c.recording_id, c.start_sample, "
                "c.end_sample, r.original_filename, r.revoked_at "
                "FROM trailer_order_candidates c "
                "JOIN recordings r ON r.id = c.recording_id "
                "WHERE c.order_id = ? ORDER BY c.position",
                (order_id,),
            ).fetchall()
        resolution = json.loads(order["resolution"])
        return {
            "id": order["id"],
            "original_filename": order["original_filename"],
            "sha256": order["sha256"],
            "frame_count": order["frame_count"],
            "duration_seconds": order["frame_count"] / 48_000,
            "file_size": order["file_size"],
            "cuts": json.loads(order["cuts"]),
            "status": order["status"],
            "created_at": order["created_at"],
            "confirmed_at": order["confirmed_at"],
            "programme_id": order["programme_id"],
            "programme_title": order["programme_title"],
            "slices": [
                {
                    "position": row["position"],
                    "start_sample": row["start_sample"],
                    "end_sample": row["end_sample"],
                }
                for row in slices
            ],
            "candidates": [
                {
                    "position": row["position"],
                    "recording_id": row["recording_id"],
                    "original_filename": row["original_filename"],
                    "start_sample": row["start_sample"],
                    "end_sample": row["end_sample"],
                    "revoked": row["revoked_at"] is not None,
                }
                for row in candidates
            ],
            "resolution": resolution,
        }

    def _resolve(self, relative_path: str) -> Path:
        candidate = (self.media_root / relative_path).resolve()
        root = self.media_root.resolve()
        if candidate != root and root not in candidate.parents:
            raise StorageError("media path escapes the media root")
        return candidate

    @staticmethod
    def _wav_info(path: Path):
        return parse_wav_path(path)
