"""Content-addressed, durable work units for evidence-based evaluation."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import os

from .work_session import atomic_json, current_session, digest, file_sha


def work_units(item: dict, max_characters: int):
    """Pack adjacent evidence blocks; no knowledge of file formats or test domains."""
    documents, size = [], 0
    for document in item["documents"]:
        for block in document["blocks"]:
            text = block["text"]
            for start in range(0, max(1, len(text)), max_characters):
                part = {**block, "text": text[start:start + max_characters],
                        "start_char": start, "end_char": min(len(text), start + max_characters)}
                if not part["text"].strip():
                    continue
                if size and size + len(part["text"]) > max_characters:
                    yield {**item, "documents": documents}
                    documents, size = [], 0
                if not documents or documents[-1]["path"] != document["path"]:
                    documents.append({**document, "blocks": []})
                documents[-1]["blocks"].append(part)
                size += len(part["text"])
    if documents:
        yield {**item, "documents": documents}


def method_dimensions(method: dict, dimensions: list[dict] | None = None):
    """Keep standards stable across runs while item counts and rank points change."""
    import json
    root = Path(os.environ.get("LLADAR_EVAL_CACHE_DIR", Path.cwd() / ".lladar" / "eval-cache"))
    path = root / "methods" / f"{digest(method)}.json"
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        if entry["sha256"] != digest(entry["dimensions"]):
            raise ValueError("cached evaluation method integrity check failed")
        saved = entry["dimensions"]
    except FileNotFoundError:
        saved = None
    if dimensions is not None:
        canonical = [{"id": d["id"], "description": d["description"],
                      "verify_claims": d.get("verify_claims", False)} for d in dimensions]
        if saved is not None and canonical != saved:
            raise ValueError("reuse the frozen_dimensions for this unchanged evaluation method")
        if saved is None:
            atomic_json(path, {"dimensions": canonical, "sha256": digest(canonical)})
        return canonical
    return saved


def cached_plan(method: dict, items: list[dict], plan: dict | None = None):
    """Reuse a frozen scope only for exactly the same method and input files."""
    import json
    root = Path(os.environ.get("LLADAR_EVAL_CACHE_DIR", Path.cwd() / ".lladar" / "eval-cache"))
    identity = digest({"method": method, "inputs": [{"id": item["id"], "name": item["name"],
        "files": [{"path": doc["path"], "sha256": doc["sha256"]} for doc in item["documents"]]} for item in items]})
    path = root / "plans" / f"{identity}.json"
    if plan is not None:
        atomic_json(path, {"plan": plan, "sha256": digest(plan)})
        return plan
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value["plan"] if value["sha256"] == digest(value["plan"]) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


class EvaluationWork:
    """Reuse only independently validated work with unchanged method and sources."""
    def __init__(self, method: dict, references, progress):
        self.method, self.references, self.progress = method, references, progress
        self.session = current_session()
        self.root = Path(os.environ.get("LLADAR_EVAL_CACHE_DIR", Path.cwd() / ".lladar" / "eval-cache"))
        self.records = []

    def key(self, unit: dict) -> str:
        candidate = deepcopy({key: value for key, value in unit.items() if key != "id"})
        for document in candidate["documents"]:
            if "selection" in document:
                document["selection"].pop("item_id", None)
        return digest({"contract": 1, "method": self.method,
                       "item": candidate})

    def _valid(self, entry):
        if not isinstance(entry, dict) or set(entry) != {"identity", "value", "references", "sha256"}:
            return False
        if entry["sha256"] != digest({key: value for key, value in entry.items() if key != "sha256"}):
            return False
        try:
            return all(file_sha(ref["path"]) == ref["sha256"] for ref in entry["references"])
        except (OSError, KeyError, TypeError):
            return False

    def get(self, unit, validate):
        import json
        key = self.key(unit)
        path = self.root / f"{key}.json"
        entry = self.session.get_item("evaluation_work", key) if self.session else None
        try:
            if entry is None:
                entry = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(entry, dict) or entry.get("identity") != key or not self._valid(entry):
                return None
            self.references.restore(entry["references"])
            value = validate(deepcopy(entry["value"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        self.records.append(self.record(unit, value, cached=True))
        self.progress.emit("CACHE", f"work={key[:12]} item={unit['name']} accepted")
        return value

    def save(self, unit, value):
        key = self.key(unit)
        used_paths = self.references.work_paths | {
            citation["file"] for finding in value["findings"] for citation in finding["evidence"]}
        entry = {"identity": key, "value": value, "references": [
            ref for ref in self.references.snapshots() if ref["path"] in used_paths]}
        entry["sha256"] = digest(entry)
        # Checkpoint first: a later model/transport failure must not erase work.
        if self.session:
            self.session.put_item("evaluation_work", key, entry)
        atomic_json(self.root / f"{key}.json", entry)
        self.records.append(self.record(unit, value, cached=False))
        self.progress.emit("SAVE", f"work={key[:12]} item={unit['name']} accepted")

    def record(self, unit, value, *, cached):
        return {"work_id": self.key(unit), "item_id": unit["id"], "cached": cached,
                "findings": len(value["findings"]), "evidence_scope": [{"file": doc["path"],
                    **{key: block[key] for key in ("location", "start_char", "end_char")}}
                    for doc in unit["documents"] for block in doc["blocks"]]}
