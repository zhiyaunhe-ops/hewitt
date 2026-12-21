"""Shared configuration selection for the evaluator CLI and Dashboard."""
import json
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_ENV = 'YONCLAW_EVALUATION_CONFIG'


def path_value(value, base=BASE):
    path = Path(os.path.expandvars(os.path.expanduser(str(value))))
    return (Path(base) / path).resolve() if not path.is_absolute() else path.resolve()


def load_config(config_path=None, *, default_root=BASE, optional_default=False):
    """Explicit path > host environment > package default; never mask an override error.

    A relative selected filename is relative to the caller's working directory.
    Paths inside the JSON retain the CLI's config-directory-relative semantics.
    Only an absent, unselected default may represent an optional missing component.
    """
    selected = config_path if config_path is not None else os.environ.get(CONFIG_ENV)
    overridden = config_path is not None or CONFIG_ENV in os.environ
    if overridden:
        if selected is None or not str(selected).strip():
            raise ValueError('Evaluation configuration path must not be empty')
        path = path_value(selected, Path.cwd())
    else:
        path = (Path(default_root) / 'config.json').resolve()
    try:
        config = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        if not optional_default or overridden:
            raise
        config = {}
    if not isinstance(config, dict):
        raise ValueError(f'Evaluation configuration must be a JSON object: {path}')
    config['_base'] = str(path.parent)
    return path, config


def output_dir(config):
    """Resolve reports beside the selected configuration, as the CLI always has."""
    return path_value(config.get('output_dir', 'data'), Path(config['_base']))
