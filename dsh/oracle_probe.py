"""Private Oracle-side projection of explicitly linked superagent tickets and their result files."""
import json
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen


def get(api, path):
    request = Request(api + "/" + path,
                      headers={"x-orchestrator-request": "1"})
    with urlopen(request, timeout=8) as reply:
        return json.load(reply)


def epoch(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def direct_receipt(spec):
    """The supervisor can do the work during admission without creating a worker ticket."""
    expected = spec.get("directReceipt")
    if not expected:
        return None
    url = urlsplit(spec["reference"])
    owner, repo, kind, number = url.path.strip("/").split("/")
    if url.hostname != "github.com" or kind != "issues" or int(number) != spec["number"]:
        raise ValueError("Invalid bound GitHub issue")
    endpoint = f"repos/{owner}/{repo}/issues/{number}/comments?per_page=100"
    reply = subprocess.run(["gh", "api", "--hostname", url.hostname, "--paginate", "--slurp",
                            "--cache", "45s", endpoint], check=True, capture_output=True, timeout=15)
    for page in json.loads(reply.stdout):
        for comment in page:
            if (comment["user"]["login"].casefold() == expected["actor"].casefold()
                    and comment["body"].strip().startswith(expected["prefix"])
                    and epoch(comment["created_at"]) >= epoch(spec.get("revisedAt", spec["createdAt"]))):
                return comment
    return None


def record(api, spec):
    row = {k: spec[k] for k in ("key", "reference", "coveredKeys")}
    since = epoch(spec.get("revisedAt", spec["createdAt"]))
    row.update(status="Revision sent to Oracle" if spec.get("revisedAt") else "Sent to Oracle", updatedAt=since)
    try:
        thread = get(api, "threads/" + quote("github:" + str(spec["number"]),safe=""))
    except HTTPError as exc:
        if exc.code == 404:
            return row
        raise
    if thread["url"].split("#", 1)[0] != spec["reference"]:
        raise ValueError("Superagent thread links to a different issue")
    if epoch(thread["lastAt"]) < since:
        return row
    row["updatedAt"] = epoch(thread["lastAt"])
    decision = max((d for d in thread["decisions"] if d["kind"] in ("accept", "attach", "ignore", "stop")
                    and epoch(d["at"]) >= since),
                   key=lambda d: d["at"], default={})
    if decision:
        row["decisionId"] = decision["id"]
        row["updatedAt"] = max(row["updatedAt"], epoch(decision["at"]))
    out = Path(__file__).parent / spec["artifact"]
    if out.is_symlink() or not out.resolve().is_relative_to(Path(__file__).parent.resolve()):
        raise ValueError("Invalid result path")
    returned = out.is_file() and out.stat().st_size and out.stat().st_mtime >= since
    if not thread["tickets"]:
        if decision.get("kind") in ("ignore", "stop"):
            receipt = direct_receipt(spec)
            if receipt:
                row["receipt"] = receipt["html_url"]
                row["updatedAt"] = max(row["updatedAt"], epoch(receipt["updated_at"]))
                row["status"] = "Awaiting Oracle output"
                if returned:
                    row.update(status="Oracle returned", artifact=spec["artifact"], artifactModified=out.stat().st_mtime)
            else:
                row["status"] = "Not accepted by Oracle"
        elif thread["stage"] == "evaluating":
            row["status"] = "Oracle assessing"
        elif thread["stage"] == "error":
            row["status"] = "Oracle blocked"
        else:
            row["status"] = "Awaiting Oracle assignment"
        return row
    if len(thread["tickets"]) != 1:
        raise RuntimeError("More than one ticket on a single-work-order thread")
    row["ticketId"] = thread["tickets"][0]["id"]
    ticket = get(api, "tickets/" + quote(row["ticketId"],safe=""))
    assignment = max(ticket["assignments"], key=lambda a: a["createdAt"], default={})
    report = assignment.get("report") or {}
    stamps = [epoch(x) for x in [ticket.get("updatedAt"), assignment.get("startedAt"),
                                  assignment.get("endedAt"), report.get("at")] if x]
    row["updatedAt"] = max([row["updatedAt"], *stamps])
    if assignment.get("ref"):
        row["sessionId"] = assignment["ref"]
    if ticket.get("action") in ("delivery", "answer", "blocked", "failed"):
        row["status"] = "Oracle blocked"
    elif report.get("state") == "ready" or (ticket.get("ended") or {}).get("outcome") in ("completed", "merged"):
        row["status"] = "Oracle returned" if returned else "Awaiting Oracle output"
    elif ticket.get("stage") == "ended":
        row["status"] = "Oracle ended"
    elif not assignment.get("startedAt"):
        row["status"] = "Queued on Oracle"
    elif report.get("state") == "waiting":
        row["status"] = "Oracle waiting"
    else:
        row["status"] = "With Oracle"
    if row["status"] == "Oracle returned":
        row["artifact"] = spec["artifact"]
        row["artifactModified"] = out.stat().st_mtime
    return row


if __name__ == "__main__":
    bindings = json.loads(Path(__file__).with_name("bindings.json").read_text(encoding="utf-8"))
    print(json.dumps([record(bindings["api"], s) for s in bindings["orders"]], ensure_ascii=True))
