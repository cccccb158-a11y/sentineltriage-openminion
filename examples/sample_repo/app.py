"""Sample vulnerable microservice fixture used to verify SentinelTriage deterministically."""

import subprocess
import yaml

API_KEY = "sk-demo-hardcoded-secret-99812"


def run_report(user_filter: str) -> str:
    # TODO: remove shell=True before release
    out = subprocess.run(f"echo {user_filter}", shell=True, capture_output=True, text=True)
    return out.stdout


def load_config(raw: str):
    return yaml.load(raw)
