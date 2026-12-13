"""敏感资料清单：普通文件/历史/记忆路径均不授予KP秘密访问权。"""

from __future__ import annotations

import hashlib
import json
import threading
import zipfile
from uuid import uuid4

from companion.skills.base import SkillError

_LOCK = threading.RLock()
_CACHE = {}
_HASHES = {}


def registry(data_dir):
    return data_dir / "run" / "trpg-protected.json"


def load(path):
    return _load_bundle(path)[0]


def _load_bundle(path):
    if not path.exists():
        return _EMPTY_DATA, _EMPTY_SETS
    stamp = path.stat().st_mtime_ns
    key = str(path)
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and cached[0] == stamp:
            return cached[1], cached[2]
        try:
            value = json.loads(path.read_text("utf-8"))
            if not all(isinstance(value.get(k), list) for k in ("paths", "hashes", "events")):
                raise ValueError("invalid registry")
        except (ValueError, OSError) as error:
            raise SkillError("跑团资料权限清单损坏，暂时拒绝读取以免误公开") from error
        sets = _build_sets(value)
        _CACHE[key] = (stamp, value, sets)
        return value, sets


def _build_sets(value: dict) -> dict[str, frozenset[str]]:
    events = frozenset(value.get("events") or ())
    fiction = frozenset(value.get("fiction") or ())
    return {
        "paths": frozenset(value.get("paths") or ()),
        "hashes": frozenset(value.get("hashes") or ()),
        "events": events,
        "tasks": frozenset(value.get("tasks") or ()),
        "fiction": fiction,
        "hidden_memory": events | fiction,
    }


_EMPTY_DATA = {"paths": [], "hashes": [], "events": []}
_EMPTY_SETS = _build_sets(_EMPTY_DATA)


def protect(path, sources=(), hashes=(), events=(), tasks=(), fiction=()):
    with _LOCK:
        data = dict(load(path))
        data["paths"] = sorted(set(data["paths"]) | {str(p.resolve()).casefold() for p in sources})
        data["hashes"] = sorted(set(data["hashes"]) | set(hashes))
        data["events"] = sorted(set(data["events"]) | set(events))
        data["tasks"] = sorted(set(data.get("tasks", [])) | set(tasks))
        data["fiction"] = sorted(set(data.get("fiction", [])) | set(fiction))
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        temporary.replace(path)
        _CACHE.pop(str(path), None)


def check_payload(data, policy):
    _, sets = _load_bundle(policy)
    if sets["hashes"] and hashlib.sha256(data).hexdigest() in sets["hashes"]:
        raise SkillError("这是KP受保护资料，请使用本团有权限的资料接口")


def check_path(path, policy):
    _, sets = _load_bundle(policy)
    resolved = path.resolve()
    if str(resolved).casefold() in sets["paths"]:
        raise SkillError("这是KP受保护资料，普通文件工具不能读或发")
    if not sets["hashes"] or not resolved.is_file():
        return
    stat = resolved.stat()
    key = str(resolved), stat.st_mtime_ns, stat.st_size
    with _LOCK:
        digest = _HASHES.get(key)
    if digest is None:
        with resolved.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        with _LOCK:
            if len(_HASHES) > 2048:
                _HASHES.clear()
            _HASHES[key] = digest
    if digest in sets["hashes"]:
        raise SkillError("这个副本属于KP受保护资料，不能通过改名或别的聊天读取")
    if resolved.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(resolved) as archive:
                entries = archive.infolist()
                if len(entries) > 500 or sum(x.file_size for x in entries) > 50 * 1024 * 1024:
                    raise SkillError("压缩包过大，不能确认是否包含KP资料")
                for entry in entries:
                    if not entry.is_dir():
                        check_payload(archive.read(entry), policy)
        except (zipfile.BadZipFile, RuntimeError) as error:
            raise SkillError("无法确认压缩包资料权限，请解开后逐文件读取") from error


def public_event(event, policy):
    if event.meta.get("visibility") in {"kp", "private", "character"} or event.meta.get(
        "trpg_secret"
    ):
        return False
    _, sets = _load_bundle(policy)
    return event.id not in sets["events"]


def public_memory(memory, policy):
    _, sets = _load_bundle(policy)
    hidden = sets["hidden_memory"]
    if not hidden:
        return True
    return not any(eid in hidden for eid in getattr(memory, "event_ids", ()))


def is_fiction(event, policy):
    if event.meta.get("fiction"):
        return True
    _, sets = _load_bundle(policy)
    return event.id in sets["fiction"]
