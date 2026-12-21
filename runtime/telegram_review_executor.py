#!/usr/bin/env python3
"""Run scoped Telegram and scheduled evaluation changes on Oracle and publish verified commits."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from telegram_review_cards import EVAL_DELIVERY, ensure_schema


def normalize_spec(spec):
    if not isinstance(spec, dict):
        raise ValueError("execution must be an object")
    result = {k: spec.get(k) for k in ("repository", "branch", "workflow", "acceptance", "paths")}
    for k in ("repository", "branch", "workflow", "acceptance"):
        if not isinstance(result[k], str) or not result[k].strip():
            raise ValueError(f"execution.{k} is required")
    if not re.fullmatch(r"zhiyaunhe-ops/[\w.-]+", result["repository"], re.ASCII):
        raise ValueError("execution repository must be owned by zhiyaunhe-ops")
    if not re.fullmatch(r"[\w.-]+\.ya?ml", result["workflow"], re.ASCII):
        raise ValueError("specify a GitHub Actions workflow filename")
    branch = result["branch"]
    if not re.fullmatch(r"[A-Za-z0-9][\w./-]*", branch) or ".." in branch or "//" in branch or branch.endswith((".", "/", ".lock")):
        raise ValueError("invalid target branch")
    paths = result["paths"]
    if not isinstance(paths, list) or not paths:
        raise ValueError("list the exact repository-relative files to change")
    for name in paths:
        if not isinstance(name, str) or not name or name.startswith(("/", "-", ":")) or "\\" in name or any(
                part in ("", ".", "..") or part.casefold()==".git" for part in name.split("/")):
            raise ValueError("invalid repository file path")
    result["paths"] = sorted(set(paths))
    return result


def approved(con, key):
    row = con.execute("""SELECT vote.decision,scope.decision FROM telegram_product_review_cards c
        JOIN telegram_product_review_status vote USING (approval_key)
        JOIN telegram_product_review_cards owner ON owner.approval_key='EXEC-SCOPE-1124' AND owner.source=c.source
        JOIN telegram_product_review_status scope ON scope.approval_key=owner.approval_key
        JOIN telegram_review_execution e ON e.approval_key=c.approval_key
        WHERE c.approval_key=? AND vote.delivery='sent' AND scope.delivery='sent'""", (key,)).fetchone()
    return bool(row and row[0]=="同意" and (row[1]=="本次及今后" or (
        row[1]=="仅本次三项" and key in {"MCP-1124-1","MCP-1124-2","MCP-1124-3"})))


def scheduled_eval_job(con, key):
    return con.execute("""SELECT 1 FROM telegram_product_review_cards c
        JOIN scheduled_eval_batches b ON b.source=c.source AND b.batch=c.remote_session
        JOIN scheduled_eval_recommendations r
            ON r.source=b.source AND r.batch=b.batch AND r.approval_key=c.approval_key
        JOIN telegram_review_execution e ON e.approval_key=c.approval_key
        WHERE c.approval_key=? AND c.delivery=? AND r.scoped=1""", (key, EVAL_DELIVERY)).fetchone() is not None


def authorized(con, key):
    return scheduled_eval_job(con, key) or approved(con, key)


def phase(con, key, state, detail, sha=None):
    with con:
        con.execute("""UPDATE telegram_review_execution SET phase=?,detail=?,sha=coalesce(?,sha),updated=?
                       WHERE approval_key=?""", (state, detail, sha, time.time(), key))
        con.execute("""DELETE FROM telegram_product_review_display WHERE (source,message_id) IN
                       (SELECT source,message_id FROM telegram_product_review_cards WHERE approval_key=?)""", (key,))


def cmd(*argv, cwd=None, timeout=120):
    run = subprocess.run(argv, cwd=cwd, text=True, encoding="utf8", errors="replace",
                         capture_output=True, timeout=timeout, env={**os.environ, "GIT_TERMINAL_PROMPT":"0"})
    if run.returncode:
        raise RuntimeError((run.stderr or run.stdout or f"{argv[0]} exit {run.returncode}")[-1800:].strip())
    return run.stdout.strip()


def gh_json(*argv):
    return json.loads(cmd("gh", *argv))


def stage_name(key):
    return "codex/telegram-" + hashlib.sha256(key.encode()).hexdigest()[:18]


def checkout(root, key, spec):
    directory = root / stage_name(key).split("/")[-1]
    directory.mkdir(parents=True, exist_ok=True)
    repo = directory / "repo"
    url = "https://github.com/" + spec["repository"] + ".git"
    if not repo.exists():
        cmd("git","clone","--branch",spec["branch"],"--single-branch",url,str(repo),timeout=600)
    if cmd("git","remote","get-url","origin",cwd=repo) != url or cmd("git","remote","get-url","--push","origin",cwd=repo) != url:
        raise RuntimeError("checkout does not point to the approved repository")
    cmd("git","remote","-v",cwd=repo)
    info = gh_json("repo","view",spec["repository"],"--json","viewerPermission")
    if info["viewerPermission"] not in ("ADMIN","WRITE","MAINTAIN"):
        raise RuntimeError("GitHub account lacks push permission")
    return directory, repo


def file_path(repo, name):
    path = repo / name
    if path.resolve() != path or any(p.is_symlink() for p in [path,*path.parents] if p.is_relative_to(repo)):
        raise ValueError(f"unsupported symlink in approved file path: {name}")
    return path


def proposal(directory, repo, key, spec, body, *, scheduled=False):
    payload = {}
    for name in spec["paths"]:
        path = file_path(repo, name)
        payload[name] = path.read_text(encoding="utf8") if path.exists() else None
    origin = "scheduled evaluation's" if scheduled else "owner's"
    prompt = (f"Implement the following {origin} scoped product change. Use only the supplied repository files. "
              "Return JSON containing the complete UTF-8 content of each changed file and a concise summary. "
              "Omit unchanged files. Do not invoke shell or Git. If further inputs are needed return blocked with reason. "
              "CI and publishing are handled separately.\n"+json.dumps({"key":key,"request":body,
              "spec":spec,"files":payload},ensure_ascii=False))
    schema = {"type":"object","additionalProperties":False,"required":["blocked","summary","files"],
              "properties":{"blocked":{"type":"boolean"},"summary":{"type":"string"},"files":{"type":"array",
              "items":{"type":"object","additionalProperties":False,"required":["path","content"],
              "properties":{"path":{"type":"string"},"content":{"type":"string"}}}}}}
    schema_file, result = directory/"schema.json", directory/"proposal.json"
    schema_file.write_text(json.dumps(schema),encoding="utf8")
    # The result file becomes reusable only when Codex reports a completed turn.
    temp = directory/"proposal.pending"
    if not result.is_file():
        with (directory/"codex.jsonl").open("wb") as log, (directory/"codex.stderr").open("wb") as err:
            run = subprocess.run(["codex","exec","--json","--output-schema",str(schema_file),
                                  "--output-last-message",str(temp),"-"],input=prompt.encode(),
                                  stdout=log,stderr=err,cwd=repo,timeout=1500)
        if run.returncode:
            raise RuntimeError(f"Oracle Codex failed; see {directory}/codex.stderr")
        events = [json.loads(s) for s in (directory/"codex.jsonl").read_text(encoding="utf8").splitlines() if s]
        if not any(e.get("type")=="turn.completed" for e in events):
            raise RuntimeError("Codex turn did not complete")
        temp.replace(result)
    answer = json.loads(result.read_text(encoding="utf8"))
    if answer["blocked"]:
        raise RuntimeError(answer["summary"])
    seen = set()
    for edit in answer["files"]:
        name = edit["path"]
        if name not in payload or name in seen:
            raise ValueError("Codex returned a file outside the approved changes")
        seen.add(name)
        path = file_path(repo,name)
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(edit["content"].encode("utf8"))
    return answer["summary"]


def check_target(repo, spec, sha):
    target = spec["branch"]
    cmd("git","fetch","origin",f"refs/heads/{target}:refs/remotes/origin/{target}",cwd=repo)
    base = cmd("git","rev-parse","refs/remotes/origin/"+target,cwd=repo)
    if cmd("git","merge-base",base,sha,cwd=repo) != base:
        raise RuntimeError("target branch advanced; reconcile and rerun CI before publishing")
    return base


def advance(con, row, root):
    key, state = row["approval_key"], row["phase"]
    scheduled = scheduled_eval_job(con, key)
    spec = normalize_spec(json.loads(row["spec"]))
    directory, repo = checkout(root,key,spec)
    staged = stage_name(key)
    head = row["sha"]
    if state in ("waiting","coding"):
        if state=="waiting":
            phase(con,key,"coding","Oracle Codex 正在处理")
        # Worktree is private to this ticket. Resume an already committed local change after restart.
        branch = cmd("git","branch","--show-current",cwd=repo)
        if branch != staged:
            cmd("git","switch","-c",staged,cwd=repo)
        previous = cmd("git","log","-1","--format=%s",cwd=repo)
        subject = ("Implement scheduled evaluation change " if scheduled else "Implement approved product change ") + key
        if previous != subject:
            summary = proposal(directory,repo,key,spec,row["card_text"],scheduled=scheduled)
            changed = cmd("git","status","--porcelain","--untracked-files=all",cwd=repo)
            if not changed:
                phase(con,key,"needs_verification","Codex 未产出文件差异；请核对原版本是否已满足验收条件。")
                return
            cmd("git", "add", "-A", cwd=repo)
            actual = set(cmd("git", "-c", "core.quotepath=false", "diff", "--cached", "--name-only", "-z",
                             cwd=repo).strip("\0").split("\0"))
            if not actual.issubset(set(spec["paths"])):
                raise RuntimeError("staged changes exceed the approved file list")
            if scheduled:
                details = con.execute("SELECT details FROM telegram_review_memory WHERE approval_key=?",
                                      (key,)).fetchone()
                memory = json.loads(details[0])
                summary += (f"\n\nProblem: {memory['problem_id']}\nReason: {memory['rationale']}"
                            f"\nExpected outcome: {memory['prediction']}\nMeasure: {memory['metric']}"
                            f"\nEvidence: {memory['evidence']}")
            model = codex_model(directory)
            cmd("git", "-c", "user.name=Oracle Codex", "-c", "user.email=codex@users.noreply.github.com",
                "commit", "-m", subject, "-m", summary,
                "-m", f"Submitted-by: Codex ({model})", cwd=repo)
        head = cmd("git","rev-parse","HEAD",cwd=repo)
        phase(con,key,"staging","候选提交等待 GitHub Actions",head)
        state="staging"
    if not authorized(con,key):
        return
    if state=="staging":
        check_target(repo,spec,head)
        cmd("git","push","origin",f"{head}:refs/heads/{staged}",cwd=repo)
        phase(con,key,"testing","已推送候选分支，等待 GitHub Actions",head)
        return
    cmd("git","fetch","origin","refs/heads/"+staged,cwd=repo)
    if cmd("git","rev-parse","FETCH_HEAD",cwd=repo)!=head:
        raise RuntimeError("candidate ref differs from approved job SHA")
    runs=gh_json("run","list","-R",spec["repository"],"--workflow",spec["workflow"],"--branch",staged,
                 "--commit",head,"--limit","10","--json","headSha,status,conclusion,url,createdAt")
    run=next((r for r in runs if r["headSha"]==head),None)
    if not run:
        age=time.time()-row["updated"]
        if state=="testing" and age>90:
            cmd("gh","workflow","run",spec["workflow"],"-R",spec["repository"],"--ref",staged)
            phase(con,key,"dispatched","已请求对候选提交运行 CI",head)
        elif state=="dispatched" and age>900:
            raise RuntimeError("no workflow run for the candidate SHA")
        return
    if run["status"]!="completed":
        return
    if run["conclusion"]!="success":
        raise RuntimeError("GitHub Actions "+run["conclusion"]+": "+run["url"])
    if authorized(con,key):
        base=check_target(repo,spec,head)
        if base!=head:
            cmd("git","push","origin",f"{head}:refs/heads/{spec['branch']}",cwd=repo)
        actual=cmd("git","ls-remote","origin","refs/heads/"+spec["branch"],cwd=repo).split()[0]
        if actual!=head:
            raise RuntimeError("target ref did not match verified SHA")
        phase(con,key,"published",run["url"],head)


def codex_model(directory):
    events = [json.loads(s) for s in (directory/"codex.jsonl").read_text(encoding="utf8").splitlines() if s]
    thread = next((e.get("thread_id") for e in events if e.get("type")=="thread.started"), None)
    if thread and re.fullmatch(r"[0-9a-fA-F-]{36}",thread):
        for path in (Path.home()/".codex"/"sessions").rglob("*"+thread+".jsonl"):
            with path.open(encoding="utf8") as stream:
                for line in stream:
                    record=json.loads(line)
                    if record.get("type")=="turn_context" and record["payload"].get("model"):
                        return record["payload"]["model"]
    return "unknown"


def main():
    import fcntl
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",type=Path,default=Path(__file__).resolve().parent/"data"/"tasks.sqlite3")
    parser.add_argument("--root",type=Path,default=Path.home()/".local/share/yonclaw-telegram-executor")
    args=parser.parse_args()
    root=args.root.resolve()
    root.mkdir(parents=True,exist_ok=True)
    with (root/"executor.lock").open("a") as lock, contextlib.closing(
            sqlite3.connect(args.db.resolve().as_uri()+"?mode=rw",uri=True,timeout=30)) as con:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with con:
            ensure_schema(con)
        con.row_factory=sqlite3.Row
        rows=con.execute("""SELECT e.*,c.card_text,c.delivery FROM telegram_review_execution e
                            JOIN telegram_product_review_cards c USING(approval_key)
                            WHERE e.phase IN ('waiting','coding','staging','testing','dispatched')
                            ORDER BY CASE WHEN c.delivery=? THEN 0 ELSE e.updated END,c.rowid""",
                         (EVAL_DELIVERY,)).fetchall()
        scheduled_targets = set()
        for row in rows:
            if authorized(con,row["approval_key"]):
                try:
                    if row["delivery"] == EVAL_DELIVERY:
                        spec = normalize_spec(json.loads(row["spec"]))
                        target = (spec["repository"], spec["branch"])
                        if target in scheduled_targets:
                            continue
                        scheduled_targets.add(target)
                    advance(con,row,root)
                except (OSError,RuntimeError,ValueError,subprocess.TimeoutExpired) as exc:
                    phase(con,row["approval_key"],"blocked",str(exc))


if __name__=="__main__":
    main()
