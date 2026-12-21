"""Bind local Toolkit clients to one ledger and a primary YonCode workspace."""
import argparse
import json
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from bridge import Store
from workspace_tool import binding_path


def bind(config, db, workspace, launcher):
    workspace, launcher = workspace.resolve(strict=True), launcher.resolve(strict=True)
    if not workspace.is_dir() or not (launcher / "yoncode.py").is_file():
        raise ValueError("Expected an existing workspace and the Billion Context YonCode launcher")
    cfg = json.loads(config.read_text(encoding="utf-8-sig")) if config.exists() else {}
    db = db.resolve()
    if cfg and Path(cfg["db"]).resolve() != db:
        raise ValueError("Already bound to another ledger: " + cfg["db"])
    store = Store(db)
    if cfg:
        if Path(cfg["workspace"]).resolve() != workspace:
            raise ValueError("Keep the installed primary workspace; clients select other workspaces on each call.")
        queue = store.get_task(cfg["queue"])
    else:
        queue = store.create_task(f"{workspace.name} delivery queue · {workspace}",
                                  "Deliver authorized assignments through YonCode; verify their evidence separately.")
    # Read again after opening the ledger. Merge only settings owned by this
    # binding, leaving changes made to a publisher, plan or other service intact.
    snapshot = config.read_bytes() if config.exists() else None
    saved = json.loads(snapshot.decode("utf-8-sig")) if snapshot is not None else {}
    if any(saved.get(k) != cfg.get(k) for k in ("db", "workspace", "queue")):
        raise ValueError("Primary binding changed during setup. Read the new binding before configuring it.")
    # The per-item permit registry was retired in the execution-policy
    # migration. New dispatch never consults it; do not retain it on rebind.
    saved.pop("operator_one_shot_permits", None)
    saved.update(db=str(db), queue=queue["id"], workspace=str(workspace), launcher=str(launcher), python=sys.executable)
    saved.setdefault("workspace_defaults", {}).setdefault(str(workspace), queue["project_tag"])
    if saved.get("publisher"):
        saved.setdefault("board_project_tag", queue["project_tag"])
    if snapshot is not None and saved == json.loads(snapshot.decode("utf-8-sig")):
        return queue
    config.parent.mkdir(exist_ok=True,parents=True)
    with NamedTemporaryFile(dir=config.parent,mode="w",encoding="utf-8",delete=False) as f:
        tmp = Path(f.name)
        json.dump(saved,f,indent=2,ensure_ascii=False)
    try:
        if (config.read_bytes() if config.exists() else None) != snapshot:
            raise ValueError("Settings changed during setup. Run configure again to merge the latest settings.")
        tmp.replace(config)
    finally:
        tmp.unlink(missing_ok=True)
    return queue


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path, help="Native Toolkit database")
    parser.add_argument("workspace", type=Path, help="Primary YonCode workspace")
    parser.add_argument("launcher", type=Path, help="Billion Context contrib/yoncode directory")
    args = parser.parse_args()
    try:
        queue = bind(binding_path(), args.db, args.workspace,args.launcher)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"{args.workspace.resolve()}: {queue['id']} · {args.db.resolve()}")


if __name__ == "__main__":
    main()
