"""Event-first group images. Local HTTP, isolated SQLite and a recording provider only."""
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from test_forward_media import ACCOUNT, ROOM, OTHER, attachments, photo
from test_raw_silver_and_skills import _make_rt
from wechat_agent.gateway.http_server import make_http_server
from wechat_agent.types import InboundEvent


def event(key, sender="alice", room=ROOM, text="这张图里有什么？", quote="", account=ACCOUNT, **kwargs):
    xml = (f"<msg><appmsg><type>57</type><title>{text}</title><refermsg><type>3</type>"
           f"<svrid>{quote}</svrid><content/></refermsg></appmsg></msg>") if quote else ""
    return InboundEvent(key, room, True, sender, sender, text, mentioned=True, account_id=account,
                        raw_msg_type="card" if xml else "文本", raw_payload=xml, **kwargs)


def post_photo(rt, number, sender="alice", *, present=True, room=ROOM, account=ACCOUNT):
    return rt.handle_event(InboundEvent(f"photo-{number}", room, True, sender, sender, "[图片]",
                           raw_msg_type="图片", account_id=account, server_msg_id=str(number),
                           media=(photo(rt, number),) if present else ()))


def registration(n=11, sender="alice", **changes):
    return dict(dict(eventId=f"event-{n}", serverMsgId=str(n), accountId=ACCOUNT, isGroup=True,
                     conversationId=ROOM, senderId=sender, senderName=sender, rawMsgType="图片",
                     sourceTime=time.time(), state="pending"), **changes)


def ready(ticket, data=b"\xff\xd8\xffdemo"):
    return {**ticket, "state": "ready", "imageBase64": base64.b64encode(data).decode("ascii")}


@pytest.fixture
def env(tmp_path):
    rt, llm = _make_rt(tmp_path)
    rt.config = replace(rt.config, agent_token="local-demo", auto_image_caption=False, burst_quiet_s=0)
    for room in (ROOM, OTHER):
        rt.set_group_enabled(room, True)
    server = make_http_server(rt, host="127.0.0.1", port=0)
    t = threading.Thread(target=lambda: server.serve_forever(poll_interval=.02), daemon=True)
    t.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}/wechat/agent/", trust_env=False,
                          headers={"Authorization": "Bearer local-demo"}) as client:
            def send(body):
                return client.post("media", json=body).json()

            def register(n=11, **kw):
                body = registration(n, **kw)
                res = send(body)
                assert res.get("state") == "pending", res
                return {**body, "mediaId": res["mediaId"]}

            yield SimpleNamespace(rt=rt, llm=llm, send=send, register=register, client=client)
    finally:
        server.shutdown()
        server.server_close()
        t.join()
        rt.drain(2)
        rt.db.close()


def test_broken_legacy_image_does_not_borrow_another_speakers_image(env):
    post_photo(env.rt, 1, "bob")
    post_photo(env.rt, 2, present=False)
    result = env.rt.handle_event(event("ask"))
    assert not attachments(env.llm)
    assert "图" in result.reply_text and not env.llm.calls


@pytest.mark.parametrize("quote", ["", "11"])
def test_only_dependent_question_waits_and_target_is_frozen(env, quote, monkeypatch):
    rt, llm = env.rt, env.llm
    ticket = env.register()
    assert env.send({**ticket, "state": "fetching"})["state"] == "fetching"
    post_photo(rt, 12, "bob")
    waiting = threading.Event()
    original = rt.media_dependencies.wait

    def observed(*args, **kwargs):
        waiting.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(rt.media_dependencies, "wait", observed)
    with ThreadPoolExecutor(max_workers=3) as pool:
        question = pool.submit(rt.handle_event, event("ask", quote=quote))
        try:
            assert waiting.wait(1)
            assert not question.done() and not llm.calls
            # Another member, and the original sender's unrelated question, can run meanwhile.
            for user in ("carol", "alice"):
                other = pool.submit(rt.handle_event, event("other-" + user, user, text="今天星期几？"))
                assert other.result(1).reason == "agent_replied"
                assert not attachments(llm)
            env.register(13)
            assert not question.done()
        finally:
            ack = env.send(ready(ticket))
        assert ack["state"] == "ready"
        assert question.result(1).reason == "agent_replied"
    assert attachments(llm) == [b"\xff\xd8\xffdemo"]
    assert len(llm.calls) == 3
    assert env.send(ready(ticket, b"\xff\xd8\xffincorrect"))["state"] == "ready"
    assert env.send({**ticket, "state": "failed"})["state"] == "ready"
    assert env.send(registration())["state"] == "ready"
    assert len(list(rt.config.media_dir.glob("img_*"))) == 1
    assert rt.handle_event(event("reuse", "bob", quote="11")).reason == "agent_replied"
    assert attachments(llm) == [b"\xff\xd8\xffdemo"]


def test_media_update_checks_scope_original_and_status_before_writing(env):
    ticket = env.register()
    assert not env.llm.calls
    for changed in (dict(senderId="bob"), dict(accountId="other"), dict(serverMsgId="90"),
                    dict(conversationId=OTHER), dict(mediaId="wrong"), dict(eventId="wrong"), dict(isGroup=False),
                    dict(imageBase64="not-valid"), dict(imageBase64="YWJj")):
        assert not env.send({**ready(ticket), **changed}).get("ok")
    assert not list(env.rt.config.media_dir.glob("img_*"))
    env.rt.set_group_enabled(ROOM, False)
    assert not env.send(ready(ticket)).get("ok")
    assert not list(env.rt.config.media_dir.glob("img_*"))


def test_timeout_and_late_completion_never_trigger_two_answers(env):
    ticket = env.register()
    env.rt.media_dependencies.timeout = .06
    result = env.rt.handle_event(event("timeout"))
    assert "图" in result.reply_text and len(result.outbound_ids) == 1 and not env.llm.calls
    assert env.send(ready(ticket))["state"] == "ready"
    with env.rt.db.read() as db:
        assert db.execute("SELECT count(*) FROM outbound_commands").fetchone()[0] == 1
    env.rt.handle_event(event("try-again", quote="11"))
    assert attachments(env.llm) == [b"\xff\xd8\xffdemo"]


def test_two_images_in_source_order_even_when_finished_in_reverse(env):
    a, b = env.register(11), env.register(12)
    env.send(ready(b, b"\xff\xd8\xffsecond"))
    env.send(ready(a, b"\xff\xd8\xfffirst"))
    env.rt.handle_event(event("ask", text="比较一下这两张图片"))
    assert attachments(env.llm) == [b"\xff\xd8\xfffirst", b"\xff\xd8\xffsecond"]


def test_cross_room_and_account_do_not_select_recent_images(env):
    post_photo(env.rt, 2, account="elsewhere")
    post_photo(env.rt, 3, room=OTHER)
    env.rt.handle_event(event("ask"))
    assert not attachments(env.llm)


def test_failed_photo_and_deleted_attachment_do_not_fall_back(env):
    post_photo(env.rt, 15, "bob")
    ticket = env.register()
    assert env.send({**ticket, "state": "failed"})["state"] == "failed"
    assert env.send(ready(ticket))["state"] == "failed"
    assert "图" in env.rt.handle_event(event("lost")).reply_text
    assert not env.llm.calls
    other = env.register(14)
    env.send(ready(other))
    for path in env.rt.config.media_dir.glob("img_*"):
        path.unlink()
    assert "图" in env.rt.handle_event(event("vanished", quote="14")).reply_text
    assert not env.llm.calls


def test_adapter_commits_before_download_and_holds_its_queue_receipt(env):
    import queue
    from adapters.windows_wechat.managed import PhotoWorker
    inbound = queue.Queue()
    inbound.put("test")
    inbound.get()
    busy, release, stop = threading.Event(), threading.Event(), threading.Event()
    posts = []

    def send(payload):
        posts.append(payload["state"])
        assert "rawPayload" not in payload
        return env.send(payload)

    def read(payload, msg):
        assert msg["local_id"] == 7
        busy.set()
        assert release.wait(2)
        return base64.b64encode(b"\xff\xd8\xffworker").decode(), "image/jpeg"

    worker = PhotoWorker(inbound, stop, send, read)
    try:
        assert worker.submit(registration(rawPayload="never upload"), {"local_id": 7})
        assert busy.wait(1) and inbound.unfinished_tasks == 1
        with env.rt.db.read() as db:
            row = db.execute("SELECT state FROM media_dependencies WHERE event_id='event-11'").fetchone()
            assert row[0] == "fetching"
        assert env.rt.handle_event(event("q1", sender="bob", text="今天星期几？")).reason == "agent_replied"
        assert not attachments(env.llm)
        release.set()
        until = time.monotonic()+2
        while inbound.unfinished_tasks and time.monotonic() < until:
            time.sleep(.005)
        assert not inbound.unfinished_tasks
        assert posts == ["pending", "fetching", "ready"]
        env.rt.handle_event(event("q2"))
        assert attachments(env.llm) == [b"\xff\xd8\xffworker"]
    finally:
        release.set()
        stop.set()


def test_worker_survives_capture_error_and_limits_backlog():
    import queue
    from adapters.windows_wechat.managed import PhotoWorker
    pending, stop = queue.Queue(), threading.Event()
    started, finish = threading.Event(), threading.Event()
    results = []

    def send(body):
        results.append((body["eventId"], body["state"]))
        return dict(ok=True, mediaId=body["eventId"], state=body["state"])

    def read(payload, msg):
        started.set()
        finish.wait(2)
        raise RuntimeError("no window")

    w = PhotoWorker(pending, stop, send, read, capacity=1)
    try:
        for n in (1, 2, 3):
            pending.put(n)
            pending.get()
            if not w.submit(registration(n), {}):
                pending.task_done()
            assert started.wait(1)
        assert ("event-3", "failed") in results
        finish.set()
        until = time.monotonic()+2
        while pending.unfinished_tasks and time.monotonic() < until:
            time.sleep(.005)
        assert pending.unfinished_tasks == 0
        assert sorted(name for name, state in results if state == "failed") == ["event-1", "event-2", "event-3"]
    finally:
        finish.set()
        stop.set()


def test_singular_question_ignores_old_failure_and_newer_bystander(env):
    env.send({**env.register(), "state": "failed"})
    env.send(ready(env.register(12)))
    post_photo(env.rt, 13, "bob")
    env.rt.handle_event(event("latest", text="这张图说的是什么"))
    assert attachments(env.llm) == [b"\xff\xd8\xffdemo"]


def test_only_a_picture_reference_can_attach_another_speakers_picture(env):
    post_photo(env.rt, 13, "bob")
    for k, text in enumerate(("帮我看看代码", "翻译一下 hello", "我刚发的图讲的什么")):
        env.rt.handle_event(event("not-a-match-"+str(k), text=text))
        assert not attachments(env.llm)
    env.rt.handle_event(event("read", text="这张照片在讲啥"))
    assert attachments(env.llm) == [b"\xff\xd8\xff\xe0demo-13"]


@pytest.mark.parametrize("quote", ["11", ""])
def test_restart_retains_original_dependency_and_account(env, monkeypatch, quote):
    source = env.register()
    rt = env.rt

    class Interrupted(Exception):
        pass

    with monkeypatch.context() as m:
        def interrupt(*args):
            raise Interrupted
        m.setattr(rt.media_dependencies, "wait", interrupt)
        with pytest.raises(Interrupted):
            rt.handle_event(event("interrupted", quote=quote))
    env.send(ready(source))
    env.send(ready(env.register(12), b"\xff\xd8\xffanother"))
    [replay] = rt.recover_orphaned_tasks()
    assert replay.account_id == ACCOUNT
    rt.handle_event(replay)
    assert attachments(env.llm) == [b"\xff\xd8\xffdemo"]
    assert not rt.recover_orphaned_tasks()


def test_bare_mention_followed_by_pending_photo(env, monkeypatch):
    from types import SimpleNamespace
    rt = env.rt
    monkeypatch.setattr(rt.heartflow, "plan_debounce", lambda *args, **kwargs: SimpleNamespace(
        quiet_s=.12, max_wait_s=.3))
    with ThreadPoolExecutor(max_workers=1) as pool:
        turn = pool.submit(rt.handle_event, event("bare", text="@小助手"))
        until = time.monotonic()+1
        while not rt.coalescer.empty_mention_buffers and time.monotonic() < until:
            time.sleep(.005)
        assert rt.coalescer.empty_mention_buffers
        ticket = env.register()
        env.send(ready(ticket))
        assert turn.result(1).reason == "agent_replied"
    assert attachments(env.llm) == [b"\xff\xd8\xffdemo"]
    assert len(env.llm.calls) == 1


def test_expired_upload_is_terminal_and_never_reassigned(env):
    source = env.register()
    with env.rt.db.transaction() as conn:
        conn.execute("UPDATE media_dependencies SET expires_at=0")
    assert env.send(ready(source))["state"] == "expired"
    assert env.send({**source, "state": "fetching"})["state"] == "expired"
    assert not list(env.rt.config.media_dir.glob("img_*"))
    result = env.rt.handle_event(event("expired"))
    assert "图" in result.reply_text and not env.llm.calls


def test_simultaneous_retries_have_one_commit_and_one_path(env):
    source = env.register()
    with ThreadPoolExecutor(max_workers=4) as pool:
        acks = list(pool.map(lambda n: env.send(ready(source, b"\xff\xd8\xff" + bytes([n]))), range(4)))
    assert {r["state"] for r in acks} == {"ready"}
    [path] = env.rt.config.media_dir.glob("img_*")
    env.rt.handle_event(event("repeat"))
    assert attachments(env.llm) == [path.read_bytes()]


def test_no_database_lock_during_upload_and_disable_cancels_commit(env, monkeypatch):
    from pathlib import Path
    source = env.register()
    saving, resume = threading.Event(), threading.Event()
    original = Path.open

    def pause(path, *args, **kwargs):
        if path.parent == env.rt.config.media_dir and "xb" in args:
            saving.set()
            assert resume.wait(2)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempt = pool.submit(env.send, ready(source))
        try:
            assert saving.wait(1)
            other = pool.submit(env.rt.set_group_enabled, ROOM, False)
            other.result(.6)
        finally:
            resume.set()
        assert not attempt.result(1)["ok"]
    assert not list(env.rt.config.media_dir.iterdir())


def test_ready_reference_rejects_replaced_file_even_inside_media_directory(env):
    source = env.register()
    env.send(ready(source))
    [path] = env.rt.config.media_dir.glob("img_*")
    path.unlink()
    other = path.with_name("unrelated.jpg")
    other.write_bytes(b"\xff\xd8\xffother")
    path.symlink_to(other)
    result = env.rt.handle_event(event("quote-linked", quote="11"))
    assert "图" in result.reply_text and not env.llm.calls


def test_photo_worker_yields_to_sender_then_retries_same_source_once():
    import queue
    from adapters.windows_wechat.managed import PhotoWorker
    pending, stop = queue.Queue(), threading.Event()
    started, resume, done = threading.Event(), threading.Event(), threading.Event()
    attempts, states = [], []

    def send(body):
        states.append(body["state"])
        if body["state"] in ("ready", "failed"):
            done.set()
        return dict(ok=True, mediaId="test", state=body["state"])

    def read(payload, msg):
        attempts.append(msg["local_id"])
        if len(attempts) == 1:
            started.set()
            assert resume.wait(1)
            assert worker.is_set()
            return "", ""
        assert not worker.is_set()
        return "demo", "image/jpeg"

    worker = PhotoWorker(pending, stop, send, read)
    try:
        pending.put(1)
        pending.get()
        assert worker.submit(registration(), {"local_id": 70})
        assert started.wait(1)
        worker.yield_desktop()
        resume.set()
        worker.release_desktop()
        assert done.wait(2)
        assert states == ["pending", "fetching", "ready"] and attempts == [70, 70]
    finally:
        stop.set()
        resume.set()
