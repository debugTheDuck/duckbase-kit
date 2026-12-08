"""Недельный бэкап: ключи, шифрование, архив, части, отправка в Telegram, восстановление."""

import asyncio
import dataclasses
import email
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit

import asyncpg
import httpx
import pytest

from duckbase import backup, shipping, telegram
from duckbase.backup import BackupConfig, BackupError, daily
from duckbase.shipping import (
    alert,
    decrypt,
    encrypt,
    human_size,
    join,
    keygen,
    make_archive,
    restore,
    split,
    weekly,
)

SUNDAY = date(2026, 11, 29)
MARKER = b"SECRET-ROW-MARKER"
TOKEN = "123456:SECRET-token_XYZ"
CHAT = "-100777"
ALERT_CHAT = "-100888"
HAVE_AGE = shutil.which("age") is not None


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


# ---------- поддельный Telegram ----------


class Sent(list):
    """Запросы к Bot API. `responder(request)` может подменить ответ (по умолчанию ok)."""

    responder = None


@pytest.fixture
def sent(monkeypatch) -> Sent:
    log = Sent()

    def handle(request: httpx.Request) -> httpx.Response:
        log.append(request)
        if log.responder is not None:
            return log.responder(request)
        return httpx.Response(200, json={"ok": True, "result": {}})

    monkeypatch.setattr(
        telegram,
        "_make_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(handle), timeout=timeout),
    )

    async def no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(telegram, "_sleep", no_sleep)
    return log


def _form(req: httpx.Request) -> dict[str, str]:
    """Поля запроса (urlencoded или multipart) → текст."""
    ctype = req.headers["content-type"]
    if ctype.startswith("multipart/"):
        msg = email.message_from_bytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + req.content)
        out = {}
        for part in msg.get_payload():
            if part.get_filename() is None:
                out[part.get_param("name", header="content-disposition")] = part.get_payload(decode=True).decode()
        return out
    return {k: v[0] for k, v in parse_qs(req.content.decode()).items()}


def _upload(req: httpx.Request) -> tuple[str, bytes]:
    ctype = req.headers["content-type"]
    msg = email.message_from_bytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + req.content)
    for part in msg.get_payload():
        if part.get_filename() is not None:
            return part.get_filename(), part.get_payload(decode=True)
    raise AssertionError("в запросе нет файла")


def _docs(sent: Sent) -> list[httpx.Request]:
    return [r for r in sent if r.url.path.endswith("/sendDocument")]


def _msgs(sent: Sent) -> list[httpx.Request]:
    return [r for r in sent if r.url.path.endswith("/sendMessage")]


def _save_parts(sent: Sent, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for r in _docs(sent):
        name, data = _upload(r)
        (folder / name).write_bytes(data)
    return folder


# ---------- фикстуры ----------


@pytest.fixture
def key(tmp_path) -> tuple[Path, str]:
    path = tmp_path / "keys" / "key.txt"
    path.parent.mkdir()
    return path, keygen(path)


async def _sql(dsn: str, sql: str) -> list:
    conn = await asyncpg.connect(dsn)
    try:
        if ";" in sql.strip().rstrip(";"):
            await conn.execute(sql)
            return []
        return await conn.fetch(sql)
    finally:
        await conn.close()


@pytest.fixture
async def cfg_tg(dsn: str, tmp_path: Path, key) -> BackupConfig:
    """База, файлы, ключ и Telegram; `part_size` подобран так, чтобы архив лёг ровно в две части."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "create table users (id int generated always as identity primary key, name text);"
            "create table purchases (id int generated always as identity primary key, user_id int);"
            "insert into users(name) values ('a'), ('b'), ('c'), ('SECRET-ROW-MARKER');"
            "insert into purchases(user_id) values (1), (2);"
        )
    finally:
        await conn.close()
    storage = tmp_path / "storage"
    (storage / "public/avatars").mkdir(parents=True)
    (storage / "private/cheat-sheets").mkdir(parents=True)
    (storage / "public/avatars/1.webp").write_bytes(os.urandom(20_000))
    (storage / "private/cheat-sheets/a.pdf").write_bytes(b"%PDF " + MARKER)
    (storage / "private/cheat-sheets/b.pdf").write_bytes(b"%PDF b")
    cfg = BackupConfig(
        project="demo",
        dsn=dsn,
        storage_dir=storage,
        backup_dir=tmp_path / "backups",
        pg_exec=[],
        age_recipient=key[1],
        telegram_token=TOKEN,
        telegram_chat_id=CHAT,
        alert_chat_ids=[ALERT_CHAT],
    )
    # размер зашифрованного архива: пробный прогон в отдельной папке; 0,6 от размера — всегда две части
    probe = dataclasses.replace(cfg, backup_dir=tmp_path / "probe")
    snap = await daily(probe, today=SUNDAY)
    tar, enc = tmp_path / "probe.tar", tmp_path / "probe.tar.age"
    make_archive(snap, tar)
    encrypt(tar, enc, key[1])
    cfg.part_size = int(enc.stat().st_size * 0.6)
    for p in (tar, enc):
        p.unlink()
    shutil.rmtree(tmp_path / "probe")
    return cfg


@pytest.fixture
async def target_dsn(pg_server: str):
    """Вторая пустая база — цель восстановления."""
    name = f"restore_{uuid.uuid4().hex}"
    conn = await asyncpg.connect(pg_server)
    try:
        await conn.execute(f'create database "{name}"')
    finally:
        await conn.close()
    parts = urlsplit(pg_server)
    yield urlunsplit(parts._replace(path=f"/{name}"))
    conn = await asyncpg.connect(pg_server)
    try:
        await conn.execute(f'drop database if exists "{name}" with (force)')
    finally:
        await conn.close()


def _snapshot(tmp_path: Path) -> Path:
    """Ручной снимок: db.dump, manifest.json, files/."""
    snap = tmp_path / "snap"
    (snap / "files/public/sub").mkdir(parents=True)
    (snap / "files/private").mkdir()
    (snap / "db.dump").write_bytes(b"DUMP")
    (snap / "manifest.json").write_text("{}")
    (snap / "files/public/sub/a.txt").write_bytes(b"A")
    (snap / "files/private/b.txt").write_bytes(b"B")
    return snap


# ---------- human_size ----------


@pytest.mark.parametrize(
    ("n", "text"),
    [
        (0, "0 Б"),
        (1023, "1023 Б"),
        (1024, "1,0 КБ"),
        (1536, "1,5 КБ"),
        (1024 * 1024, "1,0 МБ"),
        (55_300_000, "52,7 МБ"),
        (1024 * 1024 - 10, "1,0 МБ"),  # округление не даёт «1024,0 КБ»
        (5 * 1024**3, "5,0 ГБ"),
        (2000 * 1024**3, "2000,0 ГБ"),
    ],
)
def test_human_size(n, text):
    assert human_size(n) == text


# ---------- ключи ----------


def test_keygen_writes_private_key_once(tmp_path):
    out = tmp_path / "key.txt"
    pub = keygen(out)
    assert pub.startswith("age1") and _mode(out) == 0o600
    lines = out.read_text().strip().splitlines()
    assert lines[0].startswith("# created: ") and lines[1] == f"# public key: {pub}"
    assert lines[-1].startswith("AGE-SECRET-KEY-1")
    before = out.read_bytes()
    with pytest.raises(BackupError) as ei:
        keygen(out)
    assert out.read_bytes() == before and "AGE-SECRET-KEY" not in str(ei.value)


def test_keygen_file_not_overwritten_even_if_symlink(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("keep")
    link = tmp_path / "key.txt"
    link.symlink_to(victim)
    with pytest.raises(BackupError):
        keygen(link)
    assert victim.read_text() == "keep"


@pytest.mark.skipif(not shutil.which("age-keygen"), reason="нет age-keygen")
def test_keygen_file_is_valid_age_identity(tmp_path):
    out = tmp_path / "key.txt"
    pub = keygen(out)
    got = subprocess.run(["age-keygen", "-y", str(out)], capture_output=True, text=True, check=True)
    assert got.stdout.strip() == pub


# ---------- шифрование ----------


def test_encrypt_decrypt_roundtrip(tmp_path, key):
    src = tmp_path / "a.bin"
    src.write_bytes(os.urandom(300_000))
    enc, dec = tmp_path / "a.age", tmp_path / "a.out"
    encrypt(src, enc, key[1])
    assert enc.read_bytes().startswith(b"age-encryption.org/v1") and _mode(enc) == 0o600
    decrypt(enc, dec, key[0])
    assert dec.read_bytes() == src.read_bytes() and _mode(dec) == 0o600


def test_encrypt_rejects_bad_recipient_without_output(tmp_path):
    src = tmp_path / "a.bin"
    src.write_bytes(b"x")
    with pytest.raises(BackupError, match="получател"):
        encrypt(src, tmp_path / "a.age", "age1notakey")
    assert not (tmp_path / "a.age").exists()


def test_encrypt_does_not_overwrite_existing_output(tmp_path, key):
    src, dst = tmp_path / "a.bin", tmp_path / "a.age"
    src.write_bytes(b"x")
    dst.write_bytes(b"old")
    with pytest.raises(BackupError):
        encrypt(src, dst, key[1])
    assert dst.read_bytes() == b"old"


def test_decrypt_with_wrong_key_leaves_no_output(tmp_path, key):
    src, enc = tmp_path / "a.bin", tmp_path / "a.age"
    src.write_bytes(b"secret data")
    encrypt(src, enc, key[1])
    other = tmp_path / "other.txt"
    keygen(other)
    with pytest.raises(BackupError) as ei:
        decrypt(enc, tmp_path / "a.out", other)
    assert not (tmp_path / "a.out").exists()
    assert other.read_text().strip().splitlines()[-1] not in str(ei.value)


def test_decrypt_damaged_file_leaves_no_output(tmp_path, key):
    src, enc = tmp_path / "a.bin", tmp_path / "a.age"
    src.write_bytes(os.urandom(5000))
    encrypt(src, enc, key[1])
    data = bytearray(enc.read_bytes())
    data[-10] ^= 0xFF
    enc.write_bytes(bytes(data))
    with pytest.raises(BackupError):
        decrypt(enc, tmp_path / "a.out", key[0])
    assert not (tmp_path / "a.out").exists()


def test_decrypt_unreadable_or_bad_identity_file(tmp_path, key):
    src, enc = tmp_path / "a.bin", tmp_path / "a.age"
    src.write_bytes(b"x")
    encrypt(src, enc, key[1])
    with pytest.raises(BackupError, match="ключ"):
        decrypt(enc, tmp_path / "o1", tmp_path / "missing.txt")
    garbage = tmp_path / "garbage.txt"
    garbage.write_text("# nothing here\nAGE-SECRET-KEY-1NOTVALID\n")
    with pytest.raises(BackupError) as ei:
        decrypt(enc, tmp_path / "o2", garbage)
    assert "NOTVALID" not in str(ei.value)
    empty = tmp_path / "empty.txt"
    empty.write_text("# only comments\n")
    with pytest.raises(BackupError, match="ключ"):
        decrypt(enc, tmp_path / "o3", empty)
    assert not (tmp_path / "o1").exists() and not (tmp_path / "o2").exists() and not (tmp_path / "o3").exists()


@pytest.mark.skipif(not HAVE_AGE, reason="нет age")
def test_interop_split_parts_restored_by_age_cli(tmp_path, key):
    src = tmp_path / "a.tar"
    src.write_bytes(os.urandom(200_000))
    enc = tmp_path / "a.tar.age"
    encrypt(src, enc, key[1])
    parts = split(enc, 70_000)
    assert len(parts) == 3
    joined = tmp_path / "joined.age"
    with joined.open("wb") as f:
        for p in sorted(parts):
            f.write(p.read_bytes())
    got = subprocess.run(["age", "-d", "-i", str(key[0]), str(joined)], capture_output=True, check=True)
    assert got.stdout == src.read_bytes()


@pytest.mark.skipif(not HAVE_AGE, reason="нет age")
def test_interop_file_encrypted_by_age_cli_is_decrypted(tmp_path, key):
    src, enc = tmp_path / "a.bin", tmp_path / "a.age"
    src.write_bytes(os.urandom(50_000))
    subprocess.run(["age", "-r", key[1], "-o", str(enc), str(src)], check=True)
    decrypt(enc, tmp_path / "a.out", key[0])
    assert (tmp_path / "a.out").read_bytes() == src.read_bytes()


# ---------- архив ----------


def test_make_archive_layout_and_modes(tmp_path):
    snap = _snapshot(tmp_path)
    (snap / "files/public/empty").mkdir()
    out = make_archive(snap, tmp_path / "a.tar")
    assert out == tmp_path / "a.tar" and _mode(out) == 0o600
    with tarfile.open(out) as tar:
        members = tar.getmembers()
    names = [m.name for m in members]
    assert names == [
        "db.dump",
        "manifest.json",
        "files",
        "files/private",
        "files/private/b.txt",
        "files/public",
        "files/public/empty",
        "files/public/sub",
        "files/public/sub/a.txt",
    ]
    assert all(m.isreg() or m.isdir() for m in members)
    assert not any(n.startswith("/") or ".." in n.split("/") for n in names)
    with tarfile.open(out) as tar:
        assert tar.extractfile("files/public/sub/a.txt").read() == b"A"


def test_make_archive_is_deterministic(tmp_path):
    snap = _snapshot(tmp_path)
    a = make_archive(snap, tmp_path / "a.tar")
    b = make_archive(snap, tmp_path / "b.tar")
    assert a.read_bytes() == b.read_bytes()


def test_make_archive_skips_symlinks_and_stores_hardlinks_as_content(tmp_path):
    snap = _snapshot(tmp_path)
    os.link(snap / "files/private/b.txt", snap / "files/private/b-link.txt")
    (snap / "files/outside-link").symlink_to(tmp_path / "snap/db.dump")
    out = make_archive(snap, tmp_path / "a.tar")
    with tarfile.open(out) as tar:
        by_name = {m.name: m for m in tar.getmembers()}
        assert "files/outside-link" not in by_name
        for name in ("files/private/b.txt", "files/private/b-link.txt"):
            assert by_name[name].type == tarfile.REGTYPE
            assert tar.extractfile(name).read() == b"B"
        assert not any(m.islnk() or m.issym() for m in by_name.values())


def test_make_archive_requires_dump_and_manifest(tmp_path):
    snap = _snapshot(tmp_path)
    (snap / "db.dump").unlink()
    with pytest.raises(BackupError, match="db.dump"):
        make_archive(snap, tmp_path / "a.tar")
    assert not (tmp_path / "a.tar").exists()


# ---------- разбиение ----------


@pytest.mark.parametrize(("size", "part", "n"), [(10, 4, 3), (8, 4, 2), (3, 4, 1), (4, 4, 1)])
def test_split_join_boundaries(tmp_path, size, part, n):
    data = os.urandom(size)
    src = tmp_path / "x.tar.age"
    src.write_bytes(data)
    parts = split(src, part)
    assert len(parts) == n and all(p.stat().st_size > 0 for p in parts)
    assert parts[0].name == f"x.tar.age.part01of{n:02d}"
    assert all(_mode(p) == 0o600 for p in parts)
    out = join(tmp_path, tmp_path / "joined.age")
    assert out.read_bytes() == data


def test_split_twelve_parts_sort_by_name(tmp_path):
    data = os.urandom(120)
    src = tmp_path / "x.tar.age"
    src.write_bytes(data)
    parts = split(src, 10)
    assert [p.name for p in parts][0] == "x.tar.age.part01of12" and parts[-1].name == "x.tar.age.part12of12"
    assert b"".join(p.read_bytes() for p in sorted(parts)) == data


@pytest.mark.parametrize("bad", [0, -5])
def test_split_rejects_non_positive_part_size(tmp_path, bad):
    src = tmp_path / "x.age"
    src.write_bytes(b"abc")
    with pytest.raises(BackupError):
        split(src, bad)
    assert [p.name for p in tmp_path.iterdir()] == ["x.age"]


def test_split_rejects_empty_file(tmp_path):
    src = tmp_path / "x.age"
    src.write_bytes(b"")
    with pytest.raises(BackupError):
        split(src, 4)


def test_join_refuses_missing_or_mixed_parts(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    (d / "a.tar.age.part01of03").write_bytes(b"1")
    (d / "a.tar.age.part03of03").write_bytes(b"3")
    with pytest.raises(BackupError, match="02"):
        join(d, tmp_path / "o1")
    (d / "a.tar.age.part02of03").write_bytes(b"2")
    assert join(d, tmp_path / "o2").read_bytes() == b"123"
    (d / "b.tar.age.part01of03").write_bytes(b"x")  # часть другого архива
    with pytest.raises(BackupError, match="разных"):
        join(d, tmp_path / "o3")
    assert not (tmp_path / "o3").exists()


def test_join_refuses_wrong_total_and_duplicate_numbers(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    (d / "a.tar.age.part01of02").write_bytes(b"1")
    (d / "a.tar.age.part02of03").write_bytes(b"2")
    with pytest.raises(BackupError):
        join(d, tmp_path / "o1")
    for p in d.iterdir():
        p.unlink()
    (d / "a.tar.age.part01of03").write_bytes(b"1")
    (d / "a.tar.age.part001of03").write_bytes(b"1")
    (d / "a.tar.age.part03of03").write_bytes(b"3")
    with pytest.raises(BackupError):
        join(d, tmp_path / "o2")


def test_join_ignores_only_files_that_are_not_parts_at_all(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    (d / "a.tar.age.part01of01").write_bytes(b"1")
    (d / "notes.txt").write_text("не часть")
    (d / "a.tar.age.part1of1.bak").write_text("тоже не часть")
    assert join(d, tmp_path / "o").read_bytes() == b"1"


def test_join_empty_folder_or_directory_named_like_part(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    with pytest.raises(BackupError, match="частей"):
        join(d, tmp_path / "o1")
    (d / "a.tar.age.part01of01").mkdir()
    with pytest.raises(BackupError):
        join(d, tmp_path / "o2")
    assert not (tmp_path / "o2").exists()


# ---------- распаковка ----------


def _evil_tar(path: Path, member: tarfile.TarInfo, data: bytes = b"") -> Path:
    with tarfile.open(path, "w") as tar:
        tar.addfile(member, io.BytesIO(data) if member.isreg() else None)
    return path


def _member(name: str, kind=tarfile.REGTYPE, size: int = 4, link: str = "") -> tarfile.TarInfo:
    m = tarfile.TarInfo(name)
    m.type, m.size, m.linkname, m.mode = kind, size if kind == tarfile.REGTYPE else 0, link, 0o644
    return m


@pytest.mark.parametrize(
    "member",
    [
        _member("../evil"),
        _member("files/../../evil"),
        _member("/tmp/abs-evil"),
        _member("files/link", tarfile.SYMTYPE, link="/etc"),
        _member("files/hard", tarfile.LNKTYPE, link="db.dump"),
        _member("files/fifo", tarfile.FIFOTYPE),
        _member("etc/other"),
        _member("files/./x"),
    ],
    ids=["dotdot", "nested-dotdot", "absolute", "symlink", "hardlink", "fifo", "unknown-top", "dot-part"],
)
def test_safe_extract_refuses_bad_members(tmp_path, member):
    tar = _evil_tar(tmp_path / "evil.tar", member, b"evil")
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(BackupError):
        shipping._safe_extract(tar, dest)
    assert not (tmp_path / "evil").exists() and not Path("/tmp/abs-evil").exists()
    assert list(dest.iterdir()) == []


def test_safe_extract_good_archive_keeps_private_modes(tmp_path):
    out = make_archive(_snapshot(tmp_path), tmp_path / "a.tar")
    dest = tmp_path / "dest"
    dest.mkdir()
    shipping._safe_extract(out, dest)
    assert (dest / "files/public/sub/a.txt").read_bytes() == b"A" and _mode(dest / "files/public/sub/a.txt") == 0o600
    assert _mode(dest / "files/public") == 0o700


# ---------- ленивые зависимости ----------


def test_import_works_without_pyrage_and_httpx():
    code = (
        "import sys; sys.modules['pyrage']=None; sys.modules['httpx']=None;"
        "import duckbase, duckbase.backup, duckbase.shipping, duckbase.telegram"
    )
    subprocess.run([sys.executable, "-c", code], check=True, capture_output=True)


def test_missing_pyrage_gives_install_hint(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "pyrage", None)
    (tmp_path / "a").write_bytes(b"x")
    with pytest.raises(BackupError, match=r"duckbase\[backup\]"):
        encrypt(tmp_path / "a", tmp_path / "b", "age1x")
    with pytest.raises(BackupError, match=r"duckbase\[backup\]"):
        keygen(tmp_path / "k")
    assert not (tmp_path / "k").exists()


async def test_missing_httpx_gives_install_hint(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "httpx", None)
    with pytest.raises(BackupError, match=r"duckbase\[backup\]"):
        await telegram.send_message(TOKEN, CHAT, "x")


# ---------- тревога ----------


async def test_alert_text_cut_and_sent_to_every_chat(cfg_tg, sent):
    cfg_tg.alert_chat_ids = ["1", "2"]
    await alert(cfg_tg, "архив", RuntimeError("x" * 1000))
    assert [_form(r)["chat_id"] for r in _msgs(sent)] == ["1", "2"]
    text = _form(sent[0])["text"]
    assert text == "🔴 Бэкап demo: сбой на шаге «архив»\n" + "x" * 500


async def test_alert_redacts_token_and_passwords(cfg_tg, sent):
    cfg_tg.dsn = "postgresql://app:pa55w0rd@h/db"
    cfg_tg.tools_dsn = "postgresql://postgres:t00lsPW@h/db"
    err = RuntimeError(f"fail {TOKEN} {cfg_tg.dsn} t00lsPW")
    await alert(cfg_tg, "отправка", err)
    text = _form(sent[0])["text"]
    for secret in (TOKEN, "pa55w0rd", "t00lsPW"):
        assert secret not in text


async def test_alert_one_chat_failing_does_not_stop_others(cfg_tg, sent):
    cfg_tg.alert_chat_ids = ["bad", "good"]

    def responder(req):
        if _form(req)["chat_id"] == "bad":
            return httpx.Response(400, json={"ok": False, "description": "chat not found"})
        return httpx.Response(200, json={"ok": True})

    sent.responder = responder
    await alert(cfg_tg, "архив", RuntimeError("e"))
    assert [_form(r)["chat_id"] for r in _msgs(sent)] == ["bad", "good"]


async def test_alert_without_token_or_chats_is_silent(cfg_tg, sent):
    cfg_tg.telegram_token = None
    await alert(cfg_tg, "архив", RuntimeError("e"))
    cfg_tg.telegram_token, cfg_tg.alert_chat_ids = TOKEN, []
    await alert(cfg_tg, "архив", RuntimeError("e"))
    assert sent == []


# ---------- weekly ----------


async def test_weekly_sends_only_encrypted_parts_and_summary(cfg_tg, sent, key):
    await weekly(cfg_tg, today=SUNDAY)
    docs = _docs(sent)
    assert len(docs) == 2  # part_size подобран под 2 части
    assert _upload(docs[0])[1].startswith(b"age-encryption.org/v1")
    assert [_upload(r)[0] for r in docs] == ["demo-2026-11-29.tar.age.part01of02", "demo-2026-11-29.tar.age.part02of02"]
    assert [_form(r)["caption"] for r in docs] == ["demo · 2026-11-29 · часть 1/2", "demo · 2026-11-29 · часть 2/2"]
    assert all(_form(r)["chat_id"] == CHAT for r in docs)
    assert all(r.url.path.startswith(f"/bot{TOKEN}/") for r in sent)
    assert MARKER not in b"".join(r.content for r in docs)
    assert sent[-1] is _msgs(sent)[-1] and len(_msgs(sent)) == 1  # итог — последний запрос и единственный

    snap = cfg_tg.backup_dir / "daily/2026-11-29"
    manifest = json.loads((snap / "manifest.json").read_text())
    archive = b"".join(_upload(r)[1] for r in docs)
    files_size = sum(f["size"] for f in manifest["files"].values())
    assert _form(sent[-1]) == {
        "chat_id": CHAT,
        "text": (
            "✅ Бэкап demo за 29.11.2026\n"
            f"База: 6 строк в 2 таблицах, {human_size((snap / 'db.dump').stat().st_size)}\n"
            f"Файлы: 3 шт., {human_size(files_size)}\n"
            f"Архив: {human_size(len(archive))}, частей: 2\n"
            f"SHA-256: {hashlib.sha256(archive).hexdigest()[:16]}\n"
            "Проверка восстановления пройдена"
        ),
    }
    assert not list(cfg_tg.backup_dir.rglob("*.tar")) and not list(cfg_tg.backup_dir.rglob("*.part*"))
    assert not list(cfg_tg.backup_dir.rglob("*.age")) and not (cfg_tg.backup_dir / "outbox").exists()


async def test_weekly_archive_decrypts_to_the_backup(cfg_tg, sent, key, tmp_path):
    await weekly(cfg_tg, today=SUNDAY)
    parts = _save_parts(sent, tmp_path / "parts")
    joined, tar = tmp_path / "j.age", tmp_path / "j.tar"
    decrypt(join(parts, joined), tar, key[0])
    assert MARKER in tar.read_bytes()
    with tarfile.open(tar) as t:
        names = t.getnames()
    assert names[:2] == ["db.dump", "manifest.json"] and "files/public/avatars/1.webp" in names


async def test_weekly_working_files_are_private_and_removed(cfg_tg, sent):
    seen: dict[str, int] = {}

    def responder(req):
        if req.url.path.endswith("/sendDocument") and not seen:
            outbox = cfg_tg.backup_dir / "outbox"
            seen["dir"] = _mode(outbox)
            for p in outbox.iterdir():
                seen[p.name] = _mode(p)
        return httpx.Response(200, json={"ok": True})

    sent.responder = responder
    await weekly(cfg_tg, today=SUNDAY)
    assert seen.pop("dir") == 0o700
    assert set(seen.values()) == {0o600}
    # незашифрованного tar к моменту отправки уже нет
    assert not any(name.endswith(".tar") for name in seen) and any(name.endswith(".part01of02") for name in seen)
    assert not (cfg_tg.backup_dir / "outbox").exists()


async def test_weekly_cleans_leftover_outbox_of_killed_run(cfg_tg, sent):
    outbox = cfg_tg.backup_dir / "outbox"
    outbox.mkdir(parents=True)
    (outbox / "old.tar").write_bytes(b"PLAIN LEFTOVER")
    await weekly(cfg_tg, today=SUNDAY)
    assert not outbox.exists() and len(_docs(sent)) == 2


async def test_weekly_without_recipient_sends_nothing(cfg_tg, sent):
    cfg_tg.age_recipient = None
    with pytest.raises(BackupError):
        await weekly(cfg_tg, today=SUNDAY)
    assert _docs(sent) == []
    (msg,) = _msgs(sent)
    assert _form(msg)["chat_id"] == ALERT_CHAT and "сбой на шаге" in _form(msg)["text"]
    assert not (cfg_tg.backup_dir / "daily").exists()  # ничего не выгружалось


async def test_weekly_without_token_sends_nothing_and_raises(cfg_tg, sent):
    cfg_tg.telegram_token = None
    with pytest.raises(BackupError, match="токен"):
        await weekly(cfg_tg, today=SUNDAY)
    assert sent == [] and not (cfg_tg.backup_dir / "daily").exists()


async def test_weekly_without_chat_raises_and_alerts(cfg_tg, sent):
    cfg_tg.telegram_chat_id = None
    with pytest.raises(BackupError, match="чат"):
        await weekly(cfg_tg, today=SUNDAY)
    assert _docs(sent) == [] and len(_msgs(sent)) == 1


@pytest.mark.parametrize("size", [0, -1, 49 * 1024 * 1024 + 1])
async def test_weekly_rejects_bad_part_size_before_doing_anything(cfg_tg, sent, size):
    cfg_tg.part_size = size
    with pytest.raises(BackupError, match="part_size"):
        await weekly(cfg_tg, today=SUNDAY)
    assert _docs(sent) == [] and not (cfg_tg.backup_dir / "daily").exists()


async def test_weekly_with_failed_verify_sends_alert_only(cfg_tg, sent, monkeypatch):
    async def bad_verify(cfg, snap):
        raise BackupError("users: в манифесте 4, в восстановленной базе 3")

    monkeypatch.setattr(shipping, "_verify_locked", bad_verify)
    with pytest.raises(BackupError, match="в манифесте 4"):
        await weekly(cfg_tg, today=SUNDAY)
    assert _docs(sent) == []
    (msg,) = _msgs(sent)
    assert _form(msg)["chat_id"] == ALERT_CHAT
    assert "сбой на шаге «проверка восстановлением»" in _form(msg)["text"] and "в манифесте 4" in _form(msg)["text"]
    assert not (cfg_tg.backup_dir / "outbox").exists()


async def test_weekly_failed_daily_alerts_with_step_name(cfg_tg, sent, monkeypatch):
    async def bad_daily(cfg, today, daily_dir, weekly_dir):
        raise BackupError("pg_dump упал")

    monkeypatch.setattr(shipping, "_daily_locked", bad_daily)
    with pytest.raises(BackupError, match="pg_dump упал"):
        await weekly(cfg_tg, today=SUNDAY)
    assert "«ежедневная копия»" in _form(_msgs(sent)[0])["text"] and _docs(sent) == []


async def test_weekly_unexpected_error_is_wrapped_and_unencrypted_tar_removed(cfg_tg, sent, monkeypatch):
    seen: dict[str, bool] = {}

    def broken_encrypt(src, dst, recipient):
        seen["tar_existed"] = Path(src).is_file()
        raise RuntimeError(f"kaboom {TOKEN}")

    monkeypatch.setattr(shipping, "encrypt", broken_encrypt)
    with pytest.raises(BackupError, match="шифрование") as ei:
        await weekly(cfg_tg, today=SUNDAY)
    assert seen["tar_existed"] and TOKEN not in str(ei.value)
    assert not (cfg_tg.backup_dir / "outbox").exists() and _docs(sent) == []
    assert "«шифрование»" in _form(_msgs(sent)[0])["text"] and TOKEN not in _form(_msgs(sent)[0])["text"]


async def test_weekly_part_send_failure_alerts_and_cleans_up(cfg_tg, sent):
    def responder(req):
        if req.url.path.endswith("/sendDocument") and len(_docs(sent)) == 2:
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: file is too big"})
        return httpx.Response(200, json={"ok": True})

    sent.responder = responder
    with pytest.raises(BackupError, match="too big"):
        await weekly(cfg_tg, today=SUNDAY)
    alerts = [r for r in _msgs(sent) if _form(r)["chat_id"] == ALERT_CHAT]
    assert len(alerts) == 1 and "«отправка части 2/2»" in _form(alerts[0])["text"]
    assert not (cfg_tg.backup_dir / "outbox").exists()
    assert (cfg_tg.backup_dir / "daily/2026-11-29/db.dump").is_file()  # локальная копия на месте


async def test_weekly_alert_failure_does_not_mask_original_error(cfg_tg, sent, monkeypatch):
    async def bad_verify(cfg, snap):
        raise BackupError("исходная ошибка")

    monkeypatch.setattr(shipping, "_verify_locked", bad_verify)
    sent.responder = lambda req: httpx.Response(500, json={"ok": False, "description": "boom"})
    with pytest.raises(BackupError, match="исходная ошибка"):
        await weekly(cfg_tg, today=SUNDAY)


async def test_weekly_refuses_while_another_weekly_runs(cfg_tg, sent):
    backup._mkdir_private(cfg_tg.backup_dir, parents=True)
    fd = backup._acquire_lock(cfg_tg.backup_dir, ".weekly.lock")
    try:
        with pytest.raises(BackupError, match="уже выполняется"):
            await weekly(cfg_tg, today=SUNDAY)
    finally:
        os.close(fd)
    assert _docs(sent) == []


# ---------- restore ----------


async def _weekly_parts(cfg, sent, tmp_path) -> Path:
    await weekly(cfg, today=SUNDAY)
    return _save_parts(sent, tmp_path / "parts")


async def test_restore_roundtrip_into_empty_target(cfg_tg, sent, key, tmp_path, target_dsn):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    target_storage = tmp_path / "new-storage"
    out = await restore(parts, key[0], target_dsn=target_dsn, target_storage=target_storage)
    assert out == parts / "restored" and _mode(out) == 0o700
    users = [r["name"] for r in await _sql(target_dsn, "select name from users order by id")]
    assert users == ["a", "b", "c", "SECRET-ROW-MARKER"]
    assert [r["user_id"] for r in await _sql(target_dsn, "select user_id from purchases order by id")] == [1, 2]
    for rel in ("public/avatars/1.webp", "private/cheat-sheets/a.pdf", "private/cheat-sheets/b.pdf"):
        assert (target_storage / rel).read_bytes() == (cfg_tg.storage_dir / rel).read_bytes()
        assert _mode(target_storage / rel) == 0o644
    assert _mode(target_storage / "public") == 0o755 and _mode(target_storage / "private/cheat-sheets") == 0o755
    # рабочие файлы убраны: рядом с частями только части и restored/
    assert sorted(p.name for p in parts.iterdir()) == [
        "demo-2026-11-29.tar.age.part01of02",
        "demo-2026-11-29.tar.age.part02of02",
        "restored",
    ]


async def test_restore_without_targets_unpacks_and_checks_manifest(cfg_tg, sent, key, tmp_path):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    out = await restore(parts, key[0])
    assert (out / "db.dump").is_file() and (out / "manifest.json").is_file()
    assert (out / "files/public/avatars/1.webp").read_bytes() == (
        cfg_tg.storage_dir / "public/avatars/1.webp"
    ).read_bytes()
    assert not any(p.name.endswith((".tar", ".age")) for p in parts.iterdir())


async def test_restore_refuses_non_empty_target_database(cfg_tg, sent, key, tmp_path, target_dsn):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    await _sql(target_dsn, "create table live (id int); insert into live values (1)")
    with pytest.raises(BackupError, match="не пуст"):
        await restore(parts, key[0], target_dsn=target_dsn, target_storage=tmp_path / "st")
    assert [r["id"] for r in await _sql(target_dsn, "select id from live")] == [1]
    assert not (tmp_path / "st").exists() and not (parts / "restored").exists()


@pytest.mark.parametrize("what", ["view", "sequence"])
async def test_restore_refuses_target_with_any_relation(cfg_tg, sent, key, tmp_path, target_dsn, what):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    await _sql(target_dsn, "create view v as select 1" if what == "view" else "create sequence s")
    with pytest.raises(BackupError, match="не пуст"):
        await restore(parts, key[0], target_dsn=target_dsn)


async def test_restore_refuses_non_empty_storage_before_touching_database(cfg_tg, sent, key, tmp_path, target_dsn):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    st = tmp_path / "st"
    st.mkdir()
    (st / "keep.txt").write_text("keep")
    with pytest.raises(BackupError, match="не пуст"):
        await restore(parts, key[0], target_dsn=target_dsn, target_storage=st)
    assert (
        await _sql(
            target_dsn, "select 1 from pg_class c join pg_namespace n on n.oid=c.relnamespace where nspname='public'"
        )
        == []
    )
    assert (st / "keep.txt").read_text() == "keep"


async def test_restore_with_wrong_key_fails_cleanly(cfg_tg, sent, key, tmp_path, target_dsn):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    other = tmp_path / "other.txt"
    keygen(other)
    with pytest.raises(BackupError):
        await restore(parts, other, target_dsn=target_dsn, target_storage=tmp_path / "st")
    assert (
        await _sql(
            target_dsn, "select 1 from pg_class c join pg_namespace n on n.oid=c.relnamespace where nspname='public'"
        )
        == []
    )
    assert not (tmp_path / "st").exists()
    assert sorted(p.name for p in parts.iterdir()) == [
        "demo-2026-11-29.tar.age.part01of02",
        "demo-2026-11-29.tar.age.part02of02",
    ]


async def test_restore_refuses_non_empty_restored_folder(cfg_tg, sent, key, tmp_path):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    (parts / "restored").mkdir()
    (parts / "restored/mine.txt").write_text("mine")
    with pytest.raises(BackupError, match="restored"):
        await restore(parts, key[0])
    assert (parts / "restored/mine.txt").read_text() == "mine"


def _tampered_parts(tmp_path, key, tamper) -> Path:
    snap = _snapshot(tmp_path)
    files = {
        "files/public/sub/a.txt": {"size": 1, "sha256": hashlib.sha256(b"A").hexdigest()},
        "files/private/b.txt": {"size": 1, "sha256": hashlib.sha256(b"B").hexdigest()},
    }
    manifest = {
        "counts": {},
        "files": {k.removeprefix("files/"): v for k, v in files.items()},
        "db_dump_sha256": hashlib.sha256(b"DUMP").hexdigest(),
    }
    (snap / "manifest.json").write_text(json.dumps(manifest))
    tamper(snap)
    tar, enc = tmp_path / "x.tar", tmp_path / "work" / "demo-2026-11-29.tar.age"
    enc.parent.mkdir()
    make_archive(snap, tar)
    encrypt(tar, enc, key[1])
    parts = tmp_path / "parts"
    parts.mkdir()
    for p in split(enc, 10_000):
        shutil.move(p, parts / p.name)
    return parts


@pytest.mark.parametrize(
    "tamper",
    [
        lambda s: (s / "files/private/b.txt").write_bytes(b"X"),
        lambda s: (s / "files/private/b.txt").unlink(),
        lambda s: (s / "files/private/extra.txt").write_bytes(b"E"),
        lambda s: (s / "db.dump").write_bytes(b"DUMP!"),
    ],
    ids=["changed-content", "missing-file", "extra-file", "dump-changed"],
)
async def test_restore_always_checks_manifest(tmp_path, key, tamper):
    parts = _tampered_parts(tmp_path, key, tamper)
    with pytest.raises(BackupError):
        await restore(parts, key[0])
    assert not (parts / "restored").exists()  # открытые персональные данные не оставляем


async def test_restore_untampered_manual_archive_passes(tmp_path, key):
    parts = _tampered_parts(tmp_path, key, lambda s: None)
    out = await restore(parts, key[0])
    assert (out / "files/private/b.txt").read_bytes() == b"B"


async def test_restore_refuses_malicious_archive(tmp_path, key):
    evil = _evil_tar(tmp_path / "evil.tar", _member("../evil"), b"evil")
    enc = tmp_path / "work" / "demo-2026-11-29.tar.age"
    enc.parent.mkdir()
    encrypt(evil, enc, key[1])
    parts = tmp_path / "parts"
    parts.mkdir()
    for p in split(enc, 10_000):
        shutil.move(p, parts / p.name)
    with pytest.raises(BackupError):
        await restore(parts, key[0])
    assert not (tmp_path / "evil").exists() and not (parts.parent / "evil").exists()


async def test_restore_failure_after_database_says_what_was_written(
    cfg_tg, sent, key, tmp_path, target_dsn, monkeypatch
):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)

    def broken_copy(*args, **kwargs):
        raise OSError("диск полон")

    monkeypatch.setattr(shipping, "_copy_files", broken_copy)
    with pytest.raises(BackupError, match="База уже восстановлена"):
        await restore(parts, key[0], target_dsn=target_dsn, target_storage=tmp_path / "st")


# ---------- замок .lock на всём пути daily -> verify -> архив ----------


async def test_weekly_holds_lock_until_archive_is_built(cfg_tg, sent, key, tmp_path, monkeypatch):
    verified: dict[str, bytes] = {}
    real_verify, real_archive = shipping._verify_locked, shipping.make_archive

    async def spy_verify(cfg, snapshot):
        result = await real_verify(cfg, snapshot)
        verified["manifest"] = (snapshot / "manifest.json").read_bytes()
        return result

    def hooked_archive(snapshot, out):
        # между проверкой и сборкой архива параллельный daily за ту же дату отказывает
        with pytest.raises(BackupError, match="уже выполняется"):
            asyncio.run(daily(cfg_tg, today=SUNDAY))
        return real_archive(snapshot, out)

    monkeypatch.setattr(shipping, "_verify_locked", spy_verify)
    monkeypatch.setattr(shipping, "make_archive", hooked_archive)
    await weekly(cfg_tg, today=SUNDAY)

    parts = _save_parts(sent, tmp_path / "parts")
    decrypt(join(parts, tmp_path / "j.age"), tmp_path / "j.tar", key[0])
    with tarfile.open(tmp_path / "j.tar") as t:
        assert t.extractfile("manifest.json").read() == verified["manifest"]
    # после успеха замок отпущен
    await daily(cfg_tg, today=SUNDAY)


@pytest.mark.parametrize("fail_at", ["_daily_locked", "_verify_locked", "make_archive", "encrypt"])
async def test_weekly_releases_locks_after_failure_of_each_step(cfg_tg, sent, monkeypatch, fail_at):
    if fail_at == "_daily_locked":

        async def boom(*args):
            raise BackupError("сбой")
    elif fail_at == "_verify_locked":

        async def boom(*args):
            raise BackupError("сбой")
    else:

        def boom(*args):
            raise BackupError("сбой")

    monkeypatch.setattr(shipping, fail_at, boom)
    with pytest.raises(BackupError, match="сбой"):
        await weekly(cfg_tg, today=SUNDAY)
    monkeypatch.undo()
    await daily(cfg_tg, today=SUNDAY)
    for name in (".lock", ".weekly.lock"):
        os.close(backup._acquire_lock(cfg_tg.backup_dir, name))


async def test_weekly_refuses_when_daily_lock_is_busy(cfg_tg, sent):
    backup._mkdir_private(cfg_tg.backup_dir, parents=True)
    fd = backup._acquire_lock(cfg_tg.backup_dir)
    try:
        with pytest.raises(BackupError, match="уже выполняется"):
            await weekly(cfg_tg, today=SUNDAY)
    finally:
        os.close(fd)
    (msg,) = _msgs(sent)
    assert "«настройка»" in _form(msg)["text"] and _docs(sent) == []
    os.close(backup._acquire_lock(cfg_tg.backup_dir, ".weekly.lock"))  # и .weekly.lock не остался занят


# ---------- owner_role ----------


@pytest.fixture
async def app_role(pg_server):
    name = f"app_{uuid.uuid4().hex[:10]}"
    await _sql(pg_server, f"create role {name} login")
    yield name
    try:
        await _sql(pg_server, f"drop role if exists {name}")
    except asyncpg.PostgresError:  # источник ещё мог владеть объектами; кластер временный
        pass


def _with(dsn: str, *, db: str | None = None, user: str | None = None) -> str:
    parts = urlsplit(dsn)
    netloc = parts.netloc if user is None else f"{user}@{parts.netloc.split('@')[-1]}"
    return urlunsplit(parts._replace(netloc=netloc, path=f"/{db}" if db else parts.path))


async def test_restore_owner_role_gives_app_role_the_objects(app_role, cfg_tg, sent, key, tmp_path, pg_server):
    await _sql(cfg_tg.dsn, f"alter table users owner to {app_role}; alter table purchases owner to {app_role}")
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    name = f"restore_{uuid.uuid4().hex}"
    await _sql(pg_server, f'create database "{name}" owner {app_role}')
    superuser_dsn = _with(pg_server, db=name)
    try:
        await restore(parts, key[0], target_dsn=superuser_dsn, owner_role=app_role)
        app_dsn = _with(pg_server, db=name, user=app_role)
        assert [r["name"] for r in await _sql(app_dsn, "select name from users order by id")][-1] == "SECRET-ROW-MARKER"
        await _sql(app_dsn, "insert into users(name) values ('new')")  # и последовательность доступна приложению
        owners = await _sql(app_dsn, "select tableowner from pg_tables where schemaname = 'public'")
        assert {r["tableowner"] for r in owners} == {app_role}
    finally:
        await _sql(pg_server, f'drop database if exists "{name}" with (force)')


async def test_restore_without_owner_role_objects_belong_to_restoring_role(cfg_tg, sent, key, tmp_path, target_dsn):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    await restore(parts, key[0], target_dsn=target_dsn)
    owners = await _sql(target_dsn, "select tableowner from pg_tables where schemaname = 'public'")
    assert {r["tableowner"] for r in owners} == {urlsplit(target_dsn).username}


def _parts_of(snap: Path, tmp_path: Path, recipient: str) -> Path:
    """Части архива из готовой ежедневной копии — без Telegram."""
    tar, enc = tmp_path / "x.tar", tmp_path / "enc" / "demo-2026-11-29.tar.age"
    enc.parent.mkdir()
    make_archive(snap, tar)
    encrypt(tar, enc, recipient)
    parts = tmp_path / "parts"
    parts.mkdir()
    for p in split(enc, 64 * 1024):
        shutil.move(p, parts / p.name)
    return parts


async def test_restore_without_owner_role_ignores_grants_to_roles_missing_here(pg_server, tmp_path, key, target_dsn):
    # восстановление на другой машине: ролей с сервера там нет, GRANT им не должен обрывать pg_restore
    tag = uuid.uuid4().hex[:8]
    owner, reader, src = f"own_{tag}", f"rd_{tag}", f"src_{tag}"
    await _sql(pg_server, f"create role {owner}; create role {reader}")
    await _sql(pg_server, f"create database {src}")
    try:
        src_dsn = _with(pg_server, db=src)
        await _sql(
            src_dsn,
            f"create table t (id int primary key, v text); insert into t values (1, 'a'), (2, 'b'); "
            f"alter table t owner to {owner}; grant select on t to {reader}",
        )
        storage = tmp_path / "storage"
        (storage / "public").mkdir(parents=True)
        (storage / "private").mkdir()
        cfg = BackupConfig(project="demo", dsn=src_dsn, storage_dir=storage, backup_dir=tmp_path / "bk", pg_exec=[])
        parts = _parts_of(await daily(cfg, today=SUNDAY), tmp_path, key[1])
    finally:
        await _sql(pg_server, f"drop database if exists {src} with (force)")
        await _sql(pg_server, f"drop role if exists {owner}; drop role if exists {reader}")
    await restore(parts, key[0], target_dsn=target_dsn)
    assert [r["v"] for r in await _sql(target_dsn, "select v from t order by id")] == ["a", "b"]


async def test_restore_owner_role_without_target_database_is_refused(tmp_path, key):
    with pytest.raises(BackupError, match="owner_role"):
        await restore(tmp_path, key[0], owner_role="demo")


@pytest.mark.parametrize("bad", ["", "1abc", "a b", "x; drop table t", 'a"b', "a" * 64, "-r"])
async def test_restore_rejects_bad_owner_role_name(tmp_path, key, bad):
    with pytest.raises(BackupError, match="owner_role"):
        await restore(tmp_path, key[0], target_dsn="postgresql://x@127.0.0.1:1/db", owner_role=bad)


async def test_restore_unknown_owner_role_fails_before_touching_targets(cfg_tg, sent, key, tmp_path, target_dsn):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    with pytest.raises(BackupError, match="нет роли"):
        await restore(parts, key[0], target_dsn=target_dsn, target_storage=tmp_path / "st", owner_role="no_such_role_x")
    assert (
        await _sql(
            target_dsn, "select 1 from pg_class c join pg_namespace n on n.oid=c.relnamespace where nspname='public'"
        )
        == []
    )
    assert not (tmp_path / "st").exists() and not (parts / "restored").exists()


# ---------- join: размеры частей ----------


@pytest.mark.parametrize(
    ("sizes", "odd"),
    [((4, 2, 4, 4), 2), ((2, 4, 4), 1), ((4, 4, 5), 3), ((4, 4, 4, 1), None)],
    ids=["truncated-middle", "truncated-first", "last-bigger", "short-last-ok"],
)
def test_join_checks_part_sizes(tmp_path, sizes, odd):
    d = tmp_path / "d"
    d.mkdir()
    for i, size in enumerate(sizes, 1):
        (d / f"a.tar.age.part{i:02d}of{len(sizes):02d}").write_bytes(b"x" * size)
    if odd is None:
        assert join(d, tmp_path / "o").stat().st_size == sum(sizes)
        return
    with pytest.raises(BackupError, match=f"part{odd:02d}of") as ei:
        join(d, tmp_path / "o")
    assert "азмер" in str(ei.value) and not (tmp_path / "o").exists()


# ---------- restore: сообщение при неудачной расшифровке ----------


async def test_restore_decrypt_failure_reports_joined_checksum(cfg_tg, sent, key, tmp_path):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    other = tmp_path / "other.txt"
    keygen(other)
    with pytest.raises(BackupError) as ei:
        await restore(parts, other)
    joined = b"".join(p.read_bytes() for p in sorted(parts.glob("*.part*")))
    text = str(ei.value)
    assert hashlib.sha256(joined).hexdigest()[:16] in text
    assert "ключ" in text and "повреждены" in text and "разных запусков" in text and "SHA-256" in text
    # а само SHA-256 то же, что в итоговом сообщении
    assert f"SHA-256: {hashlib.sha256(joined).hexdigest()[:16]}" in _form(_msgs(sent)[-1])["text"]


async def test_restore_bad_identity_file_keeps_its_own_message(cfg_tg, sent, key, tmp_path):
    parts = await _weekly_parts(cfg_tg, sent, tmp_path)
    with pytest.raises(BackupError, match="закрытым ключом"):
        await restore(parts, tmp_path / "missing.txt")


# ---------- очистка outbox ----------


def _break_cleanup(monkeypatch):
    real = shipping._rmtree

    def broken(path):
        if Path(path).is_dir() and any(Path(path).iterdir()):
            raise OSError("не удалось")
        real(path)

    monkeypatch.setattr(shipping, "_rmtree", broken)


async def test_cleanup_failure_does_not_replace_original_error(cfg_tg, sent, monkeypatch):
    _break_cleanup(monkeypatch)

    def responder(req):
        if req.url.path.endswith("/sendDocument") and len(_docs(sent)) == 2:
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: file is too big"})
        return httpx.Response(200, json={"ok": True})

    sent.responder = responder
    with pytest.raises(BackupError, match="too big"):
        await weekly(cfg_tg, today=SUNDAY)


async def test_cleanup_failure_after_success_is_reported_with_path(cfg_tg, sent, monkeypatch):
    _break_cleanup(monkeypatch)
    with pytest.raises(BackupError, match="outbox"):
        await weekly(cfg_tg, today=SUNDAY)
    texts = [_form(r)["text"] for r in _msgs(sent) if _form(r)["chat_id"] == ALERT_CHAT]
    assert len(texts) == 1 and "«очистка»" in texts[0]


# ---------- _redact: пароль в разных видах ----------


async def test_alert_redacts_percent_encoded_and_decoded_password(cfg_tg, sent):
    cfg_tg.dsn = "postgresql://app:p%40ss%2Fw0rd@h/db"
    await alert(cfg_tg, "отправка", RuntimeError("raw p%40ss%2Fw0rd decoded p@ss/w0rd end"))
    text = _form(sent[0])["text"]
    assert "p%40ss" not in text and "p@ss/w0rd" not in text and "w0rd" not in text
