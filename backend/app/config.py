import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CATALOG = json.loads(
    Path(__file__).with_name("catalog.json").read_text(encoding="utf-8")
)
DATABASE = Path(os.environ.get("EQUIPMENT_DB", ROOT / "data/equipment/manuals.sqlite"))
QA_LOG = Path(
    os.environ.get("EQUIPMENT_QA_LOG", ROOT / "data/equipment/qa_log.jsonl")
)


def deepseek_key():
    """Read this one setting only. An empty process value disables the provider."""
    if "DEEPSEEK_API_KEY" in os.environ:
        return os.environ["DEEPSEEK_API_KEY"].strip()
    try:
        with (ROOT / ".env").open(encoding="utf-8") as env:
            for line in env:
                name, _, value = line.partition("=")
                if name.strip() == "DEEPSEEK_API_KEY":
                    return value.strip().strip("'\"")
    except OSError:
        pass
    return ""
