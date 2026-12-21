"""Load a reviewed delivery batch into an isolated native task ledger."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path

from runtime import Store, text


VERDICTS = {
    "passed": "已验收",
    "partial": "部分通过",
    "failed": "验收未通过",
    "blocked": "受阻",
    "pending": "待验收",
}


def load_batch(path):
    batch = json.loads(path.read_text(encoding="utf-8-sig"))
    root = Path(batch["workspace"])
    tasks = {task["id"]: task["title"] for task in batch["source_tasks"]}
    rows = batch["deliveries"]
    keys = {text(row["key"], "delivery.key") for row in rows}
    if not rows or len(keys) != len(rows):
        raise ValueError("Deliveries need distinct, stable business keys")
    if len(tasks) != len(batch["source_tasks"]) or {row["source_task"] for row in rows} != tasks.keys():
        raise ValueError("Each source task in the batch must map to at least one delivery")
    for row in rows:
        for field in ("title", "criteria", "finding"):
            text(row[field], field)
        verdict = row["verdict"]
        if verdict not in VERDICTS:
            raise ValueError(f"Unknown verdict for {row['key']}: {verdict}")
        if not row["evidence"]:
            raise ValueError(f"No review evidence for {row['key']}")
        supplemental = row.get("supplemental", [])
        for note in supplemental:
            text(note["title"], "supplemental.title")
            text(note["finding"], "supplemental.finding")
            if not note["evidence"]:
                raise ValueError(f"No supplemental evidence for {row['key']}")
        for ref in row["evidence"] + [ref for note in supplemental for ref in note["evidence"]]:
            text(ref["label"], "evidence.label")
            if not (root / ref["path"]).is_file():
                raise ValueError(f"Evidence file missing: {ref['path']}")
        if verdict == "passed":
            Store.validate_evidence({
                "summary": row["finding"], "source": row["evidence"][0]["path"],
                "expected": row["expected"], "observed": row["observed"],
            })
        else:
            text(row["next"], "next")
    return batch


def import_batch(batch, db):
    store = Store(db)
    title = f"{batch['title']} [{batch['batch']}]"
    existing = next((task for task in store.list_tasks() if task["title"] == title), None)
    task = store.get_task(existing["id"]) if existing else store.create_task(
        title, "按业务交付项和验收证据核算本批结果", project_tag=batch.get("project_tag", batch["project"])
    )
    if "project_tag" in batch and task["project_tag"] != batch["project_tag"]:
        task = store.task_classify(task["id"], batch["project_tag"])
    root = Path(batch["workspace"])
    rows = batch["deliveries"]
    payloads = {row["key"]: {**row, "workspace": str(root)} for row in rows}
    for item in task["items"]:
        if payloads.get(item["key"]) != item["payload"]:
            raise ValueError("Batch changed after import; use a new batch revision to retain the original review")
    for row in rows:
        key, verdict = row["key"], row["verdict"]
        item = store.add_item(task["id"], key, row["title"], payload=payloads[key])
        if item["state"] != "pending" or verdict not in ("passed", "blocked"):
            continue
        claim = store.claim(task["id"], "business-acceptance", item_key=key)
        if claim is None:
            raise ValueError(f"Unable to register the reviewed outcome for {key}")
        token = claim["claim_token"]
        if verdict == "passed":
            store.complete(item["id"], token, {
                "summary": row["finding"],
                "source": str(root / row["evidence"][0]["path"]),
                "expected": row["expected"],
                "observed": row["observed"],
                "references": row["evidence"],
            })
        else:
            store.defer(item["id"], token, {"evidence": row["evidence"]}, row["next"], blocked=True)
    task = store.get_task(task["id"])
    for item in task["items"]:
        if (item["state"] == "completed") != (item["payload"]["verdict"] == "passed"):
            raise ValueError(f"Runtime completion disagrees with the reviewed verdict: {item['key']}")
    return task


def render_report(batch, task, folder):
    root = Path(batch["workspace"])
    rows = [item["payload"] for item in task["items"]]
    counts = Counter(row["verdict"] for row in rows)
    total, passed = len(rows), counts["passed"]
    breakdown = "；".join(f"{label} {counts[key]} 项" for key, label in VERDICTS.items() if key != "passed")
    def links(evidence):
        refs = []
        for ref in evidence:
            target = (root / ref["path"]).resolve()
            link = Path(os.path.relpath(target, folder)).as_posix()
            refs.append(f"[{ref['label']}](<{link}>)")
        return "、".join(refs)

    lines = [
        f"# {batch['title']}", "",
        f"**{passed}/{total} 项已验收（{passed / total:.1%}）** · {breakdown}", "",
        f"批次：{batch['batch']}。范围：YonCode「{batch['project']}」的 {len(batch['source_tasks'])} 张来源任务卡；",
        "按可独立验收的交付项计数。每项须达到本行标准才计入通过；任务卡状态和会话运行不参与计算。", "",
        "| 交付项 | 通过标准 | 结论与证据 | 下一步 |",
        "| --- | --- | --- | --- |",
    ]
    for row in rows:
        result = f"**{VERDICTS[row['verdict']]}**：{row['finding']}（{links(row['evidence'])}）"
        cells = (row["title"], row["criteria"], result, row.get("next") or "—")
        lines.append("| " + " | ".join(cell.replace("|", r"\|").replace("\n", " ") for cell in cells) + " |")
    supplemental = [note for row in rows for note in row.get("supplemental", [])]
    if supplemental:
        lines.extend(["", "## 补充证据（不计入交付项）", ""])
        for note in supplemental:
            lines.append(f"- **{note['title']}**：{note['finding']}（{links(note['evidence'])}）")
    lines.extend(["", "## 来源任务与交付项", ""])
    for source in batch["source_tasks"]:
        titles = "、".join(row["title"] for row in rows if row["source_task"] == source["id"])
        lines.append(f"- {source['title']} → {titles}")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path, help="reviewed local JSON batch")
    path = parser.parse_args().batch.resolve()
    batch = load_batch(path)
    task = import_batch(batch, path.with_suffix(".sqlite3"))
    report = path.with_suffix(".md")
    report.write_text(render_report(batch, task, report.parent), encoding="utf-8")
    passed = sum(item["payload"]["verdict"] == "passed" for item in task["items"])
    print(f"{passed}/{task['total']} passed · {report}")


if __name__ == "__main__":
    main()
