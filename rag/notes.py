"""Pryce's own notes, copied from the notes service in passages and found by meaning."""

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field

import httpx

from core.config import get_config
from core.database import get_pool
from rag.embedder import embed_documents, embed_query
from rag.pipeline import EMBED_BATCH
from rag.reranker import rerank
from rag.retriever import Chunk

logger = logging.getLogger(__name__)

SYNC_SECONDS = 60
FIRST_RETRY_SECONDS = 60
LONGEST_RETRY_SECONDS = 3600
LIST_PAGE = 200
PASSAGE_CHARS = 900
TITLE_CHARS = 120
CANDIDATES = 40
PASSAGES_PER_NOTE = 8
MIN_SCORE = 0.38
MOST_NOTES = 5
LINE_CHARS = 200
SEARCHES_KEPT = 100

_FORMAT = 1
_PARAGRAPH = re.compile(r"\n\s*\n|\n(?=#)")


@dataclass(frozen=True)
class Failure:
    mark: str
    wait: float
    until: float


@dataclass
class State:
    copied: bool = False
    failures: dict[str, Failure] = field(default_factory=dict)
    searches: dict[tuple[str, str], list["FoundNote"]] = field(default_factory=dict)


_state = State()


@dataclass(frozen=True)
class Passage:
    body: str
    from_page: bool = False


@dataclass(frozen=True)
class FoundNote:
    path: str
    line: str
    from_page: bool
    score: float


def split(text: str) -> list[str]:
    """Join a note's paragraphs into passages, cutting a paragraph too long for one."""
    passages: list[str] = []
    held = ""
    for part in _PARAGRAPH.split(text):
        paragraph = part.strip()
        if held and len(held) + len(paragraph) > PASSAGE_CHARS:
            passages.append(held)
            held = ""
        while len(paragraph) > PASSAGE_CHARS * 1.6:
            space = paragraph.rfind(" ", 0, PASSAGE_CHARS)
            cut = space if space > PASSAGE_CHARS // 4 else PASSAGE_CHARS
            passages.append(paragraph[:cut])
            paragraph = paragraph[cut:].strip()
        held = f"{held}\n{paragraph}".strip()
    return [*passages, held] if held else passages


def _pages(card: dict) -> list[str]:
    """Return what each page a note links to is called and says of itself."""
    pages = ("\n".join(filter(None, (link.get("title"), link.get("line")))) for link in card.get("links") or [])
    return [page for page in pages if page]


def _mark(card: dict) -> str:
    """Return a digest that changes when anything read from a note does."""
    read = [_FORMAT, card["version"], card.get("topic"), card["title"], card.get("image_text"), _pages(card)]
    return hashlib.sha256(json.dumps(read).encode()).hexdigest()


def _storable(text: str) -> str:
    """Drop the NUL characters Postgres refuses in text."""
    return text.replace("\x00", "")


def _head(card: dict) -> str:
    title = card["title"][:TITLE_CHARS]
    return f"{card['topic']}: {title}" if card.get("topic") else title


def _passages(card: dict, text: str) -> list[Passage]:
    own = [Passage(_storable(body)) for body in split(text) + split(card.get("image_text") or "")]
    return own + [Passage(_storable(page), from_page=True) for page in _pages(card)] or [Passage("")]


def _vector(embedding: list[float]) -> str:
    return f"[{','.join(map(str, embedding))}]"


async def _get(client: httpx.AsyncClient, path: str, params: dict) -> dict:
    config = get_config()
    response = await client.get(
        f"{config.api_gateway_url.rstrip('/')}/vault{path}",
        params=params,
        headers={"X-API-Key": config.api_gateway_key},
    )
    response.raise_for_status()
    return response.json()


async def _listed(client: httpx.AsyncClient) -> dict[str, dict]:
    """Return every note of Pryce's by path; raises when the list changed between its pages."""
    cards: dict[str, dict] = {}
    totals = set()
    offset = 0
    while not totals or offset < max(totals):
        params = {"folder": ["inbox", "notes"], "limit": LIST_PAGE, "offset": offset}
        page = await _get(client, "/notes", params)
        cards |= {card["path"]: card for card in page["notes"]}
        totals.add(page["total"])
        offset += LIST_PAGE
    if totals != {len(cards)}:
        msg = f"The notes changed while they were listed ({len(cards)} of {totals})"
        raise RuntimeError(msg)
    return cards


async def _keep(client: httpx.AsyncClient, card: dict, mark: str) -> None:
    """Replace what is held of one note."""
    path, head = card["path"], _storable(_head(card))
    text = (await _get(client, "/note", {"path": path}))["text"]
    passages = _passages(card, text)
    embeddings: list[list[float]] = []
    for start in range(0, len(passages), EMBED_BATCH):
        batch = passages[start : start + EMBED_BATCH]
        embeddings.extend(await embed_documents([f"{head}\n{p.body}" for p in batch]))
    rows = [
        (path, piece, mark, head, passage.body, passage.from_page, _vector(embedding))
        for piece, (passage, embedding) in enumerate(zip(passages, embeddings, strict=True))
    ]
    async with get_pool().acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM note_passages WHERE path = $1", path)
        await conn.executemany(
            """
            INSERT INTO note_passages (path, piece, mark, head, body, from_page, embedding)
            VALUES ($1, $2, $3, $4, $5, $6, $7::vector)
            """,
            rows,
        )
    _state.searches = {}


async def _try_to_keep(client: httpx.AsyncClient, card: dict, mark: str) -> None:
    """Replace what is held of one note, waiting longer after each failure of the same text."""
    path = card["path"]
    failure = _state.failures.get(path)
    if failure and failure.mark != mark:
        failure = None
    if failure and time.monotonic() < failure.until:
        return
    try:
        await _keep(client, card, mark)
        _state.failures.pop(path, None)
    except Exception as exc:
        wait = min(failure.wait * 2, LONGEST_RETRY_SECONDS) if failure else FIRST_RETRY_SECONDS
        _state.failures[path] = Failure(mark, wait, time.monotonic() + wait)
        logger.warning("A note could not be read for search by meaning: %s", type(exc).__name__)


async def sync() -> None:
    """Bring what is held in step with the notes: new, changed, moved and deleted ones."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        cards = await _listed(client)
        rows = await get_pool().fetch("SELECT DISTINCT path, mark FROM note_passages")
        held = {row["path"]: row["mark"] for row in rows}
        gone = [path for path in held if path not in cards]
        if gone and cards:
            await get_pool().execute("DELETE FROM note_passages WHERE path = ANY($1::text[])", gone)
            _state.searches = {}
        for path, card in cards.items():
            mark = _mark(card)
            if held.get(path) != mark:
                await _try_to_keep(client, card, mark)
    _state.copied = await get_pool().fetchval("SELECT EXISTS (SELECT 1 FROM note_passages)")


def ready() -> bool:
    """Return whether the notes were gone through since the start and any are held."""
    return _state.copied


async def run_forever() -> None:
    """Keep the notes in step for as long as the service runs."""
    while True:
        try:
            await sync()
        except Exception as exc:
            logger.warning("Notes were not brought up to date: %s", type(exc).__name__)
        await asyncio.sleep(SYNC_SECONDS)


def _short(line: str) -> str:
    return line if len(line) <= LINE_CHARS else line[: LINE_CHARS - 1].rstrip() + "…"


async def _telling_lines(query: str, chunks: list[Chunk]) -> dict[str, str]:
    """Return, by chunk id, the line of each chunk's text that fits the search best."""
    lines = [
        Chunk(id=chunk.id, content=line.strip(), filename=chunk.filename, drive_file_id="", chunk_index=0)
        for chunk in chunks
        for line in chunk.content.split("\n")[1:]
        if line.strip()
    ]
    best: dict[str, str] = {}
    for line in await rerank(query, lines, top_k=len(lines)):
        best.setdefault(line.id, _short(line.content))
    return best


async def find(query: str, topic: str = "") -> list[FoundNote]:
    """Return the notes closest in meaning, best first; empty when none is close enough."""
    searches = _state.searches
    if (query, topic) not in searches:
        found = await _find(query, topic)
        if len(searches) >= SEARCHES_KEPT:
            searches.clear()
        searches[query, topic] = found
    return searches[query, topic]


async def _find(query: str, topic: str) -> list[FoundNote]:
    rows = await get_pool().fetch(
        """
        SELECT path, piece, head, body, from_page
        FROM (
            SELECT *, embedding <=> $1::vector AS far,
                   row_number() OVER (PARTITION BY path ORDER BY embedding <=> $1::vector) AS nth
            FROM note_passages
            WHERE $2 = '' OR starts_with(lower(path), lower('notes/' || $2 || '/'))
        ) AS ranked
        WHERE nth <= $4
        ORDER BY far
        LIMIT $3
        """,
        _vector(await embed_query(query)),
        topic,
        CANDIDATES,
        PASSAGES_PER_NOTE,
    )
    from_page = {f"{row['path']}#{row['piece']}": row["from_page"] for row in rows}
    chunks = [
        Chunk(
            id=f"{row['path']}#{row['piece']}",
            content=f"{row['head']}\n{row['body']}",
            filename=row["path"],
            drive_file_id="",
            chunk_index=row["piece"],
        )
        for row in rows
    ]
    best: dict[str, Chunk] = {}
    for chunk in await rerank(query, chunks, top_k=CANDIDATES):
        if chunk.rerank_score >= MIN_SCORE:
            best.setdefault(chunk.filename, chunk)
    kept = list(best.values())[:MOST_NOTES]
    lines = await _telling_lines(query, kept)
    return [
        FoundNote(chunk.filename, lines.get(chunk.id, ""), from_page[chunk.id], chunk.rerank_score) for chunk in kept
    ]
