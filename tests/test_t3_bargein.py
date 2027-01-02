"""SWE-825: talking over T3 stops the speech, not the work.

The fake mirrors what T3 0.1.18 did on a real thread: a message sent while a run is active joins
that run (same ``runId``), and the answer arrives as a new assistant message.
"""

from __future__ import annotations

import asyncio

import pytest
from pipecat.frames.frames import (
    AggregatedTextFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    TextFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)

from talky.backends import t3 as t3_mod
from talky.backends.t3 import T3LLMService, classify_utterance
from talky.server.turn import UserTurnTextFrame


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(T3LLMService, "_load_token", lambda self: "tok")

    # No worker threads: the short sleeps below must only ever race the event loop, even on a busy machine.
    async def inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(t3_mod.asyncio, "to_thread", inline)


class Thread:
    """One T3 thread. The test moves the agent along with ``say`` and ``finish``."""

    def __init__(self):
        self.runs: list[dict] = []
        self.messages: list[dict] = []
        self.sent: list[str] = []
        self.interrupted = 0
        self.stopped = 0
        self.cancelled: list[str] = []
        self._n = 0

    def _active(self):
        return next((r for r in self.runs if r["status"] == "running"), None)

    async def send_message(self, thread_id, text):
        self._n += 1
        mid = f"u{self._n}"
        self.sent.append(text)
        run = self._active()
        if run is None:
            run = {"id": f"r{self._n}", "status": "running", "userMessageId": mid}
            self.runs.append(run)
        self.messages.append({"id": mid, "role": "user", "runId": run["id"], "text": text})
        return {"messageId": mid}

    def say(self, message_id: str, text: str, run: str | None = None):
        """The agent's message ``message_id`` now reads ``text``."""
        for m in self.messages:
            if m["id"] == message_id:
                m["text"] = text
                return
        run = run or self.runs[-1]["id"]
        self.messages.append({"id": message_id, "role": "assistant", "runId": run, "text": text})

    def finish(self):
        for r in self.runs:
            if r["status"] == "running":
                r["status"] = "completed"

    async def thread_projection(self, thread_id):
        return {"runs": [dict(r) for r in self.runs], "messages": [dict(m) for m in self.messages]}

    async def interrupt(self, thread_id, *, hold_queue=False):
        if hold_queue:
            self.stopped += 1  # an explicit stop
        else:
            self.interrupted += 1
        for r in self.runs:
            if r["status"] == "running":
                r["status"] = "interrupted"

    async def cancel_queued(self, thread_id, run_id):
        self.cancelled.append(run_id)

    async def close(self):
        pass


async def _service(mode: str = "steer"):
    thread = Thread()
    svc = T3LLMService(poll_interval=0.005, resume="t-x")
    svc._client = thread  # type: ignore[assignment]
    svc.set_steer_mode(mode)  # type: ignore[arg-type]
    frames: list = []

    async def push(frame, direction=None):
        frames.append(frame)

    svc.push_frame = push  # type: ignore[method-assign]
    return svc, thread, frames


async def _tick():
    await asyncio.sleep(0.05)


async def _hear(svc, frame):
    await svc.process_frame(frame, None)  # type: ignore[arg-type]
    await _tick()


async def _say_to(svc, text):
    await _hear(svc, UserTurnTextFrame(text=text))


def _spoken(frames):
    return "".join(f.text for f in frames if type(f) is TextFrame)  # not the shown-only subclass


def _shown_unspoken(frames):
    return "".join(f.text for f in frames if isinstance(f, AggregatedTextFrame) and f.aggregated_by == "muted")


async def _done(svc, thread):
    thread.finish()
    for _ in range(100):
        if not svc._turn_running():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("turn never finished")


@pytest.mark.asyncio
async def test_talking_over_a_reply_silences_it_and_leaves_the_run_going():
    svc, thread, frames = await _service()
    await _say_to(svc, "do the long thing")
    thread.say("a1", "First part. ")
    await _tick()
    await _hear(svc, InterruptionFrame())
    thread.say("a1", "First part. Second part. ")  # the same message keeps growing
    thread.say("a2", "Done with the tests.")  # a later one
    await _tick()
    assert thread.interrupted == 0 and thread.stopped == 0
    assert thread.runs[0]["status"] == "running"
    assert _spoken(frames) == "First part. Done with the tests."
    assert _shown_unspoken(frames) == "Second part. "
    await _done(svc, thread)
    assert isinstance(frames[-1], LLMFullResponseEndFrame)
    # every response that was opened got closed
    starts = sum(isinstance(f, LLMFullResponseStartFrame) for f in frames)
    assert starts == sum(isinstance(f, LLMFullResponseEndFrame) for f in frames) == 2


@pytest.mark.asyncio
async def test_what_you_say_is_sent_straight_into_the_run_and_its_answer_is_spoken():
    svc, thread, frames = await _service()
    await _say_to(svc, "do the long thing")
    thread.say("a1", "Working on it. ")
    await _tick()
    await _hear(svc, InterruptionFrame())
    await _say_to(svc, "also check the linter")
    assert thread.sent == ["do the long thing", "also check the linter"]  # not held until the run ends
    assert len(thread.runs) == 1
    thread.say("a2", "Will do.")
    await _done(svc, thread)
    assert _spoken(frames) == "Working on it. Will do."


@pytest.mark.asyncio
async def test_nothing_is_emitted_while_the_user_is_still_talking():
    svc, thread, frames = await _service()
    await _say_to(svc, "go")
    await _hear(svc, UserStartedSpeakingFrame())
    await _hear(svc, InterruptionFrame())
    thread.say("a1", "Here is the answer.")
    thread.finish()
    await _tick()
    assert _spoken(frames) == "" and svc._turn_running()
    await _hear(svc, UserStoppedSpeakingFrame())
    await _done(svc, thread)
    assert _spoken(frames) == "Here is the answer."  # deferred, not lost


@pytest.mark.asyncio
async def test_a_hum_during_a_run_is_not_forwarded_but_is_when_idle():
    svc, thread, _ = await _service()
    await _say_to(svc, "go")
    await _hear(svc, InterruptionFrame())
    await _say_to(svc, "Mm-hm.")
    assert thread.sent == ["go"]
    await _done(svc, thread)
    await _say_to(svc, "Mm-hm.")
    assert thread.sent == ["go", "Mm-hm."]
    await _done(svc, thread)


@pytest.mark.asyncio
async def test_stop_talking_only_silences():
    svc, thread, _ = await _service()
    await _say_to(svc, "go")
    await _hear(svc, InterruptionFrame())
    await _say_to(svc, "Stop talking.")
    assert thread.sent == ["go"] and thread.stopped == 0 and thread.runs[0]["status"] == "running"
    await _done(svc, thread)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["steer", "interrupt"])
async def test_saying_stop_cancels_the_work_and_says_so(mode):
    svc, thread, frames = await _service(mode)
    await _say_to(svc, "go")
    await _hear(svc, InterruptionFrame())
    await _say_to(svc, "Stop.")
    assert thread.runs[0]["status"] == "interrupted"
    assert thread.sent == ["go"]  # "Stop." is a command, not a prompt
    assert (thread.stopped, thread.interrupted) == (1, 0)  # T3's own Stop, in either mode
    assert _spoken(frames) == "Stopped."
    assert not svc._turn_running()


@pytest.mark.asyncio
async def test_stop_with_nothing_running_is_an_ordinary_message():
    svc, thread, _ = await _service()
    await _say_to(svc, "stop")
    assert thread.sent == ["stop"] and thread.stopped == 0
    await _done(svc, thread)


@pytest.mark.asyncio
async def test_stop_drops_what_talky_queued_but_not_messages_queued_elsewhere():
    svc, thread, _ = await _service()
    await _say_to(svc, "go")
    await _say_to(svc, "and this")
    thread.runs.append({"id": "mine", "status": "queued", "userMessageId": "u2"})
    thread.runs.append({"id": "theirs", "status": "queued", "userMessageId": "typed-in-t3"})
    await svc.stop_work()
    assert thread.stopped == 1 and thread.cancelled == ["mine"]


@pytest.mark.asyncio
async def test_interrupt_mode_acts_on_words_never_on_sound_alone():
    svc, thread, _ = await _service("interrupt")
    await _say_to(svc, "go")
    thread.say("a1", "Working on it. ")
    await _tick()
    await _hear(svc, InterruptionFrame())  # a cough
    await _say_to(svc, "Mm-hm.")
    await _say_to(svc, "stop talking")
    assert thread.interrupted == 0 and thread.stopped == 0 and thread.sent == ["go"]
    await _say_to(svc, "do something else")
    assert thread.interrupted == 1 and thread.sent == ["go", "do something else"]
    assert [r["status"] for r in thread.runs] == ["interrupted", "running"]
    await _done(svc, thread)
    await _say_to(svc, "and then this")
    assert thread.interrupted == 1  # nothing of ours left to interrupt
    await _done(svc, thread)


@pytest.mark.asyncio
async def test_new_words_in_interrupt_mode_wait_for_the_first_send_then_cut_it():
    svc, thread, frames = await _service("interrupt")
    to, gate = _two_threads(thread)
    await _say_to(svc, "one")
    await _hear(svc, InterruptionFrame())
    await _say_to(svc, "two")
    assert thread.interrupted == 0  # "one" has not reached T3 yet
    gate.set()
    await asyncio.sleep(0.2)
    assert thread.sent == ["one", "two"] and thread.interrupted == 1
    assert "r1" in svc._handled  # cut before it was ever read: still not spoken later
    assert [r["status"] for r in thread.runs] == ["interrupted", "running"]
    await _done(svc, thread)


@pytest.mark.asyncio
async def test_two_corrections_during_a_slow_send_both_replace_the_first_request():
    svc, thread, _ = await _service("interrupt")
    to, gate = _two_threads(thread)
    await _say_to(svc, "one")
    await _say_to(svc, "two")
    await _say_to(svc, "three")
    gate.set()
    await asyncio.sleep(0.2)
    assert thread.sent == ["one", "two three"]
    assert [r["status"] for r in thread.runs] == ["interrupted", "running"]
    await _done(svc, thread)


@pytest.mark.asyncio
async def test_a_refused_interrupt_does_not_swallow_the_reply():
    svc, thread, frames = await _service("interrupt")

    async def refuse(thread_id, *, hold_queue=False):
        raise RuntimeError("Run r1 is not interruptible")

    thread.interrupt = refuse  # type: ignore[method-assign]
    await _say_to(svc, "one")
    await _say_to(svc, "two")
    thread.say("a1", "Still the first answer.")
    await _tick()
    assert _spoken(frames) == "Still the first answer."
    thread.finish()
    await _tick()
    assert thread.sent == ["one", "two"]
    await _done(svc, thread)


@pytest.mark.asyncio
async def test_a_stop_does_not_follow_you_into_the_chat_you_switch_to():
    svc, thread, frames = await _service()
    stopped: list[str] = []
    gate = asyncio.Event()
    send, interrupt = thread.send_message, thread.interrupt

    async def slow(thread_id, text):
        await gate.wait()
        return await send(thread_id, text)

    async def record(thread_id, *, hold_queue=False):
        stopped.append(thread_id)
        await interrupt(thread_id, hold_queue=hold_queue)

    thread.send_message, thread.interrupt = slow, record  # type: ignore[method-assign]
    await _say_to(svc, "go")
    await _say_to(svc, "stop")  # still sending
    svc.set_resume("t-other")
    gate.set()
    await asyncio.sleep(0.5)
    assert stopped == ["t-x"]
    assert _spoken(frames) == "" and thread.sent == ["go"]
    await svc._shutdown()


@pytest.mark.asyncio
async def test_leaving_the_chat_before_the_send_lands_does_not_stop_the_run(monkeypatch):
    svc, thread, frames = await _service()
    gate = asyncio.Event()
    send = thread.send_message

    async def slow(thread_id, text):
        await gate.wait()
        return await send(thread_id, text)

    thread.send_message = slow  # type: ignore[method-assign]
    await _say_to(svc, "go")
    svc.abandon_turn()
    gate.set()
    await asyncio.sleep(0.5)
    assert thread.sent == ["go"] and thread.interrupted == 0 and thread.stopped == 0
    assert frames == []


@pytest.mark.asyncio
async def test_a_stop_that_t3_refuses_is_not_reported_as_stopped():
    svc, thread, frames = await _service()

    async def refuse(thread_id, *, hold_queue=False):
        raise RuntimeError("Run r1 is not interruptible")

    thread.interrupt = refuse  # type: ignore[method-assign]
    await _say_to(svc, "go")
    await _hear(svc, InterruptionFrame())
    await _say_to(svc, "stop")
    assert _spoken(frames) == "T3 did not stop."
    assert svc._turn_running()  # still reading the run it could not stop
    await _done(svc, thread)


@pytest.mark.asyncio
async def test_a_held_queued_run_does_not_keep_the_turn_open():
    svc, thread, _ = await _service()
    thread.runs.append({"id": "held", "status": "queued", "queueHeld": True})
    await _say_to(svc, "go")
    await _done(svc, thread)


@pytest.mark.asyncio
async def test_a_pending_approval_is_said_aloud_once():
    svc, thread, frames = await _service()
    plain = thread.thread_projection

    async def blocked(thread_id):
        return {**await plain(thread_id), "runtimeRequests": [{"id": "q1", "status": "pending", "kind": "command"}]}

    thread.thread_projection = blocked  # type: ignore[method-assign]
    await _say_to(svc, "go")
    await _tick()
    assert _spoken(frames).count("needs your approval") == 1
    await _done(svc, thread)


@pytest.mark.asyncio
async def test_a_follow_up_stays_in_its_thread_when_the_chat_is_switched():
    svc, thread, _ = await _service()
    gate = asyncio.Event()
    send = thread.send_message
    to: list[str] = []

    async def slow(thread_id, text):
        to.append(thread_id)
        if len(to) == 1:
            await gate.wait()
        return await send(thread_id, text)

    thread.send_message = slow  # type: ignore[method-assign]
    await _say_to(svc, "one")
    await _say_to(svc, "two")
    svc.set_resume("t-other")
    gate.set()
    await asyncio.sleep(0.5)
    assert to == ["t-x", "t-x"]


def _two_threads(thread):
    """Record which thread each message goes to; a launch makes "t-new". ``gate`` holds the first."""
    send, to, gate = thread.send_message, [], asyncio.Event()

    async def record(thread_id, text):
        to.append((thread_id, text))
        if len(to) == 1:
            await gate.wait()
        return await send(thread_id, text)

    async def launch_thread(*, text, **_):
        await record("t-new", text)
        return {"threadId": "t-new"}

    thread.send_message = record
    thread.launch_thread = launch_thread
    return to, gate


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [True, False])
@pytest.mark.parametrize("chat", ["t-other", None])
async def test_words_said_after_leaving_a_chat_go_to_the_new_one(delivered, chat):
    svc, thread, _ = await _service()
    svc._project_id = "p"
    to, gate = _two_threads(thread)
    if delivered:
        gate.set()
    await _say_to(svc, "old")
    svc.set_resume(chat)
    await _say_to(svc, "new")
    gate.set()
    await _tick()
    assert sorted(to) == sorted([("t-x", "old"), (chat or "t-new", "new")])
    assert svc._thread_id == (chat or "t-new")
    await svc._shutdown()


@pytest.mark.asyncio
async def test_a_new_chat_is_not_bound_to_the_thread_still_launching():
    svc, thread, frames = await _service()
    svc._thread_id, svc._project_id = None, "p"
    _, gate = _two_threads(thread)
    await _say_to(svc, "old")
    svc.set_resume(None)
    svc.abandon_turn()  # what "New chat" does when nothing is bound yet
    gate.set()
    await asyncio.sleep(0.5)
    assert svc._thread_id is None and thread.sent == ["old"] and frames == []


@pytest.mark.parametrize(
    ("said", "kind"),
    [
        ("Stop.", "stop_work"),
        ("Okay, stop please", "stop_work"),
        ("Cancel that.", "stop_work"),
        ("stop the dev server", "message"),
        ("don't stop", "message"),
        ("Stop talking.", "stop_speech"),
        ("Be quiet", "stop_speech"),
        ("Mm-hm.", "hum"),
        ("Uh-huh", "hum"),
        ("Mhmm.", "hum"),
        ("Mm-hmm", "hum"),
        ("Hmm...", "hum"),
        ("uh, no", "message"),
        ("yes", "message"),
        ("Stop. Stop. Stop.", "stop_work"),
        ("No, stop.", "stop_work"),
        ("Stop 2", "message"),
        ("Cancel #3", "message"),
        ("stop \u4e8c", "message"),
        ("stop 2 2", "message"),
        ("okay", "message"),
    ],
)
def test_classify_utterance(said, kind):
    assert classify_utterance(said) == kind


def test_hold_has_a_ceiling(monkeypatch):
    async def check():
        svc, _, _ = await _service()
        await svc.process_frame(UserStartedSpeakingFrame(), None)  # type: ignore[arg-type]
        assert svc._holding()
        monkeypatch.setattr(t3_mod, "MAX_HOLD", 0.0)
        assert not svc._holding()

    asyncio.run(check())
