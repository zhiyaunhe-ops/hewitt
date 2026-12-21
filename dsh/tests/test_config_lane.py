"""Assignment routing through the toolkit boundary, without a live ledger."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
from scheduler_pool import item_pool_kind


class Routes(unittest.TestCase):
    def route(self, title, tag="SAMPLE-Private", **kwargs):
        with tempfile.TemporaryDirectory() as root:
            entry = Path(root) / "tools/config-sync/lane.py"
            entry.parent.mkdir(parents=True)
            entry.touch()
            entry.with_name("workflow.py").touch()
            store = MagicMock()
            store.add_local_item_locked.return_value = dict(key="example", id="item", state="queued")
            scope = dict(workspace=root, project_tag=tag, queue="queue")
            args = dict(key="example", title=title, brief="UAT", criteria="配置回读", **kwargs)
            import json
            import ledger_connections
            cfg = dict(queue="queue", db="unused", workspace=root)
            binding = Path(root) / "binding.json"
            binding.write_text(json.dumps(cfg))
            with (patch.object(bridge.Store, "open_existing", return_value=store),
                  patch.object(bridge, "register_worker_scope", return_value=cfg),
                  patch.object(bridge, "resolve_scope", return_value=scope),
                  patch("routing.read_live_binding", return_value=cfg),
                  patch("ledger_connections.schema_version", return_value=ledger_connections.LEDGER_SCHEMA_VERSION),
                  patch.object(bridge, "launch")):
                bridge.call(binding, "toolkit", dict(workspace=root, project_tag=tag, assign=args))
            return store.add_local_item_locked.call_args.kwargs["payload"]

    def test_simple(self):
        for title in ("模板字段取消必填", "同步前端脚本", "Hide template field"):
            payload = self.route(title)
            self.assertIn("[config-sync]", payload["brief"])
            self.assertEqual(item_pool_kind({"payload": payload}), "non_browser")

    def test_workflow_labels(self):
        for title in ("把审批步骤改成英文", "审批流节点去掉人名", "Rename approval steps"):
            payload = self.route(title)
            self.assertEqual(payload["module"], "config-sync:workflow")
            self.assertIn("只读止于预演", payload["brief"])
            self.assertEqual(item_pool_kind({"payload": payload}), "non_browser")
        payload = self.route("仅改名，员工页面验收", tag="SAMPLE", module="config-sync:workflow")
        self.assertIn("[config-sync:workflow]", payload["brief"])
        self.assertEqual(item_pool_kind({"payload": payload}), "browser")

    def test_specialist_workflows(self):
        for title in ("审批流改名并改审批人名单", "审批步骤英文，更新分支条件", "审批流节点报错",
                      "工作流步骤改名并更新脚本", "Rename approval steps and change approvers"):
            for options in ({}, {"module": "config-sync:workflow"}):
                self.assertEqual(self.route(title, **options)["brief"], "UAT")
        self.assertEqual(self.route("审批流字段隐藏")["brief"], "UAT")
        self.assertEqual(self.route("审批流步骤改名", environment="prod")["brief"], "UAT")

    def test_original_scope(self):
        for args in ({"execution_mode": "diagnosis"}, {"tag": "Other"}, {"environment": "prod"}):
            self.assertEqual(self.route("字段隐藏", **args)["brief"], "UAT")
        for title in ("排查隐藏字段", "其他任务", "生产脚本更新"):
            self.assertEqual(self.route(title)["brief"], "UAT")

    def test_acceptance(self):
        for title in ("模板字段取消必填，员工重开", "更新脚本并验收"):
            payload = self.route(title)
            self.assertIn("[config-sync]", payload["brief"])
            self.assertEqual(item_pool_kind({"payload": payload}), "browser")
        self.assertTrue(self.route("模板字段隐藏", browser_required=True)["browser_required"])
