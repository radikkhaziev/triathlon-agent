"""Names of the public exercise-workout pages, shared by the writer and the data deletion.

``mcp_server/tools/workout_cards.py`` writes ``static/workouts/<name>``. The name
has no user id, so two athletes can share one page.
"""

import hashlib
import re
from pathlib import Path

WORKOUT_PAGES_DIR = Path(__file__).resolve().parent.parent / "static" / "workouts"


def slugify(text: str) -> str:
    h = hashlib.md5(text.encode()).hexdigest()[:8]
    ascii_part = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:30]
    return f"{ascii_part}-{h}" if ascii_part else h


def workout_page_name(dt: str, name: str) -> str:
    return f"{dt}-{slugify(name)}.html"
