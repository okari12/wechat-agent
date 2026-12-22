from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.persistence.runtime import claim_run
from wechat_agent.v3.service import workers

from .support import ALICE, ROOM


def enqueue(trial, key, room=ROOM, actor=ALICE):
    if room != ROOM:
        trial.app.configure(room, enabled=True)
    return trial.app.receive(
        room, Message(key, actor, "帮我核对一下周末的活动安排 " + key, trial.now[0], True)
    )


def test_chat_workers_enter_two_models_concurrently(trial):
    rendezvous = Barrier(3, timeout=4)

    def respond():
        rendezvous.wait()
        return "活动待核对"

    trial.model.replies.extend([respond, respond])
    rooms = [ROOM, Scope("account", "group", "second")]
    runs = [enqueue(trial, "question", room) for room in rooms]
    with workers(trial.app, None, interval=0.02):
        rendezvous.wait()
    for room, run in zip(rooms, runs):
        assert trial.app.status(room, ALICE, run)["state"] == "committed"


def test_two_writers_cannot_claim_the_same_group_slot(trial):
    first = enqueue(trial, "one")
    enqueue(trial, "two", actor="dan")
    other = trial.reopen()
    ready = Barrier(2, timeout=4)

    def claim(app):
        ready.wait()
        with app.store.write() as db:
            run = claim_run(db, trial.now[0], lane="chat")
            return run and run["id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, [trial.app, other]))
    assert set(results) == {first, None}
