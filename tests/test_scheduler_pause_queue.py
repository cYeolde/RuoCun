"""Pausing preserves queued input; clearing it requires a separate action."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

from ruocun.agent.session_scheduler import SessionScheduler
from ruocun.session.contract import AcceptedInput


def test_pause_retains_order_and_resume_consumes_once():
    async def scenario():
        records, consumed, states = [], [], []
        started, release = asyncio.Event(), asyncio.Event()
        discard_calls = []

        async def queue(text):
            item = AcceptedInput(str(len(records)), len(records), text, (), "queued")
            records.append(item)
            return item

        def queued():
            return tuple(item for item in records if item.state == "queued")

        async def consume(identity):
            index = next(i for i, item in enumerate(records) if item.input_id == identity)
            consumed.append(records[index].payload)
            records[index] = replace(records[index], state="consumed")
            return True

        async def discard(state):
            discard_calls.append(state)
            records[:] = [replace(item, state="discarded") if item.state == "queued" else item
                          for item in records]

        async def persist(state):
            states.append(state)

        async def run(signal, _boundary, _generation):
            if consumed[-1] == "start":
                started.set()
                await release.wait()
            # A late old completion must not reactivate the paused scheduler.
            return SimpleNamespace(status="complete", error="")

        scheduler = SessionScheduler(queued_inputs=queued, queue_user=queue,
                                     consume_user=consume, discard_queued=discard,
                                     set_state=persist, run=run)
        await scheduler.submit("start")
        await started.wait()
        await scheduler.submit("first")
        await scheduler.submit("second")
        await scheduler.pause()
        release.set()
        await scheduler.settled()
        assert scheduler.status().state == "paused"
        assert consumed == ["start"] and not discard_calls
        assert states[-1] == "paused"
        await scheduler.submit("third")
        await scheduler.settled()
        assert scheduler.status().state == "paused" and len(queued()) == 3
        await scheduler.resume()
        await scheduler.settled()
        assert consumed == ["start", "first", "second", "third"]
        assert not queued()

        await scheduler.pause()
        await scheduler.submit("remove")
        assert await scheduler.clear_pending() == 1
        assert scheduler.status().state == "paused"
        await scheduler.resume()
        await scheduler.settled()
        assert "remove" not in consumed and discard_calls == ["paused"]

        await scheduler.pause()
        await scheduler.submit("survive close")
        await scheduler.close()
        assert len(queued()) == 1
        reopened = SessionScheduler(queued_inputs=queued, queue_user=queue,
                                    consume_user=consume, discard_queued=discard,
                                    set_state=persist, run=run)
        await reopened.recover("paused")
        await reopened.settled()
        assert consumed[-1] == "third" and reopened.status().state == "paused"
        await reopened.resume()
        await reopened.settled()
        assert consumed[-1] == "survive close"
        await reopened.close()

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_failed_pause_save_keeps_queued_input_and_blocks_dispatch():
    async def scenario():
        records = []
        async def queue(text):
            item = AcceptedInput("input", 1, text, (), "queued")
            records.append(item)
            return item
        async def forbidden(*_args):
            raise AssertionError("must not consume or discard")
        async def persist(_state):
            raise RuntimeError("save unconfirmed")
        scheduler = SessionScheduler(queued_inputs=lambda: tuple(records), queue_user=queue,
                                     consume_user=forbidden, discard_queued=forbidden,
                                     set_state=persist, run=forbidden)
        try:
            await scheduler.pause()
        except RuntimeError as error:
            assert str(error) == "save unconfirmed"
        else:
            raise AssertionError("save failure was hidden")
        await scheduler.submit("preserve")
        await scheduler.settled()
        assert scheduler.status().state == "paused" and len(records) == 1

    asyncio.run(asyncio.wait_for(scenario(), 3))
