"""Telegram: отправка документов и сообщений, повторы, токен не попадает в ошибки и логи."""

import logging
import traceback

import httpx
import pytest

from duckbase import telegram
from duckbase.errors import BackupError

TOKEN = "123456:SECRET-token_XYZ"
CHAT = "-100777"


@pytest.fixture
def waits(monkeypatch):
    """Ожидания между попытками записываются, а не выполняются."""
    calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(telegram, "_sleep", fake_sleep)
    return calls


@pytest.fixture
def net(monkeypatch):
    """Поддельный транспорт: `net.handler(request, n)` отвечает на n-й запрос; запросы и тайм-ауты копятся."""

    class Net:
        requests: list[httpx.Request]
        timeouts: list[httpx.Timeout]

        def __init__(self):
            self.requests, self.timeouts = [], []
            self.handler = lambda request, n: httpx.Response(200, json={"ok": True, "result": {}})

    state = Net()

    def factory(timeout):
        state.timeouts.append(timeout)

        def handle(request: httpx.Request) -> httpx.Response:
            state.requests.append(request)
            return state.handler(request, len(state.requests))

        return httpx.AsyncClient(transport=httpx.MockTransport(handle), timeout=timeout)

    monkeypatch.setattr(telegram, "_make_client", factory)
    return state


def _no_token(exc: BaseException) -> None:
    text = str(exc) + repr(exc) + "".join(traceback.format_exception(exc))
    assert TOKEN not in text and "SECRET-token" not in text


async def test_send_message_posts_form_with_explicit_timeouts(net, waits):
    await telegram.send_message(TOKEN, CHAT, "привет")
    (req,) = net.requests
    assert req.url.path == f"/bot{TOKEN}/sendMessage"
    body = req.content.decode()
    assert "chat_id=-100777" in body and "text=" in body
    t = net.timeouts[0]
    assert (t.connect, t.read, t.write) == (10, 30, 30)
    assert waits == []


async def test_send_document_uploads_file_with_long_timeouts(net, tmp_path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"PAYLOAD")
    await telegram.send_document(TOKEN, CHAT, f, "подпись")
    (req,) = net.requests
    assert req.url.path == f"/bot{TOKEN}/sendDocument"
    assert b"PAYLOAD" in req.content and b'filename="a.bin"' in req.content
    assert "подпись".encode() in req.content
    t = net.timeouts[0]
    assert (t.connect, t.read, t.write) == (10, 120, 120)


async def test_ok_false_raises_with_description_and_no_token(net, waits):
    net.handler = lambda r, n: httpx.Response(
        400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
    )
    with pytest.raises(BackupError, match="chat not found") as ei:
        await telegram.send_message(TOKEN, CHAT, "x")
    _no_token(ei.value)
    assert len(net.requests) == 1 and waits == []  # другие ответы не повторяются


async def test_non_json_answer_is_error_without_retry(net, waits):
    net.handler = lambda r, n: httpx.Response(502, text="<html>Bad Gateway</html>")
    with pytest.raises(BackupError, match="502") as ei:
        await telegram.send_message(TOKEN, CHAT, "x")
    _no_token(ei.value)
    assert len(net.requests) == 1


async def test_timeout_is_retried_then_fails_without_token(net, waits):
    def handler(request, n):
        raise httpx.ReadTimeout(f"timed out {request.url}", request=request)

    net.handler = handler
    with pytest.raises(BackupError) as ei:
        await telegram.send_message(TOKEN, CHAT, "x")
    _no_token(ei.value)
    assert len(net.requests) == 3 and waits == [2, 5]


async def test_timeout_then_success(net, waits):
    def handler(request, n):
        if n == 1:
            raise httpx.ReadTimeout("t", request=request)
        return httpx.Response(200, json={"ok": True})

    net.handler = handler
    await telegram.send_message(TOKEN, CHAT, "x")
    assert len(net.requests) == 2 and waits == [2]


async def test_connection_error_on_all_attempts_does_not_leak_url(net, waits):
    def handler(request, n):
        raise httpx.ConnectError(f"All connection attempts failed: {request.url}", request=request)

    net.handler = handler
    with pytest.raises(BackupError) as ei:
        await telegram.send_message(TOKEN, CHAT, "x")
    _no_token(ei.value)
    assert len(net.requests) == 3 and waits == [2, 5]


async def test_429_waits_retry_after_then_succeeds(net, waits):
    def handler(request, n):
        if n == 1:
            return httpx.Response(
                429, json={"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 7}}
            )
        return httpx.Response(200, json={"ok": True})

    net.handler = handler
    await telegram.send_message(TOKEN, CHAT, "x")
    assert len(net.requests) == 2 and waits == [7]


async def test_429_wait_is_capped_and_attempts_are_limited(net, waits):
    net.handler = lambda r, n: httpx.Response(
        429, json={"ok": False, "description": "Too Many Requests: retry later", "parameters": {"retry_after": 500}}
    )
    with pytest.raises(BackupError, match="Too Many Requests") as ei:
        await telegram.send_message(TOKEN, CHAT, "x")
    _no_token(ei.value)
    assert len(net.requests) == 3 and waits == [60, 60]


async def test_document_is_reopened_on_every_attempt(net, waits, tmp_path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"PAYLOAD")

    def handler(request, n):
        if n == 1:
            raise httpx.ReadTimeout("t", request=request)
        return httpx.Response(200, json={"ok": True})

    net.handler = handler
    await telegram.send_document(TOKEN, CHAT, f, "c")
    assert all(b"PAYLOAD" in r.content for r in net.requests) and len(net.requests) == 2


async def test_missing_file_is_backup_error(net, tmp_path):
    with pytest.raises(BackupError, match="файл"):
        await telegram.send_document(TOKEN, CHAT, tmp_path / "nope", "c")
    assert net.requests == []


async def test_token_is_redacted_in_httpx_logs(net, caplog):
    with caplog.at_level(logging.INFO):
        await telegram.send_message(TOKEN, CHAT, "x")
    records = [r for r in caplog.records if r.name.startswith("httpx")]
    assert records, "httpx на INFO должен что-то писать — иначе проверка ничего не проверяет"
    for r in caplog.records:
        assert TOKEN not in r.getMessage() and "SECRET-token" not in r.getMessage()
    assert any("/bot***/" in r.getMessage() for r in records)


async def test_log_filter_is_installed_once(net):
    await telegram.send_message(TOKEN, CHAT, "x")
    await telegram.send_message(TOKEN, CHAT, "y")
    mine = [f for f in logging.getLogger("httpx").filters if isinstance(f, telegram._RedactBotToken)]
    assert len(mine) == 1


def _chain(exc: BaseException):
    seen = []
    while exc is not None and exc not in seen:
        seen.append(exc)
        yield exc
        exc = exc.__cause__ or exc.__context__


@pytest.mark.parametrize("kind", ["timeout", "connect", "invalid-url"])
async def test_no_token_anywhere_in_exception_chain(net, waits, kind):
    def handler(request, n):
        url = f"{request.url}"
        if kind == "timeout":
            raise httpx.ReadTimeout(f"timed out {url}", request=request)
        raise httpx.ConnectError(f"failed {url}", request=request)

    net.handler = handler
    token = TOKEN if kind != "invalid-url" else "bad token with spaces\n" + TOKEN
    with pytest.raises(BackupError) as ei:
        await telegram.send_message(token, CHAT, "x")
    chain = list(_chain(ei.value))
    assert chain == [ei.value]  # внутри нет httpx-исключений с URL
    for exc in chain:
        assert "SECRET-token" not in str(exc) + repr(exc) + "".join(str(a) for a in exc.args)
