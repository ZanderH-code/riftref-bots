import unittest
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import bot
import monitor


class MonitorTest(unittest.IsolatedAsyncioTestCase):
    async def test_health_requires_online_qq(self):
        with patch("bot.nonebot.get_bots", return_value={}):
            self.assertEqual((await bot.monitor_health()).status_code, 503)
        online = type("OnlineBot", (), {"get_status": AsyncMock(return_value={"online": True})})()
        with patch("bot.nonebot.get_bots", return_value={"1": online}):
            self.assertEqual((await bot.monitor_health()).status_code, 200)
        online.get_status.return_value = {"online": False}
        with patch("bot.nonebot.get_bots", return_value={"1": online}):
            self.assertEqual((await bot.monitor_health()).status_code, 503)

    async def test_unresponsive_qq_is_unhealthy(self):
        online = type("OnlineBot", (), {"get_status": AsyncMock(side_effect=TimeoutError())})()
        with patch("bot.nonebot.get_bots", return_value={"1": online}):
            self.assertEqual((await bot.monitor_health()).status_code, 503)

    def test_checks_bot_and_search_api(self):
        with patch("monitor.read_health", side_effect=[True, True]):
            self.assertEqual([], monitor.problems())
        with patch("monitor.read_health", side_effect=[False, True]):
            self.assertEqual(["机器人或 QQ 连接异常"], monitor.problems())
        with patch("monitor.read_health", side_effect=[True, False]):
            self.assertEqual(["资料查询服务异常"], monitor.problems())

    def test_alert_only_after_two_failed_checks_and_recovers(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(monitor, "STATE", Path(directory) / "state"), \
             patch.dict("os.environ", {"RIFTREF_HEARTBEAT_URL": "https://hc-ping.com/test"}), \
             patch("monitor.problems", side_effect=[[], ["故障"], ["故障"], []]), \
             patch("urllib.request.urlopen") as send:
            self.assertEqual(0, monitor.main())
            self.assertEqual(0, monitor.main())
            self.assertEqual(1, send.call_count)
            self.assertEqual(0, monitor.main())
            self.assertTrue(send.call_args.args[0].full_url.endswith("/fail"))
            self.assertEqual(0, monitor.main())
            self.assertEqual("https://hc-ping.com/test", send.call_args.args[0].full_url)
