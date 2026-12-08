"""Выдача закрытых файлов по временной ссылке: через FastAPI-роутер, без базы."""

import hashlib
import hmac
import time
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import pytest
from fastapi import FastAPI

from duckbase import Storage, StorageError
from duckbase.fastapi import storage_router
from duckbase.signing import sign

BASE = "https://app.example.uz"
UP = {"upsert": "true"}


@pytest.fixture
def storage(tmp_path):
    s = Storage(tmp_path, public_url=BASE, signing_key="test-key")
    s.create_bucket("avatars", public=True)
    s.create_bucket("cheat-sheets", public=False)
    return s


def _client(storage, **kw):
    app = FastAPI()
    app.include_router(storage_router(lambda: storage, **kw))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def app_client(storage):
    async with _client(storage) as c:
        yield c


def _rel(url: str) -> str:
    return url.removeprefix(BASE)


async def _signed(storage, path, options=None, bucket="cheat-sheets", expires_in=600):
    return (await storage.from_(bucket).create_signed_url(path, expires_in, options))["signedURL"]


async def test_signed_url_roundtrip_through_router(app_client, storage):
    await storage.from_("cheat-sheets").upload("папка/Мой файл.pdf", b"x", UP)
    url = await _signed(storage, "папка/Мой файл.pdf", {"download": "Шпаргалка 1.pdf"})
    r = await app_client.get(_rel(url))
    assert r.status_code == 200
    assert r.headers["x-accel-redirect"] == (
        "/_duckbase_private/cheat-sheets/%D0%BF%D0%B0%D0%BF%D0%BA%D0%B0/%D0%9C%D0%BE%D0%B9%20%D1%84%D0%B0%D0%B9%D0%BB.pdf"
    )
    assert r.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''%D0%A8%D0%BF%D0%B0%D1%80%D0%B3%D0%B0%D0%BB%D0%BA%D0%B0%201.pdf"
    )
    assert r.headers["content-type"] == "application/pdf" and r.content == b""
    assert r.headers["cache-control"] == "private, no-store"


async def test_head_on_a_signed_link_answers_like_get_without_body(app_client, storage):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    url = _rel(await _signed(storage, "a.pdf", {"download": "a.pdf"}))
    got, head = await app_client.get(url), await app_client.head(url)
    assert head.status_code == got.status_code == 200 and head.content == b""
    for name in ("x-accel-redirect", "content-disposition", "content-type", "cache-control"):
        assert head.headers[name] == got.headers[name]
    bad = await app_client.head(url.replace("token=", "token=x"))
    assert bad.status_code == 403


async def test_awkward_characters_roundtrip(app_client, storage):
    path = "папка/a b+c%20d#e.pdf"
    await storage.from_("cheat-sheets").upload(path, b"x", UP)
    url = await _signed(storage, path)
    r = await app_client.get(_rel(url))
    assert r.status_code == 200
    assert r.headers["x-accel-redirect"] == "/_duckbase_private/cheat-sheets/" + quote(path)


async def test_no_download_means_no_content_disposition_and_unknown_type(app_client, storage):
    await storage.from_("cheat-sheets").upload("a.unknownext", b"x", UP)
    r = await app_client.get(_rel(await _signed(storage, "a.unknownext")))
    assert r.status_code == 200
    assert "content-disposition" not in r.headers
    assert r.headers["content-type"] == "application/octet-stream"


async def test_download_true_uses_last_segment(app_client, storage):
    await storage.from_("cheat-sheets").upload("dir/Файл.pdf", b"x", UP)
    url = await _signed(storage, "dir/Файл.pdf", {"download": True})
    assert "download=" in url
    r = await app_client.get(_rel(url))
    assert r.headers["content-disposition"] == f"attachment; filename*=UTF-8''{quote('Файл.pdf', safe='')}"
    url = await _signed(storage, "dir/Файл.pdf", {"download": False})
    assert "download" not in url
    url = await _signed(storage, "dir/Файл.pdf", {"download": None})
    assert "download" not in url


async def test_download_name_cannot_inject_headers(app_client, storage):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    name = 'a"; b=c/ Имя.pdf'
    r = await app_client.get(_rel(await _signed(storage, "a.pdf", {"download": name})))
    assert r.status_code == 200
    assert r.headers["content-disposition"] == f"attachment; filename*=UTF-8''{quote(name, safe='')}"
    assert "\r" not in r.headers["content-disposition"] and "\n" not in r.headers["content-disposition"]


@pytest.mark.parametrize("name", ["a\r\nSet-Cookie: x=1", "a\nb", "a\tb", "a\x7fb"])
async def test_download_name_with_control_characters_is_refused(storage, name):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    with pytest.raises(StorageError) as e:
        await storage.from_("cheat-sheets").create_signed_url("a.pdf", 60, {"download": name})
    assert e.value.status == 400


def _query(url: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


async def test_private_file_is_not_reachable_without_valid_token(app_client, storage):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    await storage.from_("cheat-sheets").upload("b.pdf", b"x", UP)
    await storage.from_("avatars").upload("x", b"secret", UP)
    url = _rel(await _signed(storage, "a.pdf"))
    ok = await app_client.get(url)
    assert ok.status_code == 200
    q = _query(url)
    base = "/storage/v1/object/sign/cheat-sheets/a.pdf"
    other = _query(await _signed(storage, "b.pdf"))

    bodies = []
    for u in (
        base,  # без token и expires
        f"{base}?expires={q['expires']}",  # без token
        f"{base}?token={q['token']}",  # без expires
        f"{base}?token={q['token']}&expires=abc",  # expires не число
        f"{base}?token={other['token']}&expires={other['expires']}",  # token от другого файла
        f"{base}?token={q['token']}&expires=1",  # срок в прошлом
        f"{base}?token={q['token']}&expires={int(q['expires']) + 100000}",  # срок подменён на будущее
        f"{base}?token=zz&expires={q['expires']}",  # мусорный token
        f"{base}?token={q['token']}&expires={q['expires']}&download=x",  # добавлено имя
        # %2F и %2E%2E доходят до роута как написаны (литеральный `../` httpx нормализует сам)
        f"/storage/v1/object/sign/cheat-sheets/..%2Fpublic%2Favatars%2Fx?token={q['token']}&expires={q['expires']}",
        f"/storage/v1/object/sign/cheat-sheets/%2e%2e/a.pdf?token={q['token']}&expires={q['expires']}",
    ):
        r = await app_client.get(u)
        assert r.status_code == 403, u
        assert r.content != b"secret"
        bodies.append(r.content)
    assert len(set(bodies)) == 1


async def test_public_bucket_through_sign_route_is_403(app_client, storage):
    await storage.from_("avatars").upload("a.png", b"x", UP)
    # ссылка сама не выдаётся
    with pytest.raises(StorageError) as e:
        await storage.from_("avatars").create_signed_url("a.png", 600)
    assert e.value.status == 400
    # а вручную собранная корректная подпись всё равно 403
    exp = 4_000_000_000
    token = sign("test-key", "avatars", "a.png", exp, None)
    r = await app_client.get(f"/storage/v1/object/sign/avatars/a.png?token={token}&expires={exp}")
    assert r.status_code == 403
    assert "x-accel-redirect" not in r.headers


async def test_unknown_and_bad_bucket_are_403_with_same_body(app_client, storage):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    exp = 4_000_000_000
    ref = await app_client.get("/storage/v1/object/sign/cheat-sheets/a.pdf?token=zz&expires=1")
    for bucket in ("nope", "Bad_Name", "a"):
        token = sign("test-key", bucket, "a.pdf", exp, None)
        r = await app_client.get(f"/storage/v1/object/sign/{bucket}/a.pdf?token={token}&expires={exp}")
        assert r.status_code == 403, bucket
        assert r.content == ref.content


async def test_bucket_in_both_folders_is_403(app_client, storage, tmp_path):
    (tmp_path / "public" / "cheat-sheets").mkdir()
    exp = 4_000_000_000
    token = sign("test-key", "cheat-sheets", "a.pdf", exp, None)
    r = await app_client.get(f"/storage/v1/object/sign/cheat-sheets/a.pdf?token={token}&expires={exp}")
    assert r.status_code == 403


async def test_missing_file_with_valid_token_is_404(app_client, storage):
    exp = 4_000_000_000
    token = sign("test-key", "cheat-sheets", "no.pdf", exp, None)
    r = await app_client.get(f"/storage/v1/object/sign/cheat-sheets/no.pdf?token={token}&expires={exp}")
    assert r.status_code == 404
    # папка и символическая ссылка — тоже «нет файла»
    (storage.bucket_dir("cheat-sheets") / "dir").mkdir()
    token = sign("test-key", "cheat-sheets", "dir", exp, None)
    assert (
        await app_client.get(f"/storage/v1/object/sign/cheat-sheets/dir?token={token}&expires={exp}")
    ).status_code == 404


async def test_symlink_out_of_bucket_is_not_served(app_client, storage, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (storage.bucket_dir("cheat-sheets") / "link.txt").symlink_to(outside)
    exp = 4_000_000_000
    token = sign("test-key", "cheat-sheets", "link.txt", exp, None)
    r = await app_client.get(f"/storage/v1/object/sign/cheat-sheets/link.txt?token={token}&expires={exp}")
    assert r.status_code == 404
    assert b"secret" not in r.content


async def test_wrong_signing_key_is_403(storage):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    url = _rel(await _signed(storage, "a.pdf"))
    storage.signing_key = "other-key"
    async with _client(storage) as c:
        assert (await c.get(url)).status_code == 403


async def test_serve_directly_returns_bytes(storage):
    await storage.from_("cheat-sheets").upload("a.pdf", b"file-content", UP)
    url = _rel(await _signed(storage, "a.pdf", {"download": "Имя.pdf"}))
    async with _client(storage, serve_directly=True) as c:
        r = await c.get(url)
    assert r.status_code == 200
    assert r.content == b"file-content"
    assert "x-accel-redirect" not in r.headers
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == f"attachment; filename*=UTF-8''{quote('Имя.pdf', safe='')}"
    assert r.headers["cache-control"] == "private, no-store"


async def test_custom_internal_prefix(storage):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    url = _rel(await _signed(storage, "a.pdf"))
    async with _client(storage, internal_prefix="/_priv") as c:
        r = await c.get(url)
    assert r.headers["x-accel-redirect"] == "/_priv/cheat-sheets/a.pdf"


async def test_default_mode_never_reads_file_content(storage, monkeypatch):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    url = _rel(await _signed(storage, "a.pdf"))
    from pathlib import Path

    def boom(*a, **k):
        raise AssertionError("файл не должен читаться")

    monkeypatch.setattr(Path, "read_bytes", boom)
    monkeypatch.setattr(Path, "open", boom)
    async with _client(storage) as c:
        assert (await c.get(url)).status_code == 200


# --- create_signed_url ---


async def test_signed_url_shape(storage):
    await storage.from_("cheat-sheets").upload("a b.pdf", b"x", UP)
    res = await storage.from_("cheat-sheets").create_signed_url("a b.pdf", 600, {"download": "Имя.pdf"})
    assert res["signedURL"] == res["signedUrl"]
    url = res["signedURL"]
    assert url.startswith(f"{BASE}/storage/v1/object/sign/cheat-sheets/a%20b.pdf?token=")
    q = _query(url)
    assert q["download"] == "Имя.pdf" and int(q["expires"]) > 0


async def test_create_signed_url_errors(storage, tmp_path):
    b = storage.from_("cheat-sheets")
    await b.upload("a.pdf", b"x", UP)
    (b._storage.bucket_dir("cheat-sheets") / "d").mkdir()
    cases = [
        ("missing.pdf", 600, None, 404),
        ("d", 600, None, 404),  # папка
        ("../x", 600, None, 400),
        ("/a.pdf", 600, None, 400),
        ("", 600, None, 400),
        ("a.pdf", 0, None, 400),
        ("a.pdf", -5, None, 400),
        ("a.pdf", "600", None, 400),
        ("a.pdf", True, None, 400),
        ("a.pdf", 1.5, None, 400),
        ("a.pdf", 600, {"download": 5}, 400),
    ]
    for path, exp, opts, status in cases:
        with pytest.raises(StorageError) as e:
            await b.create_signed_url(path, exp, opts)
        assert e.value.status == status, (path, exp, opts)
    with pytest.raises(NotImplementedError, match="transform"):
        await b.create_signed_url("a.pdf", 600, {"transform": {}})


async def test_symlink_cannot_be_signed_and_is_not_served(storage, tmp_path, app_client):
    outside = tmp_path / "o.txt"
    outside.write_text("secret")
    folder = storage.bucket_dir("cheat-sheets")
    (folder / "inner.txt").write_text("inner-secret")
    (folder / "out.txt").symlink_to(outside)
    (folder / "in.txt").symlink_to(folder / "inner.txt")
    b = storage.from_("cheat-sheets")
    with pytest.raises(StorageError) as e:
        await b.create_signed_url("out.txt", 600)
    assert e.value.status == 400  # выход за бакет
    with pytest.raises(StorageError) as e:
        await b.create_signed_url("in.txt", 600)
    assert e.value.status == 404  # подписывается только обычный файл
    exp = 4_000_000_000
    for name in ("out.txt", "in.txt"):
        token = sign("test-key", "cheat-sheets", name, exp, None)
        r = await app_client.get(f"/storage/v1/object/sign/cheat-sheets/{name}?token={token}&expires={exp}")
        assert r.status_code == 404
        assert b"secret" not in r.content


async def test_genuinely_expired_token_is_403(storage, monkeypatch):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    url = _rel(await _signed(storage, "a.pdf", expires_in=60))
    async with _client(storage) as c:
        assert (await c.get(url)).status_code == 200
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 61)
        r = await c.get(url)
    assert r.status_code == 403
    assert r.json() == {"error": "Forbidden"}


@pytest.mark.parametrize("expires", ["9" * 5000, "-1", "1.5", " 12", "\u0661\u0662\u0663", "", "1" * 13, "+5"])
async def test_malformed_expires_is_403(app_client, storage, expires):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    q = _query(await _signed(storage, "a.pdf"))
    ref = await app_client.get("/storage/v1/object/sign/cheat-sheets/a.pdf")
    r = await app_client.get(
        "/storage/v1/object/sign/cheat-sheets/a.pdf", params={"token": q["token"], "expires": expires}
    )
    assert r.status_code == 403
    assert r.content == ref.content


async def test_control_characters_in_path_or_download_are_403(app_client, storage):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    q = _query(await _signed(storage, "a.pdf"))
    r = await app_client.get(
        "/storage/v1/object/sign/cheat-sheets/a.pdf",
        params={"token": q["token"], "expires": q["expires"], "download": "a\nb"},
    )
    assert r.status_code == 403
    r = await app_client.get(
        f"/storage/v1/object/sign/cheat-sheets/a%0Ab.pdf?token={q['token']}&expires={q['expires']}"
    )
    assert r.status_code == 403


async def test_newline_forgery_is_403(app_client, storage):
    """Ссылка на файл с переводами строк в имени не перекраивается в ссылку на `x` с чужим сроком и именем."""
    await storage.from_("cheat-sheets").upload("x", b"x", UP)
    expires = 9999999999
    evil = "x\n9999999999\ny"
    (storage.bucket_dir("cheat-sheets") / evil).write_bytes(b"evil")
    orig_expires = 1800000000
    message = f"cheat-sheets\n{evil}\n{orig_expires}\n"
    token = hmac.new(b"test-key", message.encode(), hashlib.sha256).hexdigest()
    download = quote(f"y\n{orig_expires}\n")
    url = f"/storage/v1/object/sign/cheat-sheets/x?token={token}&expires={expires}&download={download}"
    r = await app_client.get(url)
    assert r.status_code == 403
    assert r.json() == {"error": "Forbidden"}
    assert "x-accel-redirect" not in r.headers
    # обычная выданная ссылка на `x` работает
    ok = await app_client.get(_rel(await _signed(storage, "x")))
    assert ok.status_code == 200


async def test_signed_url_needs_key_and_public_url(tmp_path):
    s = Storage(tmp_path, public_url=BASE)
    s.create_bucket("cc", public=False)
    with pytest.raises(RuntimeError):
        await s.from_("cc").create_signed_url("a", 60)
    s = Storage(tmp_path, signing_key="k")
    with pytest.raises(RuntimeError):
        await s.from_("cc").create_signed_url("a", 60)


def test_signed_route_stays_out_of_the_openapi_schema(storage):
    # GET и HEAD на одном маршруте дали бы «Duplicate Operation ID» при сборке схемы приложения —
    # у проекта с предупреждениями-ошибками это уронило бы /openapi.json; отдача файла в схеме и не нужна
    import warnings

    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(storage_router(lambda: storage))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        schema = app.openapi()
    assert not any("/storage/v1/object/sign" in p for p in schema.get("paths", {}))
