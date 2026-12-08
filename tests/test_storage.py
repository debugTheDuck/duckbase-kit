"""Файлы на диске: бакеты, атомарная запись, защита путей. База не нужна."""

import io
import os
from pathlib import Path

import pytest

from duckbase import StorageError
from duckbase.storage import BucketInfo, Storage

UP = {"upsert": "true"}


@pytest.fixture
def storage(tmp_path):
    s = Storage(tmp_path, public_url="https://app.example.uz")
    s.create_bucket("avatars", public=True)
    s.create_bucket("cheat-sheets", public=False)
    return s


async def test_upload_download_roundtrip_with_cyrillic_and_spaces(storage):
    key = await storage.from_("avatars").upload(
        "папка/Мой файл 1.webp", b"data", {"content-type": "image/webp", "upsert": "true"}
    )
    assert key == {"Key": "avatars/папка/Мой файл 1.webp"}
    assert await storage.from_("avatars").download("папка/Мой файл 1.webp") == b"data"
    path = storage.bucket_dir("avatars") / "папка" / "Мой файл 1.webp"
    assert path.stat().st_mode & 0o777 == 0o644
    assert path.parent.stat().st_mode & 0o777 == 0o755


async def test_upload_accepts_path_and_file_object(storage, tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(b"from-path")
    await storage.from_("avatars").upload("a.bin", src)
    await storage.from_("avatars").upload("b.bin", io.BytesIO(b"from-stream"))
    assert await storage.from_("avatars").download("a.bin") == b"from-path"
    assert await storage.from_("avatars").download("b.bin") == b"from-stream"


async def test_public_url_shape_and_private_refusal(storage):
    assert (
        await storage.from_("avatars").get_public_url("a b/я.webp")
        == "https://app.example.uz/storage/v1/object/public/avatars/a%20b/%D1%8F.webp"
    )
    with pytest.raises(StorageError) as e:
        await storage.from_("cheat-sheets").get_public_url("x.pdf")
    assert e.value.status == 400


async def test_public_url_strips_trailing_slash_and_requires_config(tmp_path):
    s = Storage(tmp_path, public_url="https://app.example.uz/")
    s.create_bucket("avatars", public=True)
    assert await s.from_("avatars").get_public_url("x") == "https://app.example.uz/storage/v1/object/public/avatars/x"
    bare = Storage(tmp_path)
    with pytest.raises(StorageError) as e:
        await bare.from_("avatars").get_public_url("x")
    assert e.value.status == 500


@pytest.mark.parametrize(
    "bad", ["../x", "a/../../x", "/etc/passwd", "", "a\\b", "a/./b", "a\x00b", "a\nb", "a\rb", "a\tb", "a\x7fb"]
)
async def test_path_escape_is_refused(storage, bad):
    with pytest.raises(StorageError) as e:
        await storage.from_("avatars").upload(bad, b"x", UP)
    assert e.value.status == 400


async def test_symlink_out_of_bucket_is_refused(storage, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    (storage.bucket_dir("avatars") / "link").symlink_to(outside)
    bucket = storage.from_("avatars")
    for call in (
        bucket.upload("link/new.txt", b"x", UP),
        bucket.download("link/secret.txt"),
        bucket.remove(["link/secret.txt"]),
        bucket.list("link"),
    ):
        with pytest.raises(StorageError) as e:
            await call
        assert e.value.status == 400
    assert not (outside / "new.txt").exists() and (outside / "secret.txt").exists()


async def test_private_files_live_only_under_private(storage, tmp_path):
    await storage.from_("cheat-sheets").upload("a.pdf", b"x", UP)
    assert (tmp_path / "private" / "cheat-sheets" / "a.pdf").exists()
    assert not list((tmp_path / "public").rglob("a.pdf"))


async def test_unknown_bucket_is_404_and_not_created(storage, tmp_path):
    with pytest.raises(StorageError) as e:
        await storage.from_("avatar").upload("x", b"x", UP)
    assert e.value.status == 404 and e.value.message == "Bucket not found"
    assert not (tmp_path / "public" / "avatar").exists() and not (tmp_path / "private" / "avatar").exists()


async def test_bucket_in_both_folders_is_500(storage, tmp_path):
    (tmp_path / "private" / "avatars").mkdir()
    b = storage.from_("avatars")
    for call in (b.upload("x", b"x", UP), b.download("x"), b.list()):
        with pytest.raises(StorageError) as e:
            await call
        assert e.value.status == 500
    for fn in (
        lambda: storage.create_bucket("avatars", public=True),
        lambda: storage.create_bucket("avatars", public=False),
        storage.list_buckets,
        lambda: storage.is_public("avatars"),
    ):
        with pytest.raises(StorageError) as e:
            fn()
        assert e.value.status == 500


async def test_no_overwrite_without_upsert(storage):
    b = storage.from_("avatars")
    await b.upload("a.txt", b"first")
    for opts in (None, {"upsert": "false"}):
        with pytest.raises(StorageError) as e:
            await b.upload("a.txt", b"second", opts)
        assert e.value.status == 409
    assert await b.download("a.txt") == b"first"
    assert [x["name"] for x in await b.list()] == ["a.txt"]
    await b.upload("a.txt", b"third", {"x-upsert": "true"})
    await b.upload("a.txt", b"fourth", {"upsert": True})
    assert await b.download("a.txt") == b"fourth"


async def test_failed_write_leaves_no_partial_file(storage, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("диск отвалился")

    monkeypatch.setattr(os, "replace", boom)
    b = storage.from_("avatars")
    with pytest.raises(OSError):
        await b.upload("a.txt", b"x", UP)
    monkeypatch.undo()
    assert not (storage.bucket_dir("avatars") / "a.txt").exists()
    assert not list(storage.bucket_dir("avatars").rglob("*.tmp"))
    assert await storage.from_("avatars").list() == []


async def test_list_remove_move(storage):
    b = storage.from_("avatars")
    await b.upload("b.txt", b"12345")
    await b.upload("a/x.png", b"png")
    await b.upload("c.txt", b"c")
    (storage.bucket_dir("avatars") / ".hidden.tmp").write_bytes(b"x")

    items = await b.list("")
    assert [i["name"] for i in items] == ["a", "b.txt", "c.txt"]
    folder, file = items[0], items[1]
    assert folder["id"] is None and folder["metadata"] is None
    assert file["id"] and file["metadata"]["size"] == 5 and file["metadata"]["mimetype"] == "text/plain"
    assert file["updated_at"]
    assert [i["name"] for i in await b.list("", {"limit": 1, "offset": 1})] == ["b.txt"]
    assert [i["name"] for i in await b.list("a")] == ["x.png"]
    assert await b.list("nope") == []

    assert await b.remove(["b.txt", "нет.txt"]) == [{"name": "b.txt"}]
    assert [i["name"] for i in await b.list("")] == ["a", "c.txt"]

    await b.move("c.txt", "a/deep/c2.txt")
    assert await b.download("a/deep/c2.txt") == b"c"
    with pytest.raises(StorageError) as e:
        await b.download("c.txt")
    assert e.value.status == 404
    with pytest.raises(StorageError) as e:
        await b.move("c.txt", "z.txt")
    assert e.value.status == 404
    await b.upload("busy.txt", b"b")
    with pytest.raises(StorageError) as e:
        await b.move("a/deep/c2.txt", "busy.txt")
    assert e.value.status == 409


async def test_download_missing_is_404(storage):
    with pytest.raises(StorageError) as e:
        await storage.from_("avatars").download("нет.txt")
    assert e.value.status == 404


def test_bucket_name_rules(tmp_path):
    s = Storage(tmp_path)
    for bad in ("Bad_Name", "a", "../x", ""):
        with pytest.raises(StorageError) as e:
            s.create_bucket(bad, public=True)
        assert e.value.status == 400
    s.create_bucket("ok-1", public=False)
    s.create_bucket("ok-1", public=False)
    with pytest.raises(StorageError) as e:
        s.create_bucket("ok-1", public=True)
    assert e.value.status == 409
    assert s.list_buckets() == [BucketInfo("ok-1", False)]
    assert s.is_public("ok-1") is False


# --- второй круг правок ---


@pytest.mark.parametrize("opts", [{"search": "zzz"}, {"sortBy": {"column": "name"}}, {"limit": 5, "foo": 1}])
async def test_list_unsupported_options_not_implemented(storage, opts):
    key = next(k for k in opts if k != "limit")
    with pytest.raises(NotImplementedError, match=f"list option {key}"):
        await storage.from_("avatars").list("", opts)


async def test_bucket_name_trailing_newline_is_refused(storage, tmp_path):
    with pytest.raises(StorageError) as e:
        storage.create_bucket("evil\n", public=True)
    assert e.value.status == 400
    assert not list((tmp_path / "public").glob("evil*"))
    with pytest.raises(StorageError) as e:
        await storage.from_("avatars\n").download("x")
    assert e.value.status == 404


@pytest.mark.parametrize(
    "bad", ["../cheat-sheets/a.pdf", "/x", "", "a/./b", "a\\b", "a\x00b", "a\nb", "a\rb", "a\tb", "a\x7fb"]
)
async def test_public_url_validates_path(storage, bad):
    with pytest.raises(StorageError) as e:
        await storage.from_("avatars").get_public_url(bad)
    assert e.value.status == 400


async def test_raw_oserrors_become_storage_errors(storage):
    b = storage.from_("avatars")
    await b.upload("file.txt", b"x")
    await b.upload("d/keep.txt", b"x")
    await b.upload("other.txt", b"x")
    with pytest.raises(StorageError) as e:
        await b.remove(["other.txt", "d"])
    assert e.value.status == 400 and "d" in e.value.message
    assert await b.download("other.txt") == b"x"  # ничего не удалено
    with pytest.raises(StorageError) as e:
        await b.upload("file.txt/x", b"x", UP)
    assert e.value.status == 400
    with pytest.raises(StorageError) as e:
        await b.upload("d", b"x", UP)
    assert e.value.status == 400
    with pytest.raises(StorageError) as e:
        await b.download("d")
    assert e.value.status == 404
    assert not list(storage.bucket_dir("avatars").rglob("*.tmp"))


async def test_list_on_file_path_is_empty(storage):
    await storage.from_("avatars").upload("f.txt", b"x")
    assert await storage.from_("avatars").list("f.txt") == []


async def test_list_skips_symlinks_and_vanished(storage, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    d = storage.bucket_dir("avatars")
    (d / "dangling").symlink_to(tmp_path / "nowhere")
    (d / "link.txt").symlink_to(outside)
    await storage.from_("avatars").upload("real.txt", b"1")
    assert [i["name"] for i in await storage.from_("avatars").list()] == ["real.txt"]


async def test_move_refuses_escaping_paths(storage):
    b = storage.from_("avatars")
    await b.upload("a.txt", b"x")
    for args in (("../a.txt", "b.txt"), ("a.txt", "../b.txt"), ("a.txt", "/b.txt")):
        with pytest.raises(StorageError) as e:
            await b.move(*args)
        assert e.value.status == 400
    assert await b.download("a.txt") == b"x"


async def test_move_does_not_overwrite_file_created_in_between(storage, monkeypatch):
    b = storage.from_("avatars")
    await b.upload("a.txt", b"src")
    await b.upload("b.txt", b"dst")
    monkeypatch.setattr(Path, "exists", lambda self: False)  # проверка «цель свободна» устарела к моменту записи
    with pytest.raises(StorageError) as e:
        await b.move("a.txt", "b.txt")
    assert e.value.status == 409
    monkeypatch.undo()
    assert await b.download("b.txt") == b"dst" and await b.download("a.txt") == b"src"


async def test_file_symlink_out_of_bucket_is_refused(storage, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    (storage.bucket_dir("avatars") / "f.txt").symlink_to(outside)
    b = storage.from_("avatars")
    for call in (b.download("f.txt"), b.upload("f.txt", b"x", UP), b.remove(["f.txt"])):
        with pytest.raises(StorageError) as e:
            await call
        assert e.value.status == 400
    assert outside.read_bytes() == b"secret"


async def test_bucket_folder_symlink_is_refused(storage, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    (tmp_path / "private" / "evil").symlink_to(outside)
    for call in (lambda: storage.from_("evil").download("secret.txt"), lambda: storage.from_("evil").list()):
        with pytest.raises(StorageError) as e:
            await call()
        assert e.value.status in (400, 500)


async def test_no_filesystem_calls_on_event_loop(storage, monkeypatch):
    import asyncio
    import threading

    main = threading.get_ident()
    seen = []
    for name in ("is_dir", "resolve", "stat", "exists", "is_symlink"):
        orig = getattr(Path, name)

        def spy(self, *a, _orig=orig, _n=name, **k):
            if threading.get_ident() == main:
                seen.append(_n)
            return _orig(self, *a, **k)

        monkeypatch.setattr(Path, name, spy)
    b = storage.from_("avatars")
    await b.upload("a.txt", b"x", UP)
    await b.download("a.txt")
    await b.list()
    await b.move("a.txt", "b.txt")
    await b.get_public_url("b.txt")
    await b.remove(["b.txt"])
    await asyncio.sleep(0)
    assert seen == []
