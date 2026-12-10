import unittest
from runtime.dispatcher import Dispatcher

async def success(key, stage):
    return True

class DispatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_pipeline(self):
        d = Dispatcher([(str(i), str(i), success) for i in range(3)])
        self.assertTrue(await d.submit("event", "issue"))
        self.assertFalse(await d.submit("event", "issue"))
        await d.dispatch()
        self.assertEqual(d.tasks["issue"].stage, 3)
        self.assertEqual(len(d.audit), 3)

    async def test_independence(self):
        d = Dispatcher([("a", "same", success), ("b", "same", success)])
        await d.submit("event", "issue")
        await d.dispatch()
        self.assertEqual(d.tasks["issue"].stage, 1)

    async def test_stop(self):
        d = Dispatcher([("a", "p", success)])
        await d.submit("event", "issue")
        d.stopped = True
        await d.dispatch()
        self.assertEqual(d.tasks["issue"].stage, 0)
