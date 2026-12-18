"""Read-only local evidence discovery for the existing evaluation Skill Agent."""
from __future__ import annotations

import os
import hashlib
import math
import json
import re
from collections import deque
from io import BytesIO
from pathlib import Path, PureWindowsPath

from .adapter_workspace import IGNORED_DIRECTORIES, recoverable_exploration
from .api_guide import read_api_guide


class EvaluationReferences:
    def __init__(self, input_directory: Path, *, page_characters: int = 12000):
        self.root = input_directory.resolve().parent
        self.input_directory = input_directory.resolve()
        self.page_characters = page_characters
        self.documents = {}
        self.events = []
        self.pdf_documents = {}
        self.pdf_regions = {}
        self.restored = {}
        self.searches = 0
        self.work_paths = set()

    def start_work(self):
        self.searches = 0
        self.work_paths = set()

    def _resolve(self, path):
        path = Path(path).expanduser()
        if not path.is_absolute():
            path = (self.input_directory / path) if (self.input_directory / path).is_file() else self.root / path
        return self._path(path)

    def _artifact(self, path):
        if path.is_relative_to(self.input_directory):
            return False
        if re.search(r"\.operation(?:-\d+)?\.md$|\.events(?:-\d+)?\.jsonl$", path.name):
            return True
        if path.suffix.lower() == ".json" and path.stat().st_size <= 20 * 1024 * 1024:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return isinstance(data, dict) and (data.get("kind") in {
                    "directory_comparison", "situation_evaluation", "directory_comparison_report"}
                    or "contract_version" in data.get("data", {}) and "configuration" in data.get("data", {}))
            except (OSError, ValueError, TypeError):
                pass
        return False

    def _path(self, path: str | Path) -> Path:
        target = Path(path).expanduser().absolute()
        parts = target.relative_to(self.root).parts if target.is_relative_to(self.root) else target.parts
        if any(part.startswith((".", "~$")) or part in IGNORED_DIRECTORIES for part in parts):
            raise ValueError("hidden files and environment directories are not reference evidence")
        if any(parent.is_symlink() for parent in (target, *target.parents)):
            raise ValueError("symbolic links are not reference evidence")
        return target.resolve()

    @recoverable_exploration
    def find_reference(self, filename: str, directory: str = "") -> dict:
        """Find relevant filenames under directory (default: input's parent), without reading contents."""
        from .resource_limits import resource_limit
        self.searches += 1
        if self.searches > resource_limit("EVAL_REFERENCE_SEARCHES"):
            raise ValueError("reference search budget exhausted for this work item; use available evidence and mark unresolved claims insufficient_evidence")
        if not isinstance(filename, str) or not filename.strip() or "*" in filename:
            raise ValueError("provide a nonempty filename or filename fragment")
        filename = PureWindowsPath(filename).name if "\\" in filename else Path(filename).name
        root = self._path(directory or self.root)
        if not root.is_dir():
            raise ValueError(f"reference search directory does not exist: {root}")
        matches, scanned, incomplete, subdirectories = [], 0, False, []
        queue = deque([root])
        while queue:
            folder = queue.popleft()
            try:
                entries = sorted(folder.iterdir())
            except OSError:
                continue
            for candidate in entries:
                name = candidate.name
                if name.startswith((".", "~$")) or candidate.is_symlink():
                    continue
                if candidate.is_dir():
                    if name not in IGNORED_DIRECTORIES and not (name.endswith(".work") or ".work-" in name):
                        queue.append(candidate)
                        if folder == root and len(subdirectories) < 100:
                            subdirectories.append(str(candidate))
                    continue
                scanned += 1
                if scanned > 20000 or len(matches) >= 100:
                    incomplete = True
                    break
                if (filename.casefold() in name.casefold() and not name.startswith((".", "~$"))
                        and candidate.suffix.lower() in {".docx", ".pdf", ".md", ".txt", ".json"}
                        and not candidate.is_symlink() and not self._artifact(candidate)):
                    matches.append(str(candidate))
            if incomplete:
                break
        result = {"directory": str(root), "matches": matches, "incomplete": incomplete,
                  "subdirectories": subdirectories,
                  "searches_remaining": max(0, resource_limit("EVAL_REFERENCE_SEARCHES") - self.searches)}
        self.events.append({"tool": "find_reference", "filename": filename, **result})
        return result

    @recoverable_exploration
    def read_reference(self, path: str, start_block: int = 1) -> dict:
        """Read a local DOCX/PDF/MD/TXT/JSON reference by block; follow next_block until complete."""
        target = self._resolve(path)
        if self._artifact(target):
            raise ValueError("LLaDAR evaluation outputs are not independent reference evidence; read original sources instead")
        key = str(target)
        self.work_paths.add(key)
        self.events.append({"tool": "read_reference", "path": key, "start_block": start_block,
                            "status": "requested"})
        if key not in self.documents:
            from .directory_evaluation import MAX_DOCUMENT_BYTES
            from zipfile import ZipFile, BadZipFile

            if target.stat().st_size > MAX_DOCUMENT_BYTES:
                raise ValueError("reference exceeds 20 MiB")
            if target.suffix.lower() == ".docx":
                try:
                    with ZipFile(target) as archive:
                        if sum(info.file_size for info in archive.infolist()) > MAX_DOCUMENT_BYTES:
                            raise ValueError("expanded reference exceeds 20 MiB")
                except BadZipFile as error:
                    raise ValueError("reference is not a readable DOCX archive") from error
            guide = read_api_guide(target, include_structure=True)
            self.documents[key] = {"path": key, "sha256": guide.sha256, "format": guide.format,
                "blocks": [], "total_blocks": len(guide.blocks), "read_blocks": [], "_guide": guide}
        document = self.documents[key]
        page = document["_guide"].read(start_block=start_block, max_characters=self.page_characters)
        for block in page["blocks"]:
            if block["block"] not in document["read_blocks"]:
                document["blocks"].append({"location": block["location"], "text": block["text"]})
                document["read_blocks"].append(block["block"])
        self.events.append({"tool": "read_reference", "path": key, "start_block": start_block,
                            "next_block": page["next_block"], "status": "read"})
        return {"path": key, "sha256": document["sha256"], **page}

    def snapshots(self) -> list[dict]:
        return [{key: value for key, value in document.items() if key != "_guide"}
                for document in self.documents.values()] + list(self.pdf_regions.values()) + list(self.restored.values())

    def restore(self, documents: list[dict]) -> None:
        from .work_session import digest
        for document in documents:
            self.restored[digest(document)] = document

    def _pdf_page(self, path: str, page: int):
        import pdfplumber
        from .directory_evaluation import MAX_DOCUMENT_BYTES

        target = self._resolve(path)
        if target.suffix.lower() != ".pdf" or target.stat().st_size > MAX_DOCUMENT_BYTES:
            raise ValueError("provide a PDF of at most 20 MiB")
        key = str(target)
        self.work_paths.add(key)
        if key not in self.pdf_documents:
            raw = target.read_bytes()
            try:
                reader = pdfplumber.open(BytesIO(raw))
            except Exception as error:
                raise ValueError("PDF cannot be opened for region extraction") from error
            self.pdf_documents[key] = (reader, hashlib.sha256(raw).hexdigest())
        reader, digest = self.pdf_documents[key]
        if type(page) is not int or not 1 <= page <= len(reader.pages):
            raise ValueError("PDF page must be an existing 1-based page number")
        value = reader.pages[page - 1]
        if value.rotation or value.cropbox is not None and tuple(value.cropbox) != tuple(value.mediabox):
            raise ValueError("region extraction requires an unrotated, uncropped PDF page")
        spans = [{"x": word["x0"], "y": word["top"], "text": word["text"],
                  "box": [word["x0"], word["top"], word["x1"], word["bottom"]]}
                 for word in value.extract_words(keep_blank_chars=True, use_text_flow=True)]
        return key, digest, reader, value, spans

    @recoverable_exploration
    def inspect_pdf_page(self, path: str, page: int = 1, start_span: int = 0) -> dict:
        """Inspect page dimensions and positioned text; coordinates use points from top left."""
        key, digest, reader, value, spans = self._pdf_page(path, page)
        if type(start_span) is not int or not 0 <= start_span <= len(spans):
            raise ValueError("invalid span cursor")
        stop = min(len(spans), start_span + 80)
        self.events.append({"tool": "inspect_pdf_page", "path": key, "page": page, "start_span": start_span})
        return {"path": key, "sha256": digest, "page": page, "pages": len(reader.pages),
                "page_box": list(value.bbox), "coordinate_system": "points, top-left origin",
                "spans": spans[start_span:stop], "next_span": stop if stop < len(spans) else None}

    @recoverable_exploration
    def read_pdf_region(self, path: str, page: int, x_min: float, x_max: float | None = None) -> dict:
        """Read a vertical PDF region; omit x_max to include every continuation column to the page edge."""
        key, digest, reader, value, spans = self._pdf_page(path, page)
        right = float(value.bbox[2]) if x_max is None else x_max
        if (type(x_min) not in {int, float} or type(right) not in {int, float}
                or not math.isfinite(x_min) or not math.isfinite(right)
                or not float(value.bbox[0]) <= x_min < right <= float(value.bbox[2])):
            raise ValueError("PDF region bounds must be finite and inside the page")
        block = {"location": f"page:{page}/x:{x_min:g}:{right:g}",
                 "text": "\n".join(span["text"].strip() for span in spans
                    if x_min <= span["x"] < right and value.bbox[1] <= span["y"] < value.bbox[3])}
        region_key = (key, x_min, x_max)
        snapshot = self.pdf_regions.setdefault(region_key, {"path": key, "sha256": digest,
            "format": "pdf", "blocks": [], "read_blocks": [], "total_blocks": len(reader.pages)})
        if page not in snapshot["read_blocks"]:
            snapshot["blocks"].append(block)
            snapshot["read_blocks"].append(page)
        self.events.append({"tool": "read_pdf_region", "path": key, "page": page, "x_min": x_min, "x_max": right})
        return {"path": key, "sha256": digest, "page": page, "pages": len(reader.pages), "block": block}

    def tools(self) -> dict:
        return {"find_reference": self.find_reference, "read_reference": self.read_reference,
                "inspect_pdf_page": self.inspect_pdf_page, "read_pdf_region": self.read_pdf_region}
