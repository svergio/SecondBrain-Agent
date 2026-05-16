from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class NoteChunk:
    chunk_id: str
    text: str
    source_path: str
    note_title: str
    headings_path: str
    tags: str
    last_modified: float

    def metadata(self) -> dict[str, str | float]:
        return {
            "source_path": self.source_path,
            "note_title": self.note_title,
            "headings_path": self.headings_path,
            "tags": self.tags,
            "last_modified": self.last_modified,
        }


@dataclass(frozen=True)
class RetrievalResult:
    text: str
    source_path: str
    note_title: str
    headings_path: str
    tags: str
    distance: float | None = None
