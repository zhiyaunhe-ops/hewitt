"""Opt-in workspace adapter for ordinary configuration assignments. Never grants write access."""
import re
from pathlib import Path


WORKFLOW = "config-sync:workflow"


def workflow_labels(text, module):
    # A module hint is not permission to change the approval chain.
    if re.search(r"条件|分支|路由|阈值|金额|人员|审批人(?!名(?!单))|参与人|绑定|会签|加签|增删|新增|删除|"
                 r"启用|停用|脚本|模板字段|condition|branch|rout(?:e|ing)|threshold|amount|"
                 r"assignee|approver(?! names?)|participant|binding|script|disable|enable", text, re.I):
        return False
    if module:
        return module == WORKFLOW
    return (re.search(r"步骤|节点|环节|\b(?:steps?|nodes?|stages?)\b", text, re.I)
            and re.search(r"英文|英语|名称|改名|重命名|去掉?人名|去姓?名|rename|labels?|names?|english", text, re.I))


def route_config(scope, title, payload):
    if scope["project_tag"] not in {"SAMPLE", "SAMPLE-Private"}:
        return
    if not (Path(scope["workspace"]) / "tools/config-sync/lane.py").is_file():
        return
    if payload.get("execution_mode") not in (None, "standard_config"):
        return
    if payload.get("environment", "UAT").upper() not in {"UAT", "SAMPLE UAT", "SAMPLE-UAT"}:
        return
    text = "\n".join((title, payload["brief"], payload["criteria"]))
    if re.search(r"生产|正式环境|排查|根因|故障|诊断|bug|investigat|production|unknown|结果不明", text, re.I):
        return
    module = payload.get("module", "")
    workflow = module == WORKFLOW or re.search(
        r"审批流|工作流|workflow|审批.{0,12}(?:步骤|节点|环节)|approval.{0,15}(?:step|stage|node)", text, re.I)
    if workflow:
        if not workflow_labels(text, module) or re.search(r"报错|异常|失败|修复|故障|error|fail|diagnos|troubleshoot|\bprod\b", text, re.I):
            return
        if not (Path(scope["workspace"]) / "tools/config-sync/workflow.py").is_file():
            return
    ui = re.search(r"模板|字段|template|field|SAMPLE_\w+", text, re.I) and re.search(
        r"隐藏|显示|可见|必填|可选|hide|show|visib|requir|nullable", text, re.I)
    script = re.search(r"脚本|script\b", text, re.I) and re.search(r"同步|发布|部署|更新|sync|deploy|publish", text, re.I)
    if not workflow and module not in ("config-sync:ui", "config-sync:script") and not (ui or script):
        return
    # Mixed tasks still need their original runtime pool and acceptance checks.
    runtime = (payload.get("browser_required") or payload.get("pool") == "browser"
               or payload.get("roles") or payload.get("space_id") or payload.get("role")
               or re.search(r"员工|登录|截图|页面|保存|提交|提账|重开|运行时|回归|验收|浏览器|Ego|employee|save|submit|reopen|runtime|browser", text, re.I))
    if not runtime:
        payload["browser_required"] = False
    payload["execution_mode"] = "standard_config"
    if workflow:
        payload["module"] = WORKFLOW
        payload["brief"] += (
            "\n[config-sync:workflow] 先读 tools/config-sync/README.md 的审批步骤示例。"
            "按原项授权用模型 ID 和步骤 resourceId 生成一份 kind=workflow 请求，只改英文步骤名，不加姓名。"
            "用 python -X utf8 tools/config-sync/lane.py plan <请求文件>，再 preview；"
            "只读止于预演，仅明确授权发布才 apply。冲突隔离，写入结果不明停批回查，禁止重放。"
            "回报版本、独立回读和证据；快照门禁及员工验收仍按原项执行。"
        )
        return
    payload["brief"] += (
        "\n[config-sync] 先读 tools/config-sync/README.md；用 python -X utf8 tools/config-sync/lane.py scan。"
        "原项内一次生成本地批量计划，按授权 preview / apply，异常单列，不按卡拆派。"
        "只读任务只扫描；路由不授予写权限。未知结果先回读。配置回读、快照门禁和原业务验收分别报告。"
    )
