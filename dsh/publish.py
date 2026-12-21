"""Publish only the member-board projection, by atomic rename over the configured SSH host."""
import json
from pathlib import Path
import re
import subprocess
import tempfile
import uuid


def publish(cfg, board):
    pub = cfg["publisher"]
    dest = pub["path"]
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+",dest):
        raise ValueError("Invalid member-board destination")
    tmp = dest + "." + uuid.uuid4().hex + ".tmp"
    base = ["pwsh.exe","-NoProfile","-File",pub["sshx"],"-Target",pub["host"]]
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)/"progress.json"
        path.write_text(json.dumps(board, ensure_ascii=False),encoding="utf-8")
        for args in (["-Action","upload","-LocalPath",str(path),"-RemotePath",tmp],
                     ["-Action","exec","-Command",f"chmod 600 {tmp} && mv -f -- {tmp} {dest}"]):
            result = subprocess.run(base+args,capture_output=True,timeout=45,creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode:
                raise OSError(result.stderr.decode(errors="replace").strip() or "SSH publication failed")
