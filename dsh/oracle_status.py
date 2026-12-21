"""Read linked Oracle superagent receipts; collect returned products, never issue new work."""
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path


def read_status(cfg):
    if not cfg.get("oracle_status"):
        return []
    binding = Path(cfg["oracle_status"])
    config = json.loads(binding.read_text(encoding="utf-8"))
    base = Path(config["local"])
    remote = config["remote"]
    records = base / "tracking.json"
    old = json.loads(records.read_text(encoding="utf-8")) if records.exists() else []
    if records.exists() and time.time()-records.stat().st_mtime < 45:
        return old
    ssh = ["pwsh.exe","-NoProfile","-File",config["sshx"],"-Target",config["host"]]
    def run(args):
        p = subprocess.run(ssh+args,capture_output=True,timeout=30,creationflags=subprocess.CREATE_NO_WINDOW)
        if p.returncode:
            raise OSError(p.stderr.decode(errors="replace").strip() or "Oracle SSH read failed")
        return p.stdout
    try:
        rows = json.loads(run(["-Action","exec","-Command","python3 "+shlex.quote(remote+"/oracle_probe.py")]))
        orders = json.loads((base/"bindings.json").read_text(encoding="utf-8"))["orders"]
        artifacts = {s["key"]:s["artifact"] for s in orders}
        for row in rows:
            rel = row.pop("artifact",None)
            if not rel:
                continue
            if rel != artifacts[row["key"]] or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+\.md",rel):
                raise ValueError("Unexpected Oracle artifact")
            dest = base / rel
            dest.parent.mkdir(parents=True,exist_ok=True)
            before=next((r for r in old if r["key"]==row["key"]),{})
            if not dest.exists() or before.get("artifactModified")!=row["artifactModified"]:
                tmp=dest.with_suffix(".part")
                run(["-Action","download","-RemotePath",remote+"/"+rel,"-LocalPath",str(tmp)])
                if not tmp.stat().st_size:
                    raise ValueError("Empty Oracle review result")
                tmp.replace(dest)
            row["resultPath"] = str(dest)
        tmp=records.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding="utf-8")
        tmp.replace(records)
        return rows
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print("Oracle status: "+str(error),file=sys.stderr)
        return [dict(r, trackingUnavailable=True) for r in old]
