"""File manifests describe retrieval from the sandbox, before any WeChat receipt."""
import httpx
import pytest

from test_sandbox_tool import _make_ctx
from wechat_agent.tools import sandbox


@pytest.fixture
def run(tmp_path):
    sandbox._SANDBOX_POOL._entries.clear()
    ctx = _make_ctx(tmp_path)

    def request(outputs, response, *, success=True, payload=None):
        downloaded = []
        def handler(req):
            if req.url.path.endswith("/sandboxes"):
                return httpx.Response(201, json={"id": "box"})
            if req.url.path.endswith("/python/exec"):
                return httpx.Response(200, json={"success": success, **(payload or {})})
            if req.url.path.endswith("/filesystem/download"):
                name = req.url.params["path"]
                downloaded.append(name)
                return response(name)
            raise AssertionError("unexpected request")
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result = sandbox._h_run_code(ctx, {"code": "print(2)", "output_files": outputs}, http_client=client)
        return result, downloaded

    yield request
    ctx.db.close()
    sandbox._SANDBOX_POOL._entries.clear()


def test_retrieved_video_and_file_named_separately_from_missing_or_blocked(run):
    def respond(path):
        if path == "missing.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=b"sample")
    outputs = ["folder/a.csv", "clip.mp4", "missing.txt", "invalid.exe"]
    result, seen = run(outputs, respond)
    assert not result.ok and result.data["partial"]
    assert result.data.get("retrieved_count") == 2
    assert result.data["video_count"] == 1 and result.data["file_count"] == 1
    assert result.data["retrieved_files"] == ["folder/a.csv", "clip.mp4"]
    assert result.data["failures"] == {"invalid.exe": "unsupported_type", "missing.txt": "not_found"}
    assert seen == outputs[:3]
    assert all(name in result.llm_summary for name in outputs)
    assert "已发出" not in result.display_text and "附带发送" not in result.llm_summary


def test_duplicate_paths_return_one_file(run):
    result, seen = run(["out.txt", "./out.txt", "out.txt"], lambda p: httpx.Response(200, content=b"ok"))
    assert result.ok and seen == ["out.txt"] and len(result.outbound_media) == 1
    assert result.data["requested_count"] == 1


def test_execution_failure_never_downloads_stale_outputs(run):
    result, seen = run(["old.csv"], lambda p: httpx.Response(200, content=b"previous"), success=False)
    assert not result.ok and not seen and not result.outbound_media
    assert result.data["failures"]["old.csv"] == "execution_failed"


def test_bad_input_paths_rejected_before_bay_download(run):
    paths = ["C:/outside.txt", "a/../out.txt", "line\nbreak.csv", "../other.csv"]
    result, seen = run(paths, lambda p: httpx.Response(200, content=b"foreign"))
    assert not seen and not result.ok and not result.outbound_media
    assert result.data["failures"] == {key: "invalid_path" for key in paths}


@pytest.mark.parametrize("declared", [True, False])
def test_oversize_stream_stops_early_and_returns_other_file(run, declared):
    class Chunks(httpx.SyncByteStream):
        count = 0
        def __iter__(self):
            for _ in range(20):
                self.count += 1
                yield b"a" * 1024 * 1024

    chunks = Chunks()
    def respond(p):
        if p == "small.txt":
            return httpx.Response(200, content=b"small")
        headers = {"content-length": str(20 * 1024 * 1024)} if declared else {}
        return httpx.Response(200, stream=chunks, headers=headers)

    result, _ = run(["too_big.png", "small.txt"], respond)
    assert chunks.count <= (0 if declared else 9)
    assert [i.media_file for i in result.outbound_media] == ["small.txt"]
    assert result.data["failures"] == {"too_big.png": "too_large"}


def test_wechat_delivery_never_assumed_with_missing_files(run):
    result, _ = run(["out.txt", "extra.txt"], lambda p: httpx.Response(200, content=b"file")
                    if p == "out.txt" else httpx.Response(404))
    assert "已取回" in result.llm_summary
    assert all(s not in result.llm_summary for s in ["已发出", "已发送", "发送到聊天中"])
    assert result.data["partial"] and result.data["retrieved_count"] == 1


@pytest.mark.parametrize("kind", ["wrong_account", "text", "too_big", "late", "ok"])
def test_only_preceding_visible_images_are_valid_inputs(tmp_path, kind):
    ctx = _make_ctx(tmp_path)
    ctx.event_id = "req"
    ctx.config.media_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.config.media_dir / ("content.txt" if kind == "text" else "image.png")
    with path.open("wb") as file:
        file.truncate(8 * 1024 * 1024 + 1 if kind == "too_big" else 10)
    with ctx.db.transaction() as c:
        ids = ["req", "img"] if kind == "late" else ["img", "req"]
        for eid in ids:
            c.execute("INSERT INTO normalized_messages(scope_id,account_id,event_id,sender_id,sender_name,"
                      "media_id,media_path,source_time,created_at) VALUES(?,?,?,'a','A',?,?,1,1)",
                      (ctx.scope.scope_id, "b" if eid == "img" and kind == "wrong_account" else "a",
                       eid, "input" if eid == "img" else "", str(path)))
    try:
        assert sandbox._resolve_scope_media(ctx, "input") == (path if kind == "ok" else None)
    finally:
        ctx.db.close()


def test_reason_is_visible_to_model(run):
    result, _ = run(["empty.txt"], lambda p: httpx.Response(200, content=b""))
    assert "文件为空" in result.llm_summary and result.data["failures"]["empty.txt"] == "empty"
