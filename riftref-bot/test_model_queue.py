import asyncio
import threading
import unittest
from unittest.mock import AsyncMock, patch

import bot


class ModelQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gate = asyncio.Semaphore(1)
        self.send = AsyncMock()
        self.gate_patch = patch.object(bot, "model_gate", self.gate)
        self.send_patch = patch.object(bot.matcher, "send", self.send)
        self.gate_patch.start()
        self.send_patch.start()
        self.addCleanup(self.gate_patch.stop)
        self.addCleanup(self.send_patch.stop)

    async def test_waiting_request_reports_queue_then_runs(self):
        started, release = threading.Event(), threading.Event()
        def slow():
            started.set()
            release.wait(2)
            return "first"

        bot.model_deadline.set(asyncio.get_running_loop().time() + 2)
        first = asyncio.create_task(bot.run_model_work(slow))
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
        second = asyncio.create_task(bot.run_model_work(lambda: "second"))
        await asyncio.sleep(0.05)
        self.assertTrue(any("排队" in str(c.args[0]) for c in self.send.call_args_list))
        self.assertFalse(second.done())
        release.set()
        self.assertEqual(await first, "first")
        self.assertEqual(await second, "second")

    async def test_timeout_keeps_slot_until_background_work_finishes(self):
        started, release = threading.Event(), threading.Event()
        def slow():
            started.set()
            release.wait(2)
            return "late"

        bot.model_deadline.set(asyncio.get_running_loop().time() + 0.1)
        first = asyncio.create_task(bot.run_model_work(slow))
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
        with self.assertRaises(TimeoutError):
            await first
        self.assertTrue(self.gate.locked())
        release.set()
        for _ in range(50):
            if not self.gate.locked():
                break
            await asyncio.sleep(0.01)
        self.assertFalse(self.gate.locked())

    async def test_queue_time_counts_toward_total_limit(self):
        await self.gate.acquire()
        bot.model_deadline.set(asyncio.get_running_loop().time() + 0.05)
        called = False
        def work():
            nonlocal called
            called = True
        with self.assertRaises(TimeoutError):
            await bot.run_model_work(work)
        self.assertFalse(called)
        self.gate.release()


if __name__ == "__main__":
    unittest.main()
