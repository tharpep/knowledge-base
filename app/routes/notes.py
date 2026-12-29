"""Search over Pryce's own notes by meaning."""

import logging

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from core.config import get_config
from rag import notes

logger = logging.getLogger(__name__)

router = APIRouter()


class NotesSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    topic: str = Field(default="", max_length=40)


class FoundNote(BaseModel):
    path: str
    line: str
    from_page: bool
    score: float


class NotesSearchResponse(BaseModel):
    notes: list[FoundNote]


@router.post("/kb/notes/search", response_model=NotesSearchResponse)
async def search_notes(body: NotesSearchRequest) -> NotesSearchResponse:
    """Return the notes closest in meaning; 503 while switched off or still copying the notes."""
    if not get_config().notes_search_enabled:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Search by meaning is off")
    if not notes.ready():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="The notes are still being copied")
    query = body.query.strip()
    if not query:
        return NotesSearchResponse(notes=[])
    try:
        found = await notes.find(query, body.topic.strip())
    except Exception as exc:
        logger.error("Notes search by meaning failed: %s", type(exc).__name__)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail="Search by meaning failed") from exc
    return NotesSearchResponse(notes=[FoundNote(**vars(note)) for note in found])
