"""Stop the lane and put config.toml back on the direct relay.

Use after a failed experiment or before reinstalling: it stops the scheduled
task, kills the guard, bili and forwarder processes, and unwraps base_url.
"""

import importlib.util
import os
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def ps(command):
    return subprocess.run(
        ["powershell", "-NoProfile", "-Command", command], capture_output=True, text=True
    ).stdout.strip()


def main():
    ps("Stop-ScheduledTask -TaskName YonBuddyBillionContext -ErrorAction SilentlyContinue")
    ps(
        "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' OR Name='python.exe'\" | "
        "Where-Object { $_.CommandLine -like '*guard.py*' -or $_.CommandLine -like '*shim.py*' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    ps(
        "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
        "Where-Object { $_.CommandLine -like '*billion-context*' -and $_.CommandLine -like '*18790*' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    time.sleep(2)

    spec = importlib.util.spec_from_file_location("guard", os.path.join(HERE, "guard.py"))
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    guard.load_relay()
    text = guard.read_config()
    current = guard.parse_base_url(text)
    if current.startswith(guard.BILI_PREFIX):
        updated, _ = guard.rewrite(text, guard._relay_url)
        print("unwrapped:", guard.write_atomic(updated))
    print("base_url:", guard.parse_base_url(guard.read_config()))
    print("18790 open:", guard.port_open(guard.BILI_PORT), "18791 open:", guard.port_open(guard.SHIM_PORT))


if __name__ == "__main__":
    main()
