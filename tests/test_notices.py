"""`GET /notices`: the operator's messages and server card, from configuration files, the same for all."""

import json
from pathlib import Path

import httpx
import pytest

from app.main import create_app
from app.notices import NoticesError, load_notices
from tests.conftest import make_settings

REPO_NOTICES = Path(__file__).resolve().parent.parent / "notices"

FR = """
server:
  name: Serveur
  operator: Moi
notices:
  - id: 2
    date: 2026-12-12
    title: Deuxième
    body: Corps deux.
  - id: 1
    date: "2026-12-11"
    title: Premier
    body: Corps un.
    url: https://example.org/un
"""

EN = """
server:
  name: Server
  privacy_url: https://example.org/privacy
notices:
  - id: 1
    date: 2026-12-11
    title: First
    body: Body one.
"""


def write(directory: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (directory / name).write_text(text, encoding="utf-8")
    return directory


async def serve(settings):
    app = create_app(settings)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def client(tmp_path):
    write(tmp_path, {"notices.fr.yaml": FR, "notices.en.yaml": EN})
    async with await serve(make_settings(notices_dir=str(tmp_path), version="1.2.3")) as c:
        yield c


# --- answers ------------------------------------------------------------------------------------


async def test_answers_without_any_credential_in_the_callers_language(client):
    resp = await client.get("/notices", headers={"Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8"})
    assert resp.status_code == 200
    assert resp.headers["content-language"] == "fr"
    body = resp.json()
    assert body["server"] == {"name": "Serveur", "operator": "Moi", "version": "1.2.3"}
    assert [n["id"] for n in body["notices"]] == [1, 2]  # sorted by id
    assert body["notices"][0] == {
        "id": 1, "date": "2026-12-11", "title": "Premier", "body": "Corps un.", "url": "https://example.org/un"
    }
    assert "url" not in body["notices"][1]


async def test_quality_values_rank_the_languages(client):
    resp = await client.get("/notices", headers={"Accept-Language": "fr;q=0.2, en;q=0.9"})
    assert resp.json()["server"]["name"] == "Server"


async def test_unknown_or_missing_language_falls_back_to_english(client):
    for headers in ({"Accept-Language": "de-DE"}, {}, {"Accept-Language": "*"}, {"Accept-Language": "fr;q=0"}):
        resp = await client.get("/notices", headers=headers)
        assert resp.json()["notices"][0]["title"] == "First", headers


async def test_without_english_falls_back_to_whatever_exists(tmp_path):
    write(tmp_path, {"notices.fr.yaml": FR})
    async with await serve(make_settings(notices_dir=str(tmp_path))) as c:
        resp = await c.get("/notices", headers={"Accept-Language": "de"})
        assert resp.json()["notices"][0]["title"] == "Premier"


async def test_no_directory_means_no_notices(tmp_path):
    for notices_dir in (None, "", str(tmp_path / "missing"), str(tmp_path)):
        async with await serve(make_settings(notices_dir=notices_dir)) as c:
            resp = await c.get("/notices")
            assert resp.status_code == 200 and resp.json() == {"notices": []}, notices_dir


async def test_the_server_card_is_left_out_when_nothing_is_configured(tmp_path):
    write(tmp_path, {"notices.en.yaml": "notices: []\n"})
    async with await serve(make_settings(notices_dir=str(tmp_path))) as c:
        assert (await c.get("/notices")).json() == {"notices": []}


async def test_the_build_version_alone_makes_a_card(tmp_path):
    async with await serve(make_settings(version="abc123")) as c:
        assert (await c.get("/notices")).json() == {"server": {"version": "abc123"}, "notices": []}


async def test_the_answer_ignores_credentials(client):
    plain = await client.get("/notices")
    with_key = await client.get("/notices", headers={"Authorization": "Bearer test-key"})
    garbage = await client.get("/notices", headers={"Authorization": "Bearer nope"})
    assert plain.content == with_key.content == garbage.content


async def test_the_route_never_asks_a_vault_nor_takes_the_access_limit(tmp_path):
    calls = []
    app = create_app(
        make_settings(access_check_limit=1),
        vault_transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(500)),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        for _ in range(5):
            assert (await c.get("/notices")).status_code == 200
    assert calls == []


# --- caching ------------------------------------------------------------------------------------


async def test_etag_and_cache_headers(client):
    resp = await client.get("/notices", headers={"Accept-Language": "en"})
    assert resp.headers["cache-control"] == "public, max-age=3600"
    assert resp.headers["vary"] == "Accept-Language"
    etag = resp.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"')
    fr = await client.get("/notices", headers={"Accept-Language": "fr"})
    assert fr.headers["etag"] != etag  # one ETag per language's payload


async def test_if_none_match_gives_304(client):
    etag = (await client.get("/notices")).headers["etag"]
    for value in (etag, f"W/{etag}", f'"other", {etag}', "*"):
        resp = await client.get("/notices", headers={"If-None-Match": value})
        assert resp.status_code == 304 and resp.content == b"", value
        assert resp.headers["etag"] == etag
    stale = await client.get("/notices", headers={"If-None-Match": '"stale"'})
    assert stale.status_code == 200


async def test_max_age_is_a_setting(tmp_path):
    async with await serve(make_settings(notices_max_age_s=60)) as c:
        assert (await c.get("/notices")).headers["cache-control"] == "public, max-age=60"


async def test_the_route_is_in_the_openapi_document(client):
    spec = (await client.get("/openapi.json")).json()
    assert "/notices" in spec["paths"]
    assert "NoticesOut" in spec["components"]["schemas"]


# --- validation at startup ----------------------------------------------------------------------


def notice(**fields) -> str:
    base = {"id": "1", "date": "2026-12-11", "title": "T", "body": "B"}
    base.update(fields)
    lines = "\n".join(f"    {k}: {v}" for k, v in base.items() if v is not None)
    return "notices:\n  - " + lines.lstrip() + "\n"


@pytest.mark.parametrize(
    "text",
    [
        notice(title="x" * 81),
        notice(body="y" * 601),
        notice(url="http://example.org"),
        notice(url="'https://'"),
        notice(url="https://user:pw@example.org"),
        notice(id="0"),
        notice(id="-3"),
        notice(id="'1'"),
        notice(id="true"),
        notice(date="2026-13-01"),
        notice(date="'11/12/2026'"),
        notice(date="2026-12-11T10:00:00"),
        notice(title="'<b>bold</b>'"),
        notice(body='"tab\\there"'),
        notice(title="''"),
        notice(body=None),
        notice(extra="field"),
        notice() + "  - id: 1\n    date: 2026-12-12\n    title: again\n    body: dup\n",
        "server:\n  privacy_url: http://example.org/privacy\n",
        "server:\n  name: '" + "n" * 81 + "'\n",
        "server:\n  description: '" + "d" * 601 + "'\n",
        "server:\n  version: '1.0'\n",  # the version comes from the build, never the file
        "server:\n  nickname: x\n",
        "notices: {}\n",
        "something_else: 1\n",
        "notices: [\n",
    ],
)
def test_a_bad_file_stops_the_service(tmp_path, text):
    write(tmp_path, {"notices.en.yaml": text})
    with pytest.raises(NoticesError):
        load_notices(make_settings(notices_dir=str(tmp_path)))
    with pytest.raises(NoticesError):
        create_app(make_settings(notices_dir=str(tmp_path)))


def test_limits_are_settings(tmp_path):
    write(tmp_path, {"notices.en.yaml": notice(title="x" * 81, body="y" * 601)})
    load_notices(make_settings(notices_dir=str(tmp_path), notice_title_max_chars=81, notice_body_max_chars=601))
    with pytest.raises(NoticesError):
        load_notices(make_settings(notices_dir=str(tmp_path), notice_title_max_chars=10))


def test_line_breaks_are_plain_text(tmp_path):
    write(tmp_path, {"notices.en.yaml": notice(body="|\n      line one\n      line two")})
    load_notices(make_settings(notices_dir=str(tmp_path)))


def test_other_files_in_the_directory_are_ignored(tmp_path):
    write(tmp_path, {"notices.en.yaml": EN, "README.md": "<b>not yaml</b>", "notices.EN.txt": "x"})
    (tmp_path / "..data").mkdir()  # a hidden directory, as some config mounts create
    assert load_notices(make_settings(notices_dir=str(tmp_path))).languages == frozenset({"en"})


def test_two_files_for_one_language_are_refused(tmp_path):
    write(tmp_path, {"notices.en.yaml": EN, "notices.en.yml": EN})
    with pytest.raises(NoticesError):
        load_notices(make_settings(notices_dir=str(tmp_path)))


def test_the_shipped_files_are_valid_and_say_what_the_owner_agreed():
    notices = load_notices(make_settings(notices_dir=str(REPO_NOTICES)))
    assert notices.languages == frozenset({"fr", "en"})
    fr = json.loads(notices.pick("fr")[1].body)
    en = json.loads(notices.pick("en")[1].body)
    assert fr["server"]["name"] == en["server"]["name"] == "Pocket Nutrition"
    # The official card names no operator: "Pocket Nutrition" already says who runs it.
    assert "operator" not in fr["server"] and "operator" not in en["server"]
    assert fr["server"]["privacy_url"] == en["server"]["privacy_url"] == "https://pocketnutrition.org/privacy"
    for doc in (fr, en):
        assert [n["id"] for n in doc["notices"]] == [1]
        assert doc["notices"][0]["date"] == "2026-12-11"
        assert doc["notices"][0]["url"] == "https://pocketnutrition.org/docs/self-hosting/voice-and-photo"
    assert fr["notices"][0]["title"] == "Reconnaissance pas encore ouverte au public"
    assert en["notices"][0]["title"] == "Recognition is not open to the public yet"
