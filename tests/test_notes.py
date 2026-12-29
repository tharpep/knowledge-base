import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from rag import notes
from rag.retriever import Chunk

NOW = {"at": 0.0}


@pytest.fixture(autouse=True)
def state(monkeypatch):
    """A fresh memory of failures and searches for each test."""
    fresh = notes.State()
    monkeypatch.setattr(notes, "_state", fresh)
    return fresh


def card(path, *, version="1", title="A title", topic="Trips", links=(), image_text=None):
    return {
        "path": path,
        "version": version,
        "title": title,
        "topic": topic,
        "links": list(links),
        "image_text": image_text,
    }


@pytest.fixture
def vault(monkeypatch, fake_pool, config):
    """The gateway's notes, a fake embedder and what each was asked."""
    monkeypatch.setattr(config, "api_gateway_url", "http://gateway.test")
    monkeypatch.setattr(config, "api_gateway_key", "key")
    monkeypatch.setattr(notes.time, "monotonic", lambda: NOW["at"])

    class Vault:
        def __init__(self):
            self.cards, self.texts, self.embedded, self.asked, self.total = [], {}, [], [], None

    state = Vault()

    def answer(request):
        assert request.headers["x-api-key"] == "key"
        params = request.url.params
        state.asked.append((request.url.path, params))
        if request.url.path == "/vault/note":
            return httpx.Response(200, json={"text": state.texts[params["path"]]})
        start, size = int(params["offset"]), int(params["limit"])
        total = len(state.cards) if state.total is None else state.total
        return httpx.Response(200, json={"notes": state.cards[start : start + size], "total": total})

    real = httpx.AsyncClient
    monkeypatch.setattr(notes.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw))

    async def embed(texts):
        state.embedded.append(texts)
        return [[0.5, 1.0] for _ in texts]

    monkeypatch.setattr(notes, "embed_documents", embed)
    return state


def held(*cards):
    return [{"path": c["path"], "mark": notes._mark(c)} for c in cards]


def inserted(pool):
    return [row for m, _, args in pool.conn.calls if m == "executemany" for row in args[0]]


def test_split_joins_short_paragraphs_and_keeps_every_word():
    text = "# One\n\nfirst\n\nsecond\n\n" + "word " * 700
    passages = notes.split(text)
    assert passages[0] == "# One\nfirst\nsecond"
    assert max(map(len, passages)) <= notes.PASSAGE_CHARS * 1.6
    assert " ".join(passages).split() == text.split()


@pytest.mark.parametrize("text", ["", "  \n\n ", "x" * 5000])
def test_split_takes_empty_text_and_text_without_spaces(text):
    assert "".join(notes.split(text)) == text.strip()


async def test_a_new_note_is_kept_with_its_pages_and_image_text(vault, fake_pool):
    page = {"url": "http://a.test", "title": "A backpack", "line": "Carry on"}
    vault.cards = [
        card("notes/Trips/a.md", links=[page, {"url": "b", "title": None, "line": None}], image_text="gate 4")
    ]
    vault.texts = {"notes/Trips/a.md": "pack light"}
    await notes.sync()
    assert vault.asked[0][1].get_list("folder") == ["inbox", "notes"]
    assert vault.embedded == [
        ["Trips: A title\npack light", "Trips: A title\ngate 4", "Trips: A title\nA backpack\nCarry on"]
    ]
    rows = inserted(fake_pool)
    assert [(r[1], r[4], r[5]) for r in rows] == [
        (0, "pack light", False),
        (1, "gate 4", False),
        (2, "A backpack\nCarry on", True),
    ]
    assert rows[0][6] == "[0.5,1.0]"


async def test_an_empty_note_is_kept_by_its_title(vault, fake_pool):
    vault.cards = [card("inbox/a.md", topic=None)]
    vault.texts = {"inbox/a.md": ""}
    await notes.sync()
    assert vault.embedded == [["A title\n"]]


async def test_only_changed_notes_are_read_again(vault, fake_pool):
    same, before = card("notes/T/same.md"), card("notes/T/edited.md")
    vault.cards = [same, card("notes/T/edited.md", version="2")]
    vault.texts = {"notes/T/edited.md": "new words"}
    fake_pool.conn.responses["fetch"].append(held(same, before))
    await notes.sync()
    assert [p.get("path") for url, p in vault.asked if url == "/vault/note"] == ["notes/T/edited.md"]
    assert {r[0] for r in inserted(fake_pool)} == {"notes/T/edited.md"}


async def test_a_page_opened_later_is_read_without_an_edit(vault, fake_pool):
    url = {"url": "http://a.test", "title": None, "line": None}
    before = card("inbox/a.md", links=[url])
    vault.cards = [card("inbox/a.md", links=[url | {"title": "Opened"}])]
    vault.texts = {"inbox/a.md": "http://a.test"}
    fake_pool.conn.responses["fetch"].append(held(before))
    await notes.sync()
    assert "Opened" in vault.embedded[0][-1]


async def test_a_moved_note_leaves_its_old_place_and_a_deleted_one_goes(vault, fake_pool):
    vault.cards = [card("notes/T/a.md")]
    vault.texts = {"notes/T/a.md": "x"}
    fake_pool.conn.responses["fetch"].append(held(card("inbox/a.md"), card("inbox/gone.md")))
    await notes.sync()
    deleted = [args[0] for m, sql, args in fake_pool.conn.calls if "ANY" in sql]
    assert deleted == [["inbox/a.md", "inbox/gone.md"]]
    assert inserted(fake_pool)[0][0] == "notes/T/a.md"


async def test_every_page_of_the_list_is_read(vault, fake_pool, monkeypatch):
    monkeypatch.setattr(notes, "LIST_PAGE", 2)
    vault.cards = [card(f"inbox/{n}.md") for n in range(5)]
    fake_pool.conn.responses["fetch"].append(held(*vault.cards))
    await notes.sync()
    assert [p["offset"] for _, p in vault.asked] == ["0", "2", "4"]
    assert not [s for s in fake_pool.conn.sql() if "DELETE" in s]


async def test_a_list_that_changed_meanwhile_deletes_nothing(vault, fake_pool):
    vault.cards, vault.total = [card("inbox/a.md")], 2
    with pytest.raises(RuntimeError):
        await notes.sync()
    assert fake_pool.conn.calls == []
    assert not notes.ready()


async def test_a_note_deleted_between_pages_is_noticed(vault, fake_pool, monkeypatch):
    monkeypatch.setattr(notes, "LIST_PAGE", 2)
    vault.cards = [card(f"inbox/{n}.md") for n in range(5)]
    real = notes._get

    async def get(client, path, params):
        page = await real(client, path, params)
        if params["offset"] == 0:
            del vault.cards[0]
        return page

    monkeypatch.setattr(notes, "_get", get)
    with pytest.raises(RuntimeError):
        await notes.sync()
    assert fake_pool.conn.calls == []


async def test_an_empty_list_deletes_nothing(vault, fake_pool):
    fake_pool.conn.responses["fetch"].append(held(card("inbox/a.md")))
    await notes.sync()
    assert not [s for s in fake_pool.conn.sql() if "DELETE" in s]


async def test_characters_postgres_refuses_are_dropped(vault, fake_pool):
    vault.cards = [card("inbox/a.md", title="A\x00B")]
    vault.texts = {"inbox/a.md": "one\x00two"}
    await notes.sync()
    assert "\x00" not in str(inserted(fake_pool)[0])
    assert inserted(fake_pool)[0][3:5] == ("Trips: AB", "onetwo")


async def test_a_note_that_fails_waits_and_does_not_stop_the_others(vault, fake_pool):
    vault.cards = [card("inbox/bad.md"), card("inbox/good.md")]
    vault.texts = {"inbox/good.md": "x"}
    NOW["at"] = 100.0
    await notes.sync()
    assert {r[0] for r in inserted(fake_pool)} == {"inbox/good.md"}

    def reads():
        return sum(p.get("path") == "inbox/bad.md" for _, p in vault.asked)

    await notes.sync()
    assert reads() == 1
    vault.cards[0] = card("inbox/bad.md", version="2")
    await notes.sync()
    assert reads() == 2
    for wait, seen in ((60, 3), (60, 3), (60, 4)):
        NOW["at"] += wait
        await notes.sync()
        assert reads() == seen


@pytest.mark.parametrize("held_any", [True, False])
async def test_a_copy_that_holds_nothing_is_not_ready(vault, fake_pool, held_any):
    fake_pool.conn.responses["fetchval"].append(held_any)
    await notes.sync()
    assert notes.ready() is held_any


ROWS = [
    {"path": "notes/T/a.md", "piece": 0, "head": "T: A", "body": "far\nnear line", "from_page": False},
    {"path": "notes/T/a.md", "piece": 1, "head": "T: A", "body": "weaker", "from_page": False},
    {"path": "inbox/b.md", "piece": 0, "head": "B", "body": "A page " + "w" * 300, "from_page": True},
    {"path": "inbox/c.md", "piece": 0, "head": "C", "body": "unrelated", "from_page": False},
]


@pytest.fixture
def ranked(monkeypatch, fake_pool):
    """Score each text by the first of these words it holds."""
    scores = {"near line": 0.9, "A page": 0.6, "weaker": 0.5, "far": 0.1}
    fake_pool.conn.responses["fetch"].append(ROWS)

    async def embed(_text):
        return [1.0]

    async def rerank(_query, chunks: list[Chunk], top_k):
        for c in chunks:
            c.rerank_score = next((s for word, s in scores.items() if word in c.content), 0.2)
        return sorted(chunks, key=lambda c: -c.rerank_score)[:top_k]

    monkeypatch.setattr(notes, "embed_query", embed)
    monkeypatch.setattr(notes, "rerank", rerank)
    return scores


async def test_find_returns_each_close_note_once_with_its_telling_line(ranked):
    found = await notes.find("q")
    assert [(f.path, f.from_page, f.score) for f in found] == [
        ("notes/T/a.md", False, 0.9),
        ("inbox/b.md", True, 0.6),
    ]
    assert found[0].line == "near line"
    assert len(found[1].line) == notes.LINE_CHARS


async def test_find_returns_nothing_when_nothing_is_close(ranked):
    ranked.clear()
    assert await notes.find("q") == []


async def test_find_shows_at_most_five_notes(ranked, fake_pool):
    many = [{**ROWS[1], "path": f"inbox/{n}.md"} for n in range(9)]
    fake_pool.conn.responses["fetch"] = [many]
    assert len(await notes.find("q")) == notes.MOST_NOTES


async def test_find_looks_in_one_topic_and_takes_few_passages_of_each_note(ranked, fake_pool):
    await notes.find("q", "Trips")
    [(_, sql, args)] = fake_pool.conn.calls
    assert args == ("[1.0]", "Trips", notes.CANDIDATES, notes.PASSAGES_PER_NOTE)
    assert "starts_with(lower(path), lower('notes/' || $2 || '/'))" in sql
    assert "ORDER BY far" in sql


async def test_the_same_search_is_answered_from_memory_until_a_note_changes(ranked, vault, fake_pool):
    first = await notes.find("q")
    assert await notes.find("q") == first
    assert len(fake_pool.conn.calls) == 1
    vault.cards, vault.texts = [card("inbox/new.md")], {"inbox/new.md": "x"}
    await notes.sync()
    fake_pool.conn.responses["fetch"].append(ROWS[:1])
    assert len(await notes.find("q")) == 1


async def test_a_note_changed_during_a_search_is_not_hidden_by_it(ranked, state, monkeypatch):
    real = notes.embed_query

    async def embed(text):
        state.searches = {}
        return await real(text)

    monkeypatch.setattr(notes, "embed_query", embed)
    await notes.find("q")
    assert state.searches == {}


async def test_searches_kept_in_memory_are_bounded(ranked, state, monkeypatch):
    monkeypatch.setattr(notes, "SEARCHES_KEPT", 2)
    for query in "abc":
        await notes.find(query)
    assert len(state.searches) == 1


@pytest.fixture
def http(config, state):
    state.copied = True
    return TestClient(main.create_app())


def test_a_search_before_the_first_copy_is_refused(http, state):
    state.copied = False
    assert http.post("/v1/kb/notes/search", json={"query": "bag"}).status_code == 503


def test_the_route_answers_what_was_found(http, monkeypatch):
    async def find(query, topic):
        assert (query, topic) == ("bag", "Trips")
        return [notes.FoundNote("inbox/a.md", "a line", True, 0.5)]

    monkeypatch.setattr(notes, "find", find)
    r = http.post("/v1/kb/notes/search", json={"query": " bag ", "topic": "Trips"})
    assert r.json() == {"notes": [{"path": "inbox/a.md", "line": "a line", "from_page": True, "score": 0.5}]}


@pytest.mark.parametrize(("on", "query", "status"), [(False, "bag", 503), (True, "  ", 200)])
def test_nothing_is_sent_when_off_or_blank(http, monkeypatch, config, *, on, query, status):
    async def find(*_):
        raise AssertionError

    monkeypatch.setattr(notes, "find", find)
    monkeypatch.setattr(config, "notes_search_enabled", on)
    assert http.post("/v1/kb/notes/search", json={"query": query}).status_code == status


def test_a_failed_search_says_so_without_the_cause(http, monkeypatch):
    async def find(*_):
        msg = "secret"
        raise RuntimeError(msg)

    monkeypatch.setattr(notes, "find", find)
    r = http.post("/v1/kb/notes/search", json={"query": "bag"})
    assert r.status_code == 502
    assert "secret" not in json.dumps(r.json())


@pytest.mark.parametrize(("on", "started"), [(True, 1), (False, 0)])
def test_the_copying_runs_only_while_switched_on(monkeypatch, config, on, started):
    runs = []

    async def nothing():
        return None

    async def forever():
        runs.append(1)

    monkeypatch.setattr(main, "init_pool", nothing)
    monkeypatch.setattr(main, "close_pool", nothing)
    monkeypatch.setattr(main, "keep_notes_in_step", forever)
    monkeypatch.setattr(config, "notes_search_enabled", on)
    monkeypatch.setattr(config, "database_url", "postgresql://x")
    monkeypatch.setattr(config, "api_gateway_url", "http://gateway.test")
    with TestClient(main.app) as client:
        client.get("/openapi.json")
    assert len(runs) == started
