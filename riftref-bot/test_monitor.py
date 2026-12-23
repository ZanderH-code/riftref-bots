import os
import tempfile
import unittest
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

    def test_reports_each_unhealthy_service(self):
        services = {":8080/": "机器人或 QQ 连接异常", ":8091/": "资料查询服务异常", ":8092/": "共享裁判桥接服务异常"}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(monitor, "OUTBOX_DIR", Path(directory)), \
             patch.dict("os.environ", {"RIFTREF_SEARCH_API": "http://127.0.0.1:8091"}):
            os.environ.pop("JUDGE_BRIDGE_HEALTH_URL", None)
            with patch("monitor.read_health", return_value=True):
                self.assertEqual([], monitor.problems())
            for port, problem in services.items():
                with self.subTest(port=port), \
                     patch("monitor.read_health", side_effect=lambda url: port not in url):
                    self.assertEqual([problem], monitor.problems())
            # Production searches in-process, so there is no search service to check.
            with patch.dict("os.environ", {"RIFTREF_SEARCH_API": "inprocess"}), \
                 patch("monitor.read_health", side_effect=lambda url: ":8091/" not in url):
                self.assertEqual([], monitor.problems())

    def test_reports_failed_and_stale_monitor_heartbeats(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "x-heartbeat.json"
            self.assertIsNone(monitor.check_heartbeat(path, 60, "X 监控", now=1000))
            for content, problem in (('{"ts": 950, "ok": true}', None),
                                     ('{"ts": 900, "ok": true}', "X 监控心跳超时"),
                                     ('{"ts": 950, "ok": false}', "X 监控运行报错"),
                                     ('broken', "X 监控心跳异常")):
                with self.subTest(content=content):
                    path.write_text(content, encoding="utf-8")
                    self.assertEqual(problem, monitor.check_heartbeat(path, 60, "X 监控", now=1000))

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
