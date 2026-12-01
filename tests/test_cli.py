"""Unit tests for figshare_upload.cli; no network, database or terminal needed."""

import json

import pytest

from figshare_upload import cli


class FakeColl:
    """Stand-in for the DIS orcid collection."""

    def __init__(self, people):
        self.people = people
        self.queries = []

    def find(self, query):
        self.queries.append(query)
        return self.people


PERSON = {"given": ["Lauren"], "family": ["Acquarole"], "orcid": "0009-0003-5886-7774"}


def test_find_people_by_orcid_and_orcid_url():
    coll = FakeColl([PERSON])
    cli.find_people(coll, "0009-0003-5886-7774")
    cli.find_people(coll, "https://orcid.org/0009-0003-5886-7774")
    assert coll.queries == [{"orcid": "0009-0003-5886-7774"}] * 2


def test_find_people_name_forms():
    coll = FakeColl([])
    cli.find_people(coll, "Lauren Acquarole")
    cli.find_people(coll, "Acquarole, Lauren")
    assert coll.queries[0] == coll.queries[1]
    assert coll.queries[0]["given"]["$regex"] == "^Lauren$"
    assert cli.find_people(coll, "Madonna") == []  # single token is not searchable


def test_find_people_escapes_regex_characters():
    coll = FakeColl([])
    cli.find_people(coll, "A.* B+")
    assert coll.queries[0]["given"]["$regex"] == r"^A\.\*$"


META = {"title": "T", "description": "D", "type": "dataset", "keywords": ["a"],
        "authors": [{"id": 5}], "categories": [3], "license": 1}


def test_build_payload_v2():
    body = cli.build_payload(META, "v2")
    assert body == {"title": "T", "description": "D", "defined_type": "dataset",
                    "tags": ["a"], "authors": [{"id": 5}], "categories": [3], "license": 1}


def test_build_payload_v3_nests_fields_and_uses_licence():
    body = cli.build_payload({**META, "type": 7}, "v3")
    assert body["item_type_id"] == 7
    assert body["fields"]["licence"] == 1 and "license" not in body["fields"]
    assert body["fields"]["keywords"] == ["a"]


def test_build_payload_omits_unset_optional_fields():
    body = cli.build_payload({"title": "T", "description": "D", "type": "dataset",
                              "keywords": ["a"]}, "v2")
    assert set(body) == {"title", "description", "defined_type", "tags"}


def test_load_input_accepts_debug_file_meta(tmp_path):
    path = tmp_path / "in.json"
    path.write_text(json.dumps({"meta": {"title": "X", "bogus": 1}}))
    assert cli.load_input(str(path)) == {"title": "X", "bogus": 1}


def test_load_input_rejects_bad_shapes(tmp_path):
    path = tmp_path / "in.json"
    path.write_text(json.dumps({"keywords": "not-a-list"}))
    with pytest.raises(SystemExit):
        cli.load_input(str(path))
    path.write_text("[1, 2]")
    with pytest.raises(SystemExit):
        cli.load_input(str(path))
    with pytest.raises(SystemExit):
        cli.load_input(str(tmp_path / "missing.json"))


def test_add_author_rejects_unknown_and_records_reason(monkeypatch):
    cli.REJECTED.clear()
    authors, seen = [], set()
    assert not cli.add_author(FakeColl([]), {}, "Nobody Here", authors, seen)
    assert authors == [] and cli.REJECTED[0]["reason"].startswith("not in DIS")


def test_add_author_never_adds_without_figshare_author(monkeypatch):
    cli.REJECTED.clear()
    monkeypatch.setattr(cli, "resolve_figshare_author", lambda person, headers: (None, None))
    authors, seen = [], set()
    assert not cli.add_author(FakeColl([PERSON]), {}, "Lauren Acquarole", authors, seen)
    assert authors == [] and cli.REJECTED[0]["reason"] == "no existing figshare author"
    assert not seen  # may be retried


def test_add_author_dedupes_by_orcid_and_figshare_id(monkeypatch):
    monkeypatch.setattr(cli, "resolve_figshare_author", lambda person, headers: (9, "orcid"))
    authors, seen = [], set()
    coll = FakeColl([PERSON])
    assert cli.add_author(coll, {}, "Lauren Acquarole", authors, seen)
    assert not cli.add_author(coll, {}, "Lauren Acquarole", authors, seen)
    other = dict(PERSON, orcid="0000-0000-0000-0001")
    assert not cli.add_author(FakeColl([other]), {}, "x y", authors, seen)  # same fig id
    assert authors == [{"id": 9}]


def test_add_author_skips_dis_record_without_orcid():
    cli.REJECTED.clear()
    person = {"given": ["A"], "family": ["B"]}
    assert not cli.add_author(FakeColl([person]), {}, "A B", [], set())
    assert cli.REJECTED[0]["reason"] == "DIS record has no ORCID"


CATS = [
    {"id": 1, "title": "Parent", "parent_id": 0, "is_selectable": False},
    {"id": 2, "title": "Leaf A", "parent_id": 1, "is_selectable": True},
    {"id": 3, "title": "Dup", "parent_id": 1, "is_selectable": True},
    {"id": 4, "title": "Other", "parent_id": 0, "is_selectable": False},
    {"id": 5, "title": "Dup", "parent_id": 4, "is_selectable": True},
]


def _categories(monkeypatch, preset):
    monkeypatch.setattr(cli, "fetch_allowed", lambda name, headers: CATS)
    monkeypatch.setattr(cli, "ask", lambda *a, **k: "")  # blank search ends the loop
    return cli.prompt_categories({}, preset)


def test_preset_categories_by_id_title_and_label(monkeypatch):
    assert _categories(monkeypatch, [2, "leaf a", "Dup (in Parent)"]) == [2, 3]


def test_preset_categories_skip_parents_ambiguous_and_junk(monkeypatch, capsys):
    assert _categories(monkeypatch, [1, "Dup", 999, True, ["x"], None]) == []
    assert "ambiguous" in capsys.readouterr().out


def test_frequent_keywords_query_and_failure():
    class Dois:
        def aggregate(self, pipeline):
            self.pipeline = pipeline
            return [{"_id": "imaging", "count": 3}]

    class DB:
        dois = Dois()

    assert cli.frequent_keywords(DB, 5) == [("imaging", 3)]
    assert DB.dois.pipeline[-1] == {"$limit": 5}

    class BadDB:
        class dois:  # noqa: N801
            @staticmethod
            def aggregate(_):
                raise RuntimeError("down")

    assert cli.frequent_keywords(BadDB) == []


class Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status
        self.ok = status < 400
        self.url, self.text = "https://example.test/x", json.dumps(data)
        self.request = type("Req", (), {"method": "PUT"})()

    def json(self):
        return self._data

    def raise_for_status(self):
        if not self.ok:
            raise cli.requests.HTTPError(str(self.status_code))


def test_figshare_author_id_requires_exact_orcid(monkeypatch):
    monkeypatch.setattr(cli.requests, "post", lambda *a, **k: Resp([
        {"id": 1, "orcid_id": ""}, {"id": 2, "orcid_id": "0000-0000-0000-0002"}]))
    assert cli.figshare_author_id("0000-0000-0000-0002", {}) == 2
    assert cli.figshare_author_id("0000-0000-0000-0003", {}) is None


def test_figshare_authors_by_name_limited_to_institution(monkeypatch):
    monkeypatch.setattr(cli.requests, "post", lambda *a, **k: Resp([
        {"id": 1, "full_name": "Lauren Acquarole", "institution_id": 295},
        {"id": 2, "full_name": "lauren acquarole", "institution_id": 0},
        {"id": 3, "full_name": "Lauren Acquarole Jr", "institution_id": 295}]))
    found = cli.figshare_authors_by_name(PERSON, {})
    assert [a["id"] for a in found] == [1]


def test_upload_file_refuses_foreign_upload_host(monkeypatch, tmp_path):
    path = tmp_path / "f.bin"
    path.write_bytes(b"abc")
    calls = []

    def call(step, method, url, **kwargs):
        calls.append(step)
        if step == "register_file":
            return Resp({"location": "https://api.figshare.com/v2/file/1"})
        return Resp({"upload_url": "https://evil.example.com/up/1"})

    monkeypatch.setattr(cli.requests, "get", lambda *a, **k: pytest.fail("token sent"))
    with pytest.raises(SystemExit, match="unexpected upload host"):
        cli.upload_file(str(path), {}, call, {"Authorization": "token x"}, "u")
    assert calls == ["register_file", "file_info"]


def test_upload_file_sends_each_part(monkeypatch, tmp_path):
    path = tmp_path / "f.bin"
    path.write_bytes(b"abcdef")
    puts = []

    def call(step, method, url, **kwargs):
        if step == "register_file":
            return Resp({"location": "https://api.figshare.com/v2/file/1"})
        if step == "file_info":
            return Resp({"upload_url": "https://fup-prod.figshare.com/upload/x"})
        return Resp({})

    monkeypatch.setattr(cli.requests, "get", lambda *a, **k: Resp({"parts": [
        {"partNo": 1, "startOffset": 0, "endOffset": 2},
        {"partNo": 2, "startOffset": 3, "endOffset": 5}]}))
    monkeypatch.setattr(cli.requests, "put", lambda url, data, **k: puts.append((url, data))
                        or Resp({}))
    cli.upload_file(str(path), {}, call, {}, "u")
    assert puts == [("https://fup-prod.figshare.com/upload/x/1", b"abc"),
                    ("https://fup-prod.figshare.com/upload/x/2", b"def")]


class FakeSession:
    """Records requests; the draft 'stores' authors but drops categories at create."""

    def __init__(self):
        self.headers = {}
        self.log = []
        self.cats = []
        self.authors = []

    def request(self, method, url, timeout=None, json=None, **kwargs):
        self.log.append((method, url, json))
        if url.endswith("/account/articles") and method == "POST":
            self.authors = [{"id": a["id"]} for a in json.get("authors", [])]
            return Resp({"location": "https://api.figshare.com/v2/account/articles/42"}, 201)
        if url.endswith("/articles/42") and method == "GET":
            return Resp({"id": 42, "authors": self.authors,
                         "categories": [{"id": c} for c in self.cats]})
        if url.endswith("/categories"):
            self.cats += json["categories"]
            return Resp({}, 205)
        if url.endswith("/reserve_doi"):
            return Resp({"doi": "10.25378/janelia.42"})
        if url.endswith("/42/files"):
            return Resp({"location": "https://api.figshare.com/v2/account/articles/42/files/7"},
                        201)
        if url.endswith("/files/7") and method == "GET":
            return Resp({"upload_url": "https://fup-prod.figshare.com/upload/t"})
        return Resp({}, 202)


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    """Run main() with every prompt and network call faked."""
    session = FakeSession()
    data = tmp_path / "data.bin"
    data.write_bytes(b"abc")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FIGSHARE_JWT", "token")
    monkeypatch.setattr(cli, "connect_dis", lambda manifold: object())
    monkeypatch.setattr(cli, "prompt_metadata", lambda *a, **k: dict(
        META, categories=[3, 4], authors=[{"id": 5}, {"id": 6}]))
    monkeypatch.setattr(cli, "confirm", lambda message: True)
    monkeypatch.setattr(cli.requests, "Session", lambda: session)
    monkeypatch.setattr(cli.requests, "get", lambda *a, **k: Resp(
        {"parts": [{"partNo": 1, "startOffset": 0, "endOffset": 2}]}))
    monkeypatch.setattr(cli.requests, "put", lambda *a, **k: Resp({}))

    def run(*extra):
        monkeypatch.setattr("sys.argv", ["figshare-upload", str(data), *extra])
        cli.main()
        return session

    run.session = session
    return run, tmp_path


def test_main_repairs_dropped_categories_reserves_doi_and_writes_debug(run_main, capsys):
    run, tmp_path = run_main
    session = run("--write")
    out = capsys.readouterr().out
    assert session.cats == [3, 4]
    assert "Reserved DOI 10.25378/janelia.42" in out
    assert "Authors and categories verified." in out
    debug = json.loads(next(tmp_path.glob("figshare_upload_*.json")).read_text())
    assert debug["doi"] == "10.25378/janelia.42" and debug["article_id"] == "42"
    assert "add_categories" in debug["responses"] and "add_authors" not in debug["responses"]
    assert all("token" not in json.dumps(v) for v in debug["responses"].values())


def test_main_defaults_to_dry_run_creating_nothing_but_writing_debug(run_main, capsys):
    run, tmp_path = run_main
    session = run()
    assert session.log == []
    assert "Dry run: nothing was sent" in capsys.readouterr().out
    debug = json.loads(next(tmp_path.glob("figshare_upload_*.json")).read_text())
    assert debug["dry_run"] is True and "responses" not in debug


def test_main_write_sets_dry_run_false_in_debug(run_main):
    run, tmp_path = run_main
    run("--write")
    debug = json.loads(next(tmp_path.glob("figshare_upload_*.json")).read_text())
    assert debug["dry_run"] is False


def test_main_write_cancelled_at_confirmation_sends_nothing(run_main, monkeypatch):
    run, _ = run_main
    monkeypatch.setattr(cli, "confirm", lambda message: False)
    with pytest.raises(SystemExit, match="Cancelled"):
        run("--write")
    assert run.session.log == []


def test_main_requires_token(run_main, monkeypatch):
    run, _ = run_main
    monkeypatch.delenv("FIGSHARE_JWT")
    with pytest.raises(SystemExit, match="FIGSHARE_JWT"):
        run("--write")


def test_main_reports_draft_when_upload_fails(run_main, monkeypatch):
    run, _ = run_main
    monkeypatch.setattr(cli.requests, "put", lambda *a, **k: Resp({"message": "no"}, 500))
    with pytest.raises(SystemExit, match="Draft 42 exists without its file"):
        run("--write")
