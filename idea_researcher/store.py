"""조사 하나를 폴더 하나에 저장한다: research.json(상태와 단계별 결과) + pages/(열어 본 본문)."""
import json
import os
import re
import secrets
import threading
from datetime import datetime
from pathlib import Path

from .ai import LEGACY

ROOT = Path(os.environ.get("IDEA_RESEARCHER_DATA") or Path(__file__).resolve().parent.parent / "data")

# 레벨 5 deep의 기본 사용량 상한(토큰). 실제 deep 조사 1건(5회차 28방향)이 5,103,477 토큰을 썼다.
# 호출마다 40% 더 쓰는 조사까지 도중에 멈추지 않고 끝나는 크기로 정했다. 레벨별 상한은 pipeline.LEVELS에 있다.
DEFAULT_BUDGET = 8_000_000


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def create(idea, mode, budget, settings=None, level=None):
    rid = datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    state = {"id": rid, "settings": dict(settings or LEGACY), "idea": idea, "mode": mode,
             "level": (level or 3) if mode == "deep" else None, "budget": budget, "created": now(), "updated": now(),
             "status": "understanding", "phase": "intent", "stop": None, "intent": None, "questions": [], "answers": [],
             "usage": {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}, "calls": 0, "costs": {}, "stages": {},
             "steps": {}, "pages": {}, "log": []}
    save(state)
    return state


def save(state):
    state["updated"] = now()
    _write(ROOT / state["id"] / "research.json", state)


def _migrate(data):
    """이전 버전에서 저장된 조사에 새 필드가 빠져 있어도 기존 자료를 건드리지 않고 채운다."""
    settings = data.get("settings")
    if not isinstance(settings, dict) or settings.keys() != LEGACY.keys() or not all(isinstance(v, str) for v in settings.values()):
        data["settings"] = LEGACY.copy()
    data.setdefault("budget", DEFAULT_BUDGET)
    # 레벨이 생기기 전의 deep은 지금의 레벨 5와 같은 깊이였다.
    if data.get("mode") == "deep":
        if data.get("level") not in (1, 2, 3, 4, 5):
            data["level"] = 5
    else:
        data["level"] = None
    data.setdefault("phase", "research" if data.get("status") == "done" else "intent")
    data.setdefault("stop", None)
    data.setdefault("intent", None)
    data.setdefault("questions", [])
    data.setdefault("answers", [])
    usage = data.setdefault("usage", {})
    for k in ("input", "output", "cache_write", "cache_read"):
        usage.setdefault(k, 0)
    data.setdefault("calls", 0)
    data.setdefault("costs", {})
    data.setdefault("steps", {})
    data.setdefault("pages", {})
    data.setdefault("log", [])
    return data


def load(rid):
    if not re.fullmatch(r"[\w-]+", rid):
        return None
    try:
        with open(ROOT / rid / "research.json", encoding="utf-8") as f:
            data = json.load(f)
        return _migrate(data) if isinstance(data, dict) and "id" in data and "created" in data else None
    except (FileNotFoundError, ValueError):
        return None


def all_states():
    if not ROOT.is_dir():
        return []
    found = (load(p.name) for p in ROOT.iterdir() if p.is_dir())
    return sorted((s for s in found if s), key=lambda s: s["created"], reverse=True)


def _lock(rid):
    return ROOT / rid / ".lock"


def _started(pid):
    """프로세스 시작 시각(리눅스 /proc). 같은 번호가 다른 프로세스에 다시 쓰였는지 가리는 데 쓴다. 모르면 빈 문자열."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""


def _alive(pid, started=""):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    # WSL을 다시 켜면 번호가 다시 쓰인다: 잠금을 건 프로세스와 시작 시각이 다르면 이미 끝난 것이다
    return not started or not _started(pid) or _started(pid) == started


def _holder(rid):
    try:
        pid, _, started = _lock(rid).read_text().strip().partition(" ")
        return int(pid), started
    except (OSError, ValueError):
        return None, ""


def locked_elsewhere(rid):
    """다른 프로세스(화면 서버나 명령 한 줄 실행)가 이 조사를 진행 중이면 True."""
    pid, started = _holder(rid)
    return pid is not None and pid != os.getpid() and _alive(pid, started)


def claim(rid):
    """이 프로세스가 조사를 맡는다. 다른 살아 있는 프로세스가 맡고 있으면 False."""
    if locked_elsewhere(rid):
        return False
    path = _lock(rid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{os.getpid()} {_started(os.getpid())}".strip())
    return True


def release(rid):
    if _holder(rid)[0] == os.getpid():
        try:
            _lock(rid).unlink()
        except OSError:
            pass


def save_page(rid, page):
    _write(ROOT / rid / "pages" / f"{page['id']}.json", page)


def load_page(rid, page_id):
    with open(ROOT / rid / "pages" / f"{page_id}.json", encoding="utf-8") as f:
        return json.load(f)
