"""Collect UI changes from the checkout that serves the SAMPLE PM portal."""

from collections.abc import Callable
from pathlib import Path
import os
import subprocess


PM_REPO = Path('/home/ubuntu/src/Superagent4PM')
PM_PORTAL = os.getenv('HEWITT_PM_PORTAL', 'https://pm.example.invalid').rstrip('/')
UI_PATHS = (
    'backend/index.html',
    'dist/index.html',
    'dist/agents.html',
    ':(glob)dist/client/*.mjs',
    ':(glob)dist/client/*.css',
    ':(glob)dist/reports/sample-expense/*.html',
    ':(exclude)dist/client/workspace_model.mjs',
    ':(exclude)dist/client/workspace_v2.mjs',
    ':(exclude)dist/client/workspace_v2.css',
)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ['git', '-C', str(repo), *args], capture_output=True, encoding='utf-8', errors='replace'
    )
    if result.returncode:
        raise RuntimeError(f'PM portal Git {args[0]} failed ({result.returncode})')
    return result.stdout


def collect_pm_ui_results(
    state_dir: Path, enqueue: Callable[[str, str], None], *, repo: Path = PM_REPO
) -> None:
    if not repo.is_dir():
        return

    head = git(repo, 'rev-parse', '--verify', 'HEAD').strip()
    cursor = state_dir / 'pm-ui-head'
    try:
        previous = cursor.read_text(encoding='ascii').strip()
    except FileNotFoundError:
        previous = ''
    if head == previous:
        return

    if previous:
        changed = git(repo, 'diff', '--name-only', '-z', previous, head, '--', *UI_PATHS).split('\0')
        changed = [path for path in changed if path]
        if changed:
            # The service reads these assets directly. Wait if they are still being updated.
            if git(repo, 'diff', '--name-only', head, '--', *UI_PATHS):
                return
            history = git(repo, 'log', '--first-parent', '--reverse', '--format=%h%x09%s',
                          f'{previous}..{head}', '--', *UI_PATHS).splitlines()
            lines = ['SAMPLE 项目工作台界面已更新']
            for entry in history[-8:]:
                revision, _, subject = entry.partition('\t')
                lines.append(f'• {subject[:200]}（{revision}）')
            if len(history) > 8:
                lines.append(f'另有 {len(history) - 8} 个界面提交。')
            if not history:
                lines.append(f'• 界面版本切换至 {head[:8]}')
            if any(path.startswith('dist/') and not path.startswith('dist/reports/') for path in changed):
                lines.append(f'项目工作台 {PM_PORTAL}/')
            if 'backend/index.html' in changed:
                lines.append(f'Superagent 后台 {PM_PORTAL}/backend/')
            if any(path.startswith('dist/reports/') for path in changed):
                lines.append(f'费用与付款 {PM_PORTAL}/expense-entry')
            enqueue(f'pm-ui:{head}', '\n'.join(lines))

    state_dir.mkdir(parents=True, exist_ok=True)
    temporary = cursor.with_suffix('.tmp')
    temporary.write_text(head + '\n', encoding='ascii')
    temporary.replace(cursor)
