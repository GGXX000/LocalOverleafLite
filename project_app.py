#!/usr/bin/env python3
"""LocalOverleaf Lite: a small, persistent, localhost-only LaTeX workspace.

The implementation intentionally uses Python's standard library only.  A
project is a directory containing its source files; compilation happens in an
isolated build directory so generated files never pollute the editor tree.
"""

from __future__ import annotations

import io
import gzip
import html
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, unquote, urlparse


APP_ROOT = Path(__file__).resolve().parent
WEB_ROOT = APP_ROOT / "web"
DATA_ROOT = APP_ROOT / "data"
PROJECTS_ROOT = DATA_ROOT / "projects"
LEGACY_JOBS_ROOT = DATA_ROOT / "jobs"
PROJECTS_ROOT.mkdir(parents=True, exist_ok=True)

HOST = "127.0.0.1"
PORT = int(os.environ.get("LOCAL_OVERLEAF_PORT", "8765"))
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
MAX_UNZIPPED_BYTES = 400 * 1024 * 1024
MAX_ZIP_FILES = 4000
COMPILE_TIMEOUT_SECONDS = int(os.environ.get("LOCAL_OVERLEAF_TIMEOUT", "240"))
KEEP_RECENT_BUILDS = 3
SERVER_INSTANCE_ID = uuid.uuid4().hex
TEXT_EXTENSIONS = {
    ".tex", ".bib", ".sty", ".cls", ".bst", ".txt", ".md", ".json",
    ".yaml", ".yml", ".csv", ".cfg", ".def", ".ist", ".bbx", ".cbx",
    ".xml", ".html", ".css", ".js", ".log", ".R", ".py", ".sh",
}
PROJECT_LOCK = threading.RLock()
COMPILE_LOCKS = {}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def engine_inventory():
    names = ["latexmk", "tectonic", "pdflatex", "xelatex", "lualatex", "bibtex", "biber"]
    return {name: shutil.which(name) for name in names}


def choose_engine():
    found = engine_inventory()
    for name in ("latexmk", "tectonic", "pdflatex", "xelatex", "lualatex"):
        if found[name]:
            return name, found[name]
    return None, None


def pdf_info(path):
    """Return PDF page count and page dimensions when Poppler is available."""
    pdfinfo = shutil.which("pdfinfo")
    if not pdfinfo:
        return {"pages": None, "width_points": None, "height_points": None}
    try:
        completed = subprocess.run(
            [pdfinfo, str(path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"pages": None, "width_points": None, "height_points": None}
    pages = re.search(r"^Pages:\s*(\d+)\s*$", completed.stdout, re.MULTILINE)
    dimensions = re.search(r"^Page size:\s*([\d.]+)\s+x\s+([\d.]+)\s+pts", completed.stdout, re.MULTILINE)
    return {
        "pages": int(pages.group(1)) if pages else None,
        "width_points": float(dimensions.group(1)) if dimensions else None,
        "height_points": float(dimensions.group(2)) if dimensions else None,
    }


def pdf_page_count(path):
    """Return the PDF page count when Poppler's ``pdfinfo`` is available."""
    return pdf_info(path)["pages"]


def safe_relative_path(raw_name):
    """Return a safe relative POSIX path, rejecting traversal and absolutes."""
    if not isinstance(raw_name, str):
        raise ValueError("Path must be a string")
    cleaned = raw_name.replace("\\", "/").strip()
    parts = [part for part in PurePosixPath(cleaned).parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError("Unsafe project path")
    if parts[0].endswith(":") or cleaned.startswith("/"):
        raise ValueError("Absolute project path is not allowed")
    return Path(*parts)


def ensure_inside(path, root):
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("Path escapes project directory") from exc


def project_id_is_valid(project_id):
    return bool(re.fullmatch(r"[0-9a-f]{8,64}", project_id or ""))


def project_dir(project_id):
    if not project_id_is_valid(project_id):
        raise ValueError("Invalid project id")
    directory = PROJECTS_ROOT / project_id
    ensure_inside(directory, PROJECTS_ROOT)
    return directory


def project_files_dir(project_id):
    metadata = get_project(project_id)
    if metadata.get("storage") == "linked":
        source_dir = Path(str(metadata.get("source_dir", ""))).expanduser()
        if not source_dir.is_absolute():
            raise ValueError("Linked project source_dir must be absolute")
        return source_dir.resolve()
    directory = project_dir(project_id) / "files"
    ensure_inside(directory, project_dir(project_id))
    return directory


def project_meta_path(project_id):
    return project_dir(project_id) / "project.json"


def get_project(project_id):
    metadata_path = project_meta_path(project_id)
    if not metadata_path.exists():
        raise FileNotFoundError("Project not found")
    return read_json(metadata_path)


def save_project(metadata):
    metadata["updated_at"] = now_iso()
    write_json(project_meta_path(metadata["id"]), metadata)


def project_summary(metadata):
    result = dict(metadata)
    files_root = project_files_dir(metadata["id"])
    result["file_count"] = sum(1 for path in files_root.rglob("*") if path.is_file()) if files_root.exists() else 0
    result["storage"] = "linked" if metadata.get("storage") == "linked" else "managed"
    result.pop("settings", None)
    return result


def all_project_summaries():
    projects = []
    for directory in PROJECTS_ROOT.iterdir():
        if not directory.is_dir() or not project_id_is_valid(directory.name):
            continue
        metadata_path = directory / "project.json"
        if not metadata_path.exists():
            continue
        try:
            projects.append(project_summary(read_json(metadata_path)))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
    return sorted(projects, key=lambda item: item.get("updated_at", ""), reverse=True)


def list_files(project_id):
    root = project_files_dir(project_id)
    metadata = get_project(project_id)
    if not root.exists():
        if metadata.get("storage") == "linked":
            return []
        root.mkdir(parents=True, exist_ok=True)
    items = []
    for path in sorted(root.rglob("*"), key=lambda item: (not item.is_dir(), str(item).lower())):
        if path.name == ".DS_Store":
            continue
        relative = path.relative_to(root).as_posix()
        item = {
            "path": relative,
            "name": path.name,
            "type": "folder" if path.is_dir() else "file",
        }
        if path.is_file():
            item["size"] = path.stat().st_size
            item["editable"] = path.suffix in TEXT_EXTENSIONS or path.suffix == ""
        items.append(item)
    return items


def find_tex_files(project_id):
    root = project_files_dir(project_id)
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*.tex") if path.is_file())


def select_default_main(tex_files):
    if not tex_files:
        return None
    for preferred in ("main.tex", "paper.tex", "manuscript.tex"):
        if preferred in tex_files:
            return preferred
    root_tex = [name for name in tex_files if "/" not in name]
    return root_tex[0] if root_tex else tex_files[0]


def update_main_if_needed(metadata):
    tex_files = find_tex_files(metadata["id"])
    current = metadata.get("main")
    if current not in tex_files:
        metadata["main"] = select_default_main(tex_files)
        save_project(metadata)
    return tex_files


def create_project(name="Untitled project"):
    project_id = uuid.uuid4().hex[:16]
    directory = project_dir(project_id)
    (directory / "files").mkdir(parents=True, exist_ok=True)
    metadata = {
        "id": project_id,
        "name": (str(name).strip() or "Untitled project")[:160],
        "main": None,
        "settings": {"engine": "auto"},
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "last_compile": None,
        "last_successful_compile": None,
    }
    write_json(directory / "project.json", metadata)
    return metadata


def create_linked_project(source_dir, name=None):
    """Create only a metadata record that points at an existing local folder."""
    if not isinstance(source_dir, str) or not source_dir.strip():
        raise ValueError("Please provide an absolute local project folder")
    source = Path(source_dir).expanduser()
    if not source.is_absolute():
        raise ValueError("Local project folder must be an absolute path")
    source = source.resolve()
    if not source.exists() or not source.is_dir():
        raise FileNotFoundError("Local project folder does not exist: %s" % source)

    for summary in all_project_summaries():
        if summary.get("storage") != "linked":
            continue
        try:
            existing = get_project(summary["id"])
            if Path(existing.get("source_dir", "")).expanduser().resolve() == source:
                return existing
        except (OSError, ValueError):
            continue

    metadata = create_project(name or source.name or "Linked project")
    managed_files = project_dir(metadata["id"]) / "files"
    shutil.rmtree(managed_files, ignore_errors=True)
    metadata["storage"] = "linked"
    metadata["source_dir"] = str(source)
    save_project(metadata)
    update_main_if_needed(metadata)
    return get_project(metadata["id"])


def choose_local_project_folder():
    """Open macOS's native folder picker and return the selected path.

    The web app is deliberately bound to localhost, so the picker is invoked
    only from a request made to this local application. ``None`` represents a
    user-cancelled dialog and is not an error.
    """
    if sys.platform != "darwin" or not shutil.which("osascript"):
        raise RuntimeError("当前系统无法打开原生文件夹选择器，请手动输入绝对路径。")

    script = '''try
POSIX path of (choose folder with prompt "选择要打开的 LaTeX 项目文件夹")
on error number -128
return "__LOCAL_OVERLEAF_CANCELLED__"
end try'''
    completed = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "未知错误").strip()
        raise RuntimeError("无法打开系统文件夹选择器：%s" % detail)

    selected = completed.stdout.strip()
    if selected == "__LOCAL_OVERLEAF_CANCELLED__":
        return None
    folder = Path(selected).expanduser().resolve()
    if not folder.is_dir():
        raise FileNotFoundError("所选路径不是文件夹：%s" % folder)
    return folder


def normalize_project_root(project_dir_path):
    entries = [entry for entry in project_dir_path.iterdir() if entry.name != ".DS_Store"]
    if len(entries) == 1 and entries[0].is_dir():
        nested = entries[0]
        if list(nested.rglob("*.tex")):
            return nested
    return project_dir_path


def extract_zip_safely(zip_file, destination):
    total_size = 0
    count = 0
    for member in zip_file.infolist():
        if member.is_dir():
            continue
        count += 1
        if count > MAX_ZIP_FILES:
            raise ValueError("ZIP contains too many files")
        if member.file_size > MAX_UNZIPPED_BYTES or total_size + member.file_size > MAX_UNZIPPED_BYTES:
            raise ValueError("ZIP uncompressed size exceeds the safety limit")
        relative = safe_relative_path(member.filename)
        target = destination / relative
        ensure_inside(target, destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        with zip_file.open(member, "r") as source, target.open("wb") as output:
            shutil.copyfileobj(source, output, length=1024 * 1024)
        total_size += member.file_size
    return count


def create_project_from_zip(zip_path, name=None):
    metadata = create_project(name or Path(zip_path).stem)
    destination = project_files_dir(metadata["id"])
    try:
        with tempfile.TemporaryDirectory(dir=str(DATA_ROOT), prefix="import-") as temporary:
            staging = Path(temporary) / "staging"
            staging.mkdir()
            with zipfile.ZipFile(zip_path) as archive:
                extract_zip_safely(archive, staging)
            source = normalize_project_root(staging)
            for child in source.iterdir():
                target = destination / child.name
                if child.is_dir():
                    shutil.copytree(child, target, dirs_exist_ok=True)
                else:
                    shutil.copy2(child, target)
        update_main_if_needed(metadata)
        return get_project(metadata["id"])
    except Exception:
        shutil.rmtree(project_dir(metadata["id"]), ignore_errors=True)
        raise


def migrate_legacy_jobs():
    if not LEGACY_JOBS_ROOT.exists():
        return
    existing = []
    for summary in all_project_summaries():
        try:
            existing.append((summary["id"], project_fingerprint(project_files_dir(summary["id"])), summary.get("legacy_job_id")))
        except Exception:
            continue
    for old_job in LEGACY_JOBS_ROOT.iterdir():
        if not old_job.is_dir() or not (old_job / "job.json").exists():
            continue
        try:
            old_meta = read_json(old_job / "job.json")
            old_project = old_job / old_meta.get("project_root", "project")
            if not old_project.exists():
                continue
            if any(item.get("legacy_job_id") == old_job.name for item in all_project_summaries()):
                continue
            fingerprint = project_fingerprint(old_project)
            matching = next((item for item in existing if item[1] == fingerprint and not item[2]), None)
            if matching:
                matched_metadata = get_project(matching[0])
                matched_metadata["legacy_job_id"] = old_job.name
                save_project(matched_metadata)
                existing[existing.index(matching)] = (matching[0], matching[1], old_job.name)
                continue
            metadata = create_project(old_meta.get("name") or "Imported project")
            destination = project_files_dir(metadata["id"])
            for child in old_project.iterdir():
                if child.name == ".localoverleaf-build":
                    continue
                target = destination / child.name
                if child.is_dir():
                    shutil.copytree(child, target, dirs_exist_ok=True)
                else:
                    shutil.copy2(child, target)
            metadata["legacy_job_id"] = old_job.name
            tex_files = find_tex_files(metadata["id"])
            metadata["main"] = old_meta.get("main") if old_meta.get("main") in tex_files else select_default_main(tex_files)
            save_project(metadata)
            existing.append((metadata["id"], project_fingerprint(destination), old_job.name))
        except Exception:
            continue


def repair_project_metadata():
    """Repair defaults for projects created by an older prototype or import."""
    for summary in all_project_summaries():
        try:
            metadata = get_project(summary["id"])
            tex_files = find_tex_files(metadata["id"])
            if tex_files and metadata.get("main") not in tex_files:
                metadata["main"] = select_default_main(tex_files)
                save_project(metadata)
        except Exception:
            continue


def project_fingerprint(root):
    """Stable lightweight fingerprint used only to identify legacy copies."""
    entries = []
    if not root.exists():
        return ()
    for path in sorted(root.rglob("*")):
        if path.is_file() and ".localoverleaf-build" not in path.parts and ".DS_Store" not in path.parts:
            entries.append((path.relative_to(root).as_posix(), path.stat().st_size))
    return tuple(entries)


def prepare_tectonic_compat(source_root):
    """Patch the IEEE EPS logo only in an isolated Tectonic source copy."""
    class_path = source_root / "ieeecolor.cls"
    if not class_path.exists():
        return False
    original = class_path.read_text(encoding="utf-8", errors="replace")
    patched = original
    for expression in (
        r"\includegraphics[scale=.65]{\logoname.eps}",
        r"\includegraphics[width=\logowidth]{\logoname.eps}",
    ):
        patched = patched.replace(expression, r"\rule{0pt}{0pt}")
    if patched == original:
        return False
    class_path.write_text(patched, encoding="utf-8")
    return True


def copy_project_to_build(project_id, build_source):
    source = project_files_dir(project_id)
    shutil.copytree(
        source,
        build_source,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(".localoverleaf-build", "builds", ".git", ".DS_Store"),
    )


def compile_project(project_id, compile_id, requested_main):
    """Compile one immutable snapshot and persist its result."""
    project_directory = project_dir(project_id)
    build_directory = project_directory / "builds" / compile_id
    source_directory = build_directory / "source"
    output_directory = build_directory / "output"
    log_path = build_directory / "log.txt"
    result_path = build_directory / "result.json"
    result = {
        "id": compile_id,
        "project_id": project_id,
        "status": "running",
        "main": requested_main,
        "engine": None,
        "started_at": now_iso(),
        "finished_at": None,
        "message": "",
    }
    write_json(result_path, result)
    log_parts = []
    try:
        metadata = get_project(project_id)
        main_name = requested_main or metadata.get("main") or select_default_main(find_tex_files(project_id))
        if not main_name:
            raise ValueError("No .tex main file was found")
        main_relative = safe_relative_path(main_name)
        if main_relative.suffix.lower() != ".tex":
            raise ValueError("Main file must be a .tex file")
        main_source_path = project_files_dir(project_id) / main_relative
        ensure_inside(main_source_path, project_files_dir(project_id))
        if not main_source_path.is_file():
            raise FileNotFoundError("Main TeX file not found: %s" % main_name)

        build_directory.mkdir(parents=True, exist_ok=True)
        source_directory.mkdir(parents=True, exist_ok=True)
        output_directory.mkdir(parents=True, exist_ok=True)
        copy_project_to_build(project_id, source_directory)

        chosen_name, chosen_path = choose_engine()
        result["engine"] = chosen_name
        if not chosen_path:
            raise RuntimeError("未检测到 LaTeX 编译器。请先安装 Tectonic、MacTeX 或 BasicTeX。")

        source_main = source_directory / main_relative
        output_pdf = output_directory / (main_relative.stem + ".pdf")
        env = os.environ.copy()
        path_entries = [str(source_directory), str(APP_ROOT)]
        env["BIBINPUTS"] = os.pathsep.join(path_entries + [env.get("BIBINPUTS", "")])
        env["TEXINPUTS"] = os.pathsep.join(path_entries + [env.get("TEXINPUTS", "")])
        env["BSTINPUTS"] = os.pathsep.join(path_entries + [env.get("BSTINPUTS", "")])
        started = time.time()

        def run_command(command, label):
            log_parts.append("\n$ " + " ".join(subprocess.list2cmdline([part]) for part in command) + "\n")
            result_process = subprocess.run(
                command,
                cwd=source_directory,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=COMPILE_TIMEOUT_SECONDS,
                check=False,
            )
            log_parts.append("[%s exit=%s]\n" % (label, result_process.returncode))
            log_parts.append(result_process.stdout or "")
            return result_process

        if chosen_name == "tectonic":
            patched = prepare_tectonic_compat(source_directory)
            if patched:
                log_parts.append("[compatibility] Disabled unsupported IEEE EPS logo in the isolated build copy.\n")
            command = [
                chosen_path, "--untrusted", "--keep-logs", "--synctex",
                "--outdir", str(output_directory), str(source_main),
            ]
            first = run_command(command, "tectonic")
            if first.returncode != 0:
                raise RuntimeError("Tectonic compilation failed")
        elif chosen_name == "latexmk":
            command = [
                chosen_path, "-pdf", "-interaction=nonstopmode", "-halt-on-error",
                "-file-line-error", "-outdir=%s" % output_directory, str(source_main),
            ]
            first = run_command(command, "latexmk")
            if first.returncode != 0:
                raise RuntimeError("latexmk compilation failed")
        else:
            if chosen_name in ("pdflatex", "xelatex", "lualatex"):
                if chosen_name == "pdflatex":
                    prepare_tectonic_compat(source_directory)
                latex_command = [chosen_path, "-interaction=nonstopmode", "-halt-on-error", "-file-line-error", "-output-directory", str(output_directory), str(source_main)]
                first = run_command(latex_command, chosen_name + " pass 1")
                aux_path = output_directory / (main_relative.stem + ".aux")
                aux_text = aux_path.read_text(encoding="utf-8", errors="replace") if aux_path.exists() else ""
                bib_engine = shutil.which("biber") if "biblatex" in aux_text else shutil.which("bibtex")
                if bib_engine and ("bibdata" in aux_text or "biblatex" in aux_text):
                    run_command([bib_engine, main_relative.stem], "bibliography")
                for index in (2, 3):
                    run_command(latex_command, chosen_name + " pass %s" % index)
                if first.returncode != 0:
                    raise RuntimeError(chosen_name + " compilation failed")

        if not output_pdf.exists():
            candidates = list(output_directory.glob("*.pdf"))
            if candidates:
                output_pdf = candidates[0]
            else:
                raise RuntimeError("编译命令结束，但没有生成 PDF。")
        result.update({
            "status": "success",
            "main": main_relative.as_posix(),
            "pdf": output_pdf.relative_to(build_directory).as_posix(),
            "message": "编译成功",
            "finished_at": now_iso(),
            "duration_seconds": round(time.time() - started, 2),
        })
        project_root = project_files_dir(project_id)
        project_pdf = project_root / main_relative.with_suffix(".pdf")
        ensure_inside(project_pdf, project_root)
        project_pdf.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(output_pdf, project_pdf)
        result["source_pdf"] = project_pdf.relative_to(project_root).as_posix()
        log_parts.append("[project output] PDF saved to %s\n" % project_pdf)
        log_parts.append("\n[success] PDF: %s\n" % output_pdf.name)
        metadata = get_project(project_id)
        metadata["last_compile"] = {"id": compile_id, "status": "success", "finished_at": result["finished_at"]}
        metadata["last_successful_compile"] = compile_id
        save_project(metadata)
    except subprocess.TimeoutExpired:
        result.update({"status": "failed", "message": "编译超时", "finished_at": now_iso()})
        log_parts.append("\n[error] Compilation timed out.\n")
    except Exception as exc:
        result.update({"status": "failed", "message": str(exc), "finished_at": now_iso()})
        log_parts.append("\n[error] %s\n" % exc)
    finally:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("".join(log_parts), encoding="utf-8", errors="replace")
        write_json(result_path, result)
        try:
            metadata = get_project(project_id)
            if result["status"] != "success":
                metadata["last_compile"] = {"id": compile_id, "status": "failed", "finished_at": result["finished_at"], "message": result["message"]}
                save_project(metadata)
        except Exception:
            pass
    return result


def prune_project_builds(project_id, protected_ids=()):
    """Remove old completed snapshots while preserving live preview records.

    Unknown, incomplete, or ambiguous entries are intentionally left alone.
    Callers must ensure no other process is compiling this project.
    """
    directory = project_dir(project_id)
    builds_root = directory / "builds"
    if directory.is_symlink() or builds_root.is_symlink():
        raise ValueError("Refusing to clean a symlinked project or builds directory")
    if not builds_root.is_dir():
        return {"removed": [], "errors": []}

    metadata = get_project(project_id)
    last_compile = metadata.get("last_compile") or {}
    protected = {metadata.get("last_successful_compile"), *protected_ids}
    if isinstance(last_compile, dict):
        protected.add(last_compile.get("id"))

    completed = []
    for build in builds_root.iterdir():
        if build.is_symlink() or not build.is_dir() or not project_id_is_valid(build.name):
            continue
        result_path = build / "result.json"
        if result_path.is_symlink():
            continue
        try:
            result = read_json(result_path)
            if not isinstance(result, dict):
                continue
            if result.get("id") != build.name or result.get("project_id") != project_id:
                continue
            if result.get("status") not in {"success", "failed"}:
                continue
            finished_at = result.get("finished_at")
            if not isinstance(finished_at, str):
                continue
            finished = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
            if finished.tzinfo is None or finished.utcoffset() is None:
                continue
            completed.append((finished.astimezone(timezone.utc), build))
        except (OSError, ValueError, OverflowError):
            continue

    completed.sort(key=lambda item: item[0], reverse=True)
    if len(completed) <= KEEP_RECENT_BUILDS:
        return {"removed": [], "errors": []}
    # Preserve ties at the cutoff: timestamps are only recorded to a second.
    cutoff = completed[KEEP_RECENT_BUILDS - 1][0]
    removed, errors = [], []
    for finished, build in completed:
        if finished >= cutoff or build.name in protected:
            continue
        try:
            ensure_inside(build, builds_root)
            shutil.rmtree(build)
            removed.append(build.name)
        except (OSError, ValueError) as exc:
            errors.append("%s: %s" % (build.name, exc))
    return {"removed": removed, "errors": errors}


def start_compile(project_id, requested_main):
    metadata = get_project(project_id)
    lock = COMPILE_LOCKS.setdefault(project_id, threading.Lock())
    if not lock.acquire(blocking=False):
        raise RuntimeError("该项目已有编译任务正在运行")
    compile_id = uuid.uuid4().hex[:16]
    build_directory = project_dir(project_id) / "builds" / compile_id
    build_directory.mkdir(parents=True, exist_ok=True)
    result = {
        "id": compile_id,
        "project_id": project_id,
        "status": "queued",
        "main": requested_main or metadata.get("main"),
        "engine": choose_engine()[0],
        "queued_at": now_iso(),
    }
    write_json(build_directory / "result.json", result)

    def worker():
        try:
            compile_project(project_id, compile_id, requested_main)
            try:
                # An open tab can still be displaying the previous successful
                # build while it receives the new compilation result.
                cleanup = prune_project_builds(project_id, (metadata.get("last_successful_compile"),))
                for error in cleanup["errors"]:
                    print("Could not clean old build:", error, file=sys.stderr)
            except Exception as exc:
                # Cleanup must never change a completed compile's result.
                print("Could not clean old builds:", exc, file=sys.stderr)
        finally:
            lock.release()

    threading.Thread(target=worker, name="compile-" + compile_id, daemon=True).start()
    return result


def delete_project(project_id):
    """Remove project metadata/builds; preserve a linked source directory."""
    metadata = get_project(project_id)
    directory = project_dir(project_id)
    lock = COMPILE_LOCKS.get(project_id)
    if lock is not None and lock.locked():
        raise RuntimeError("该项目正在编译，请等待编译完成后再删除")
    if not directory.exists():
        raise FileNotFoundError("Project not found")
    shutil.rmtree(directory)
    # Old prototype projects were migrated from data/jobs. Remove the
    # corresponding legacy source too, otherwise the next service startup
    # would migrate the deleted project back into the dashboard.
    legacy_job_id = metadata.get("legacy_job_id")
    if isinstance(legacy_job_id, str) and re.fullmatch(r"[0-9a-f]{8,64}", legacy_job_id):
        shutil.rmtree(LEGACY_JOBS_ROOT / legacy_job_id, ignore_errors=True)
    COMPILE_LOCKS.pop(project_id, None)


def compile_result(project_id, compile_id):
    result_path = project_dir(project_id) / "builds" / compile_id / "result.json"
    ensure_inside(result_path, project_dir(project_id) / "builds")
    if not result_path.exists():
        raise FileNotFoundError("Compile not found")
    return read_json(result_path)


def latest_compile_id(metadata, query_compile_id=None):
    return query_compile_id or metadata.get("last_successful_compile") or ((metadata.get("last_compile") or {}).get("id"))


def compiled_pdf_path(project_id, compile_id, result):
    """Return the real PDF used by a completed build without writing to it."""
    if result.get("source_pdf"):
        root = project_files_dir(project_id)
        path = root / safe_relative_path(result["source_pdf"])
        ensure_inside(path, root)
        return path
    build_root = project_dir(project_id) / "builds" / compile_id
    path = build_root / safe_relative_path(result["pdf"])
    ensure_inside(path, build_root)
    return path


PDF_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)*")


def normalized_word_tokens(value):
    """Return comparable visible-word tokens from PDF or TeX text."""
    return [token.casefold() for token in PDF_TOKEN_PATTERN.findall(value or "")]


def source_matching_tokens(text):
    """Tokenize source text while ignoring LaTeX command names."""
    tokens = []
    for match in PDF_TOKEN_PATTERN.finditer(text):
        if match.start() and text[match.start() - 1] == "\\":
            continue
        tokens.append((match.group(0).casefold(), match.start(), match.end()))
    return tokens


def pdf_words_at_position(pdf_path, page, x_points, y_points):
    """Return bbox words and the word nearest a point in PDF reading order."""
    tool = shutil.which("pdftotext")
    if not tool or not pdf_path.is_file():
        return None
    try:
        completed = subprocess.run(
            [tool, "-f", str(page), "-l", str(page), "-bbox", str(pdf_path), "-"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    words = []
    pattern = re.compile(
        r'<word\s+xMin="([\d.]+)"\s+yMin="([\d.]+)"\s+xMax="([\d.]+)"\s+yMax="([\d.]+)">(.*?)</word>'
    )
    for match in pattern.finditer(completed.stdout):
        left, top, right, bottom = map(float, match.groups()[:4])
        word = html.unescape(match.group(5)).strip()
        if not word:
            continue
        words.append({
            "word": word,
            "tokens": normalized_word_tokens(word),
            "left": left,
            "top": top,
            "right": right,
            "bottom": bottom,
        })
    if not words:
        return None

    candidates = []
    for index, item in enumerate(words):
        left = item["left"]
        top = item["top"]
        right = item["right"]
        bottom = item["bottom"]
        horizontal = max(left - x_points, 0, x_points - right)
        vertical = max(top - y_points, 0, y_points - bottom)
        distance = horizontal * horizontal + vertical * vertical
        candidates.append((distance, (right - left) * (bottom - top), index))
    if not candidates:
        return None
    distance, _area, index = min(candidates)
    if distance > 18 * 18:
        return None
    return {"word": words[index]["word"], "index": index, "words": words}


def pdf_word_at_position(pdf_path, page, x_points, y_points):
    """Return the visible PDF word nearest a point, using Poppler's bbox data."""
    result = pdf_words_at_position(pdf_path, page, x_points, y_points)
    return result["word"] if result else None


def source_word_location(source_root, source_relative, anchor_line, pdf_word, pdf_context=None):
    """Find the PDF word in nearby source lines and return a 1-based column."""
    word_tokens = normalized_word_tokens(pdf_word)
    word = word_tokens[0] if word_tokens else ""
    if not word:
        return None
    try:
        source_path = source_root / safe_relative_path(source_relative)
        ensure_inside(source_path, source_root)
        lines = source_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        return None
    pattern = re.compile(r"(?<!\w)" + re.escape(word) + r"(?!\w)", re.IGNORECASE)
    start = max(0, anchor_line - 16)
    end = min(len(lines), anchor_line + 15)
    matches = []
    for index in range(start, end):
        line = lines[index]
        source_tokens = source_matching_tokens(line)
        for match in pattern.finditer(line):
            token_index = next(
                (token_number for token_number, (_token, token_start, token_end) in enumerate(source_tokens)
                 if token_start == match.start() and token_end == match.end()),
                None,
            )
            matches.append({
                "distance": abs(index + 1 - anchor_line),
                "line": index + 1,
                "column": match.start() + 1,
                "length": match.end() - match.start(),
                "token_index": token_index,
                "tokens": source_tokens,
            })
    if not matches:
        return None

    # SyncTeX often maps a whole wrapped TeX paragraph to one source line.
    # When that paragraph contains the same word more than once, compare the
    # words around the PDF click with the words around each source occurrence.
    if pdf_context and pdf_context.get("words") and pdf_context.get("index") is not None:
        pdf_tokens = []
        pdf_target_token_index = None
        for pdf_index, item in enumerate(pdf_context["words"]):
            item_tokens = item.get("tokens") or normalized_word_tokens(item.get("word", ""))
            for item_token in item_tokens:
                if pdf_index == pdf_context["index"] and pdf_target_token_index is None:
                    pdf_target_token_index = len(pdf_tokens)
                pdf_tokens.append(item_token)
        if pdf_target_token_index is not None:
            def context_score(candidate):
                source_tokens = candidate["tokens"]
                source_index = candidate["token_index"]
                if source_index is None:
                    return None
                score = 0
                compared = 0
                radius = 10
                for offset in range(-radius, radius + 1):
                    source_position = source_index + offset
                    pdf_position = pdf_target_token_index + offset
                    if source_position < 0 or source_position >= len(source_tokens):
                        continue
                    if pdf_position < 0 or pdf_position >= len(pdf_tokens):
                        continue
                    compared += 1
                    if source_tokens[source_position][0] == pdf_tokens[pdf_position]:
                        score += 4 if offset == 0 else 1
                return (score, compared)

            scored = []
            for candidate in matches:
                score = context_score(candidate)
                if score is not None:
                    scored.append((score[0], -candidate["distance"], candidate))
            if scored:
                best_score = max(item[0] for item in scored)
                best = [item for item in scored if item[0] == best_score]
                if best_score > 4 and len(best) == 1:
                    candidate = best[0][2]
                    return {
                        "line": candidate["line"],
                        "column": candidate["column"],
                        "length": candidate["length"],
                        "word": word,
                    }

    # If no context is available, prefer the SyncTeX anchor line. This keeps
    # an ambiguous click on the line instead of jumping to a different copy
    # of the word farther away in the source window.
    anchor_matches = [candidate for candidate in matches if candidate["distance"] == 0]
    if len(anchor_matches) == 1:
        candidate = anchor_matches[0]
    else:
        closest_distance = min(candidate["distance"] for candidate in matches)
        closest = [candidate for candidate in matches if candidate["distance"] == closest_distance]
        if len(closest) != 1:
            return None
        candidate = closest[0]
    return {
        "line": candidate["line"],
        "column": candidate["column"],
        "length": candidate["length"],
        "word": word,
    }


def source_changed_since_compile(project_id, compile_id, source_relative):
    """Whether a live project file differs from the snapshot that made this PDF."""
    try:
        relative = safe_relative_path(source_relative)
        build_root = project_dir(project_id) / "builds" / compile_id
        snapshot = build_root / "source" / relative
        current = project_files_dir(project_id) / relative
        ensure_inside(snapshot, build_root / "source")
        ensure_inside(current, project_files_dir(project_id))
        return snapshot.is_file() and current.is_file() and snapshot.read_bytes() != current.read_bytes()
    except (OSError, ValueError):
        return False


def synctex_source_location(project_id, compile_id, requested_source, requested_line):
    """Locate a source line's PDF page using the SyncTeX data from one build.

    Tectonic writes a portable ``.synctex.gz`` file, but the optional
    ``synctex`` command-line tool is not available in every local setup.  The
    source-to-page part of its data format is small enough to parse here, so
    this feature remains dependency-free.
    """
    if requested_line < 1:
        raise ValueError("Line must be a positive integer")
    source_relative = safe_relative_path(requested_source)
    result = compile_result(project_id, compile_id)
    if result.get("status") != "success":
        return {"available": False, "reason": "该编译没有可用的 PDF"}

    build_root = project_dir(project_id) / "builds" / compile_id
    ensure_inside(build_root, project_dir(project_id) / "builds")
    output_root = build_root / "output"
    source_root = build_root / "source"
    expected_source = (source_root / source_relative).resolve()
    ensure_inside(expected_source, source_root)
    pdf_name = Path(result.get("pdf") or "").stem
    synctex_path = output_root / (pdf_name + ".synctex.gz")
    ensure_inside(synctex_path, output_root)
    if not synctex_path.is_file():
        return {"available": False, "reason": "这次编译未生成 SyncTeX 位置数据"}

    try:
        with gzip.open(synctex_path, "rt", encoding="utf-8", errors="replace") as source:
            content = source.read()
    except (OSError, EOFError):
        return {"available": False, "reason": "无法读取 SyncTeX 位置数据"}

    input_paths = {}
    for match in re.finditer(r"^Input:(\d+):(.*)$", content, re.MULTILINE):
        raw_path = match.group(2).strip()
        if raw_path:
            try:
                input_paths[int(match.group(1))] = Path(raw_path).resolve()
            except OSError:
                continue
    source_inputs = {number for number, path in input_paths.items() if path == expected_source}
    if not source_inputs:
        return {"available": False, "reason": "编译记录中没有这个源码文件"}

    current_page = None
    locations = []
    for record in content.splitlines():
        page = re.fullmatch(r"\{(\d+)", record)
        if page:
            current_page = int(page.group(1))
            continue
        location = re.match(r"^[\[\(](\d+),(\d+):", record)
        if current_page is None or not location:
            continue
        input_number, line_number = int(location.group(1)), int(location.group(2))
        if input_number in source_inputs:
            locations.append((line_number, current_page))
    if not locations:
        return {"available": False, "reason": "该文件没有可定位的排版内容"}

    before = [item for item in locations if item[0] <= requested_line]
    if before:
        matched_line, page = max(before, key=lambda item: item[0])
    else:
        matched_line, page = min(locations, key=lambda item: item[0])
    return {
        "available": True,
        "source": source_relative.as_posix(),
        "line": matched_line,
        "page": page,
        "source_stale": source_changed_since_compile(project_id, compile_id, source_relative),
    }


def synctex_pdf_location(project_id, compile_id, requested_page, x_points, y_points):
    """Locate the closest project source record for a position in a PDF page.

    SyncTeX stores coordinates in scaled points (65536 per PDF point) with a
    top-left origin for the PDF output used here. Only sources inside this
    project's isolated build copy are exposed, never system packages.
    """
    if requested_page < 1:
        raise ValueError("Page must be a positive integer")
    if x_points < 0 or y_points < 0:
        raise ValueError("Coordinates must be positive")
    result = compile_result(project_id, compile_id)
    if result.get("status") != "success":
        return {"available": False, "reason": "该编译没有可用的 PDF"}

    build_root = project_dir(project_id) / "builds" / compile_id
    ensure_inside(build_root, project_dir(project_id) / "builds")
    output_root = build_root / "output"
    source_root = build_root / "source"
    pdf_name = Path(result.get("pdf") or "").stem
    synctex_path = output_root / (pdf_name + ".synctex.gz")
    ensure_inside(synctex_path, output_root)
    if not synctex_path.is_file():
        return {"available": False, "reason": "这次编译未生成 SyncTeX 位置数据"}
    try:
        with gzip.open(synctex_path, "rt", encoding="utf-8", errors="replace") as source:
            content = source.read()
    except (OSError, EOFError):
        return {"available": False, "reason": "无法读取 SyncTeX 位置数据"}

    project_inputs = {}
    for match in re.finditer(r"^Input:(\d+):(.*)$", content, re.MULTILINE):
        raw_path = match.group(2).strip()
        if not raw_path:
            continue
        try:
            relative = Path(raw_path).resolve().relative_to(source_root.resolve())
        except (OSError, ValueError):
            continue
        project_inputs[int(match.group(1))] = relative.as_posix()
    if not project_inputs:
        return {"available": False, "reason": "编译记录中没有可定位的项目源码"}

    def refine_with_pdf_word(location):
        """Prefer an exact source word over the coarser SyncTeX box line."""
        if source_changed_since_compile(project_id, compile_id, location["source"]):
            location["source_stale"] = True
            return location
        try:
            pdf_path = compiled_pdf_path(project_id, compile_id, result)
            pdf_context = pdf_words_at_position(pdf_path, requested_page, x_points, y_points)
        except (OSError, ValueError):
            pdf_context = None
        if not pdf_context:
            return location
        word_location = source_word_location(
            source_root,
            location["source"],
            location["line"],
            pdf_context["word"],
            pdf_context,
        )
        if word_location:
            location.update(word_location)
        return location

    point_scale = 65536
    target_x = round(x_points * point_scale)
    target_y = round(y_points * point_scale)
    margin = 3 * point_scale
    current_page = None
    exact = []
    nearest = []
    record_pattern = re.compile(r"^[\[\(](\d+),(\d+):(-?\d+),(-?\d+):(-?\d+),(-?\d+),(-?\d+)")
    for record in content.splitlines():
        page = re.fullmatch(r"\{(\d+)", record)
        if page:
            current_page = int(page.group(1))
            continue
        if current_page != requested_page:
            continue
        location = record_pattern.match(record)
        if not location:
            continue
        input_number, line_number, x, y, width, height, depth = map(int, location.groups())
        source = project_inputs.get(input_number)
        if not source:
            continue
        left, right = sorted((x, x + width))
        top, bottom = sorted((y - height, y + depth))
        left -= margin
        right += margin
        top -= margin
        bottom += margin
        horizontal_distance = max(left - target_x, 0, target_x - right)
        vertical_distance = max(top - target_y, 0, target_y - bottom)
        distance = horizontal_distance * horizontal_distance + vertical_distance * vertical_distance
        area = max(1, (right - left) * (bottom - top))
        candidate = (area, source, line_number)
        if distance == 0:
            exact.append(candidate)
        else:
            nearest.append((distance, *candidate))
    if exact:
        _area, source, line_number = min(exact)
        return refine_with_pdf_word({"available": True, "source": source, "line": line_number, "page": requested_page})
    if nearest:
        distance, _area, source, line_number = min(nearest)
        # Do not jump to a distant source location from an empty PDF area.
        if distance <= (24 * point_scale) ** 2:
            return refine_with_pdf_word({"available": True, "source": source, "line": line_number, "page": requested_page})
    return {"available": False, "reason": "该 PDF 位置没有可定位的源码"}


def request_body(handler):
    length = int(handler.headers.get("Content-Length", "0") or "0")
    if length > MAX_UPLOAD_BYTES:
        raise ValueError("Request is too large")
    return handler.rfile.read(length)


def parse_json_body(handler):
    body = request_body(handler)
    if not body:
        return {}
    return json.loads(body.decode("utf-8"))


class MultipartField:
    """Small FieldStorage-compatible object for Python versions without cgi."""

    def __init__(self, name, filename, content_type, payload):
        self.name = name
        self.filename = filename
        self.type = content_type
        self.value = payload.decode("utf-8", errors="replace")
        self.file = io.BytesIO(payload)


def parse_multipart(handler):
    length = int(handler.headers.get("Content-Length", "0") or "0")
    if length > MAX_UPLOAD_BYTES:
        raise ValueError("Upload is too large")
    content_type = handler.headers.get("Content-Type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise ValueError("Expected multipart/form-data upload")
    body = handler.rfile.read(length)
    header = ("Content-Type: %s\r\nMIME-Version: 1.0\r\n\r\n" % content_type).encode("utf-8")
    message = BytesParser(policy=policy.default).parsebytes(header + body)
    fields = {}
    for part in message.iter_parts():
        disposition = part.get("Content-Disposition", "")
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        field = MultipartField(name, filename, part.get_content_type(), payload)
        if name in fields:
            if not isinstance(fields[name], list):
                fields[name] = [fields[name]]
            fields[name].append(field)
        else:
            fields[name] = field
    return fields


class Handler(BaseHTTPRequestHandler):
    server_version = "LocalOverleafLite/0.2"

    def log_message(self, format_string, *args):
        print("[%s] %s" % (self.log_date_time_string(), format_string % args))

    def send_json(self, value, status=HTTPStatus.OK):
        payload = json_bytes(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def send_error_json(self, message, status=HTTPStatus.BAD_REQUEST):
        self.send_json({"ok": False, "error": str(message)}, status)

    def send_file(self, path, content_type=None, download_name=None):
        if not path.exists() or not path.is_file():
            self.send_error_json("File not found", HTTPStatus.NOT_FOUND)
            return
        size = path.stat().st_size
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type or mimetypes.guess_type(str(path))[0] or "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        if download_name:
            safe_name = download_name.replace('"', "")
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % safe_name)
        self.end_headers()
        with path.open("rb") as source:
            shutil.copyfileobj(source, self.wfile)

    def send_bytes(self, payload, content_type):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def send_pdf_page(self, path, query):
        if not path.exists() or not path.is_file():
            self.send_error_json("PDF not found", HTTPStatus.NOT_FOUND)
            return
        try:
            page = max(1, int((query.get("page") or ["1"])[0]))
        except (TypeError, ValueError):
            page = 1
        renderer = shutil.which("pdftocairo")
        if not renderer:
            self.send_error_json("pdftocairo is required for PDF preview", HTTPStatus.NOT_IMPLEMENTED)
            return
        try:
            rendered = subprocess.run(
                [renderer, "-f", str(page), "-l", str(page), "-singlefile", "-png", "-r", "120", str(path), "-"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
                timeout=45,
            )
        except subprocess.CalledProcessError:
            self.send_error_json("PDF page not found", HTTPStatus.NOT_FOUND)
            return
        except subprocess.TimeoutExpired:
            self.send_error_json("PDF page preview timed out", HTTPStatus.GATEWAY_TIMEOUT)
            return
        self.send_bytes(rendered.stdout, "image/png")

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path == "/api/status":
                self.send_json({"ok": True, "engine": engine_inventory(), "chosen_engine": choose_engine()[0], "port": PORT, "instance_id": SERVER_INSTANCE_ID})
                return
            if path == "/api/projects":
                self.send_json({"ok": True, "projects": all_project_summaries()})
                return
            if path.startswith("/api/projects/"):
                self.handle_project_get(path, parse_qs(parsed.query))
                return
            if path == "/" or path == "/index.html":
                self.send_file(WEB_ROOT / "index.html", "text/html; charset=utf-8")
                return
            if path.startswith("/web/"):
                relative = safe_relative_path(path[len("/web/"):])
                target = WEB_ROOT / relative
                ensure_inside(target, WEB_ROOT)
                self.send_file(target)
                return
            self.send_error_json("Not found", HTTPStatus.NOT_FOUND)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self.send_error_json(exc, HTTPStatus.BAD_REQUEST)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path == "/api/projects":
                payload = parse_json_body(self)
                metadata = create_project(payload.get("name", "Untitled project"))
                self.send_json({"ok": True, "project": project_summary(metadata)}, HTTPStatus.CREATED)
                return
            if path == "/api/projects/link":
                payload = parse_json_body(self)
                metadata = create_linked_project(payload.get("source_dir"), payload.get("name"))
                self.send_json({"ok": True, "project": project_summary(metadata), "linked": True}, HTTPStatus.CREATED)
                return
            if path == "/api/projects/pick-folder":
                selected = choose_local_project_folder()
                self.send_json({
                    "ok": True,
                    "cancelled": selected is None,
                    "source_dir": str(selected) if selected is not None else None,
                })
                return
            if path in ("/api/projects/import", "/api/upload"):
                self.handle_import()
                return
            if path.startswith("/api/projects/"):
                self.handle_project_post(path)
                return
            self.send_error_json("Not found", HTTPStatus.NOT_FOUND)
        except zipfile.BadZipFile:
            self.send_error_json("上传文件不是有效的 ZIP", HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self.send_error_json(exc, HTTPStatus.BAD_REQUEST)

    def do_PUT(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path.startswith("/api/projects/"):
                self.handle_project_put(path)
                return
            self.send_error_json("Not found", HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self.send_error_json(exc, HTTPStatus.BAD_REQUEST)

    def do_PATCH(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path.startswith("/api/projects/"):
                self.handle_project_patch(path)
                return
            self.send_error_json("Not found", HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self.send_error_json(exc, HTTPStatus.BAD_REQUEST)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path.startswith("/api/projects/"):
                self.handle_project_delete(path)
                return
            self.send_error_json("Not found", HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self.send_error_json(exc, HTTPStatus.BAD_REQUEST)

    def handle_import(self):
        form = parse_multipart(self)
        uploaded = None
        if "archive" in form:
            uploaded = form["archive"]
        elif "file" in form:
            uploaded = form["file"]
        if isinstance(uploaded, list):
            uploaded = uploaded[0]
        if uploaded is None or not getattr(uploaded, "filename", None):
            raise ValueError("请选择 ZIP 项目文件")
        with tempfile.NamedTemporaryFile(dir=str(DATA_ROOT), suffix=".zip", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            shutil.copyfileobj(uploaded.file, temporary)
        try:
            name = None
            if "name" in form:
                name = form["name"].value
            metadata = create_project_from_zip(temporary_path, name or Path(uploaded.filename).stem)
        finally:
            temporary_path.unlink(missing_ok=True)
        self.send_json({"ok": True, "project": project_summary(metadata)}, HTTPStatus.CREATED)

    def project_parts(self, path):
        parts = [part for part in path.split("/") if part]
        if len(parts) < 3 or parts[0] != "api" or parts[1] != "projects":
            raise ValueError("Invalid project route")
        project_id = parts[2]
        get_project(project_id)
        return project_id, parts[3:]

    def handle_project_get(self, path, query):
        project_id, rest = self.project_parts(path)
        if not rest:
            metadata = get_project(project_id)
            self.send_json({"ok": True, "project": project_summary(metadata), "tex_files": find_tex_files(project_id), "files": list_files(project_id)})
            return
        if rest == ["files"]:
            self.send_json({"ok": True, "files": list_files(project_id), "tex_files": find_tex_files(project_id)})
            return
        if rest == ["download"]:
            self.send_project_zip(project_id)
            return
        if rest == ["pdf"]:
            metadata = get_project(project_id)
            compile_id = (query.get("compile_id") or [None])[0]
            compile_id = latest_compile_id(metadata, compile_id)
            if not compile_id:
                raise FileNotFoundError("No compiled PDF yet")
            result = compile_result(project_id, compile_id)
            if result.get("status") != "success":
                raise FileNotFoundError("The latest compilation did not produce a PDF")
            pdf_path = compiled_pdf_path(project_id, compile_id, result)
            self.send_file(pdf_path, "application/pdf")
            return
        if rest == ["pdf-page"]:
            metadata = get_project(project_id)
            compile_id = (query.get("compile_id") or [None])[0]
            compile_id = latest_compile_id(metadata, compile_id)
            if not compile_id:
                raise FileNotFoundError("No compiled PDF yet")
            result = compile_result(project_id, compile_id)
            if result.get("status") != "success":
                raise FileNotFoundError("The latest compilation did not produce a PDF")
            pdf_path = compiled_pdf_path(project_id, compile_id, result)
            self.send_pdf_page(pdf_path, query)
            return
        if rest == ["pdf-info"]:
            metadata = get_project(project_id)
            compile_id = (query.get("compile_id") or [None])[0]
            compile_id = latest_compile_id(metadata, compile_id)
            if not compile_id:
                raise FileNotFoundError("No compiled PDF yet")
            result = compile_result(project_id, compile_id)
            if result.get("status") != "success":
                raise FileNotFoundError("The latest compilation did not produce a PDF")
            pdf_path = compiled_pdf_path(project_id, compile_id, result)
            self.send_json({"ok": True, **pdf_info(pdf_path)})
            return
        if rest == ["synctex", "source"]:
            metadata = get_project(project_id)
            compile_id = latest_compile_id(metadata, (query.get("compile_id") or [None])[0])
            if not compile_id:
                self.send_json({"ok": True, "location": {"available": False, "reason": "请先成功编译一次"}})
                return
            source = (query.get("source") or [""])[0]
            try:
                line = int((query.get("line") or ["0"])[0])
            except (TypeError, ValueError):
                raise ValueError("Line must be a positive integer")
            self.send_json({"ok": True, "location": synctex_source_location(project_id, compile_id, source, line)})
            return
        if rest == ["synctex", "pdf"]:
            metadata = get_project(project_id)
            compile_id = latest_compile_id(metadata, (query.get("compile_id") or [None])[0])
            if not compile_id:
                self.send_json({"ok": True, "location": {"available": False, "reason": "请先成功编译一次"}})
                return
            try:
                page = int((query.get("page") or ["0"])[0])
                x = float((query.get("x") or ["-1"])[0])
                y = float((query.get("y") or ["-1"])[0])
            except (TypeError, ValueError):
                raise ValueError("Page and coordinates must be numeric")
            self.send_json({"ok": True, "location": synctex_pdf_location(project_id, compile_id, page, x, y)})
            return
        if rest == ["asset"]:
            requested = (query.get("path") or [""])[0]
            relative = safe_relative_path(requested)
            root = project_files_dir(project_id)
            target = root / relative
            ensure_inside(target, root)
            if not target.is_file():
                raise FileNotFoundError("Asset not found")
            content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if content_type != "application/pdf" and not content_type.startswith("image/"):
                raise ValueError("该文件类型暂不支持浏览器预览")
            self.send_file(target, content_type)
            return
        if rest == ["asset-page"]:
            requested = (query.get("path") or [""])[0]
            relative = safe_relative_path(requested)
            root = project_files_dir(project_id)
            target = root / relative
            ensure_inside(target, root)
            if not target.is_file() or mimetypes.guess_type(str(target))[0] != "application/pdf":
                raise FileNotFoundError("PDF asset not found")
            self.send_pdf_page(target, query)
            return
        if rest == ["asset-info"]:
            requested = (query.get("path") or [""])[0]
            relative = safe_relative_path(requested)
            root = project_files_dir(project_id)
            target = root / relative
            ensure_inside(target, root)
            if not target.is_file() or mimetypes.guess_type(str(target))[0] != "application/pdf":
                raise FileNotFoundError("PDF asset not found")
            self.send_json({"ok": True, **pdf_info(target)})
            return
        if rest == ["log"]:
            metadata = get_project(project_id)
            compile_id = (query.get("compile_id") or [None])[0]
            compile_id = latest_compile_id(metadata, compile_id)
            if not compile_id:
                self.send_json({"ok": True, "compile": None, "log": ""})
                return
            result = compile_result(project_id, compile_id)
            log_path = project_dir(project_id) / "builds" / compile_id / "log.txt"
            log = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
            self.send_json({"ok": True, "compile": result, "log": log})
            return
        if rest and rest[0] == "compile" and len(rest) == 2:
            self.send_json({"ok": True, "compile": compile_result(project_id, rest[1])})
            return
        if rest == ["file"]:
            requested = (query.get("path") or [""])[0]
            relative = safe_relative_path(requested)
            target = project_files_dir(project_id) / relative
            ensure_inside(target, project_files_dir(project_id))
            if not target.is_file():
                raise FileNotFoundError("File not found")
            raw = target.read_bytes()
            editable = target.suffix in TEXT_EXTENSIONS or target.suffix == ""
            if editable:
                self.send_json({"ok": True, "path": relative.as_posix(), "content": raw.decode("utf-8", errors="replace"), "editable": True, "size": len(raw)})
            else:
                self.send_json({"ok": True, "path": relative.as_posix(), "content": None, "editable": False, "size": len(raw), "mime": mimetypes.guess_type(str(target))[0]})
            return
        raise FileNotFoundError("Unknown project route")

    def handle_project_post(self, path):
        project_id, rest = self.project_parts(path)
        if rest == ["compile"]:
            payload = parse_json_body(self)
            result = start_compile(project_id, payload.get("main"))
            self.send_json({"ok": True, "compile": result}, HTTPStatus.ACCEPTED)
            return
        if rest == ["files", "upload"]:
            form = parse_multipart(self)
            fields = form.get("files")
            if fields is None:
                fields = []
            if not isinstance(fields, list):
                fields = [fields]
            root = project_files_dir(project_id)
            uploads = []
            seen_paths = set()
            for field in fields:
                filename = getattr(field, "filename", None)
                if not filename:
                    continue
                relative = safe_relative_path(filename)
                target = root / relative
                ensure_inside(target, root)
                relative_text = relative.as_posix()
                if relative_text in seen_paths:
                    raise ValueError("上传列表中包含重复文件：%s" % relative_text)
                if target.exists():
                    raise FileExistsError("文件已存在，为保护原文件已取消上传：%s" % relative_text)
                seen_paths.add(relative_text)
                uploads.append((field, relative, target))

            saved = []
            for field, relative, target in uploads:
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("wb") as output:
                    shutil.copyfileobj(field.file, output)
                saved.append(relative.as_posix())
            metadata = get_project(project_id)
            update_main_if_needed(metadata)
            self.send_json({"ok": True, "saved": saved, "files": list_files(project_id), "project": project_summary(get_project(project_id))})
            return
        if rest == ["folder"]:
            payload = parse_json_body(self)
            relative = safe_relative_path(payload.get("path", ""))
            folder = project_files_dir(project_id) / relative
            ensure_inside(folder, project_files_dir(project_id))
            folder.mkdir(parents=True, exist_ok=True)
            self.send_json({"ok": True, "files": list_files(project_id)})
            return
        raise FileNotFoundError("Unknown project route")

    def handle_project_put(self, path):
        project_id, rest = self.project_parts(path)
        if rest != ["file"]:
            raise FileNotFoundError("Unknown project route")
        payload = parse_json_body(self)
        relative = safe_relative_path(payload.get("path", ""))
        content = payload.get("content", "")
        if not isinstance(content, str):
            raise ValueError("File content must be text")
        if len(content.encode("utf-8")) > MAX_UPLOAD_BYTES:
            raise ValueError("File is too large")
        target = project_files_dir(project_id) / relative
        ensure_inside(target, project_files_dir(project_id))
        if payload.get("create_only") and target.exists():
            raise FileExistsError("文件已存在，为保护原文件未创建：%s" % relative.as_posix())
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        metadata = get_project(project_id)
        update_main_if_needed(metadata)
        self.send_json({"ok": True, "path": relative.as_posix(), "files": list_files(project_id), "project": project_summary(get_project(project_id))})

    def handle_project_patch(self, path):
        project_id, rest = self.project_parts(path)
        payload = parse_json_body(self)
        if rest == []:
            metadata = get_project(project_id)
            if "name" in payload:
                metadata["name"] = str(payload["name"]).strip()[:160] or metadata["name"]
            if "main" in payload:
                main = payload["main"]
                metadata["main"] = safe_relative_path(main).as_posix() if main else None
            save_project(metadata)
            self.send_json({"ok": True, "project": project_summary(metadata)})
            return
        if rest == ["file"]:
            old_relative = safe_relative_path(payload.get("path", ""))
            new_relative = safe_relative_path(payload.get("new_path", ""))
            root = project_files_dir(project_id)
            source = root / old_relative
            target = root / new_relative
            ensure_inside(source, root)
            ensure_inside(target, root)
            if not source.exists():
                raise FileNotFoundError("Source file not found")
            if target.exists():
                raise FileExistsError("Target path already exists")
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            metadata = get_project(project_id)
            if metadata.get("main") == old_relative.as_posix():
                metadata["main"] = new_relative.as_posix()
                save_project(metadata)
            self.send_json({"ok": True, "files": list_files(project_id), "project": project_summary(get_project(project_id))})
            return
        raise FileNotFoundError("Unknown project route")

    def handle_project_delete(self, path):
        project_id, rest = self.project_parts(path)
        if rest == []:
            delete_project(project_id)
            self.send_json({"ok": True})
            return
        if rest == ["file"]:
            query = parse_qs(urlparse(self.path).query)
            relative = safe_relative_path((query.get("path") or [""])[0])
            target = project_files_dir(project_id) / relative
            ensure_inside(target, project_files_dir(project_id))
            if target.is_dir():
                if any(target.iterdir()):
                    raise ValueError("Folder is not empty")
                target.rmdir()
            elif target.exists():
                target.unlink()
            else:
                raise FileNotFoundError("File not found")
            metadata = get_project(project_id)
            update_main_if_needed(metadata)
            self.send_json({"ok": True, "files": list_files(project_id), "project": project_summary(get_project(project_id))})
            return
        raise FileNotFoundError("Unknown project route")

    def send_project_zip(self, project_id):
        metadata = get_project(project_id)
        with tempfile.NamedTemporaryFile(dir=str(DATA_ROOT), suffix=".zip", delete=False) as temporary:
            archive_path = Path(temporary.name)
        try:
            with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
                root = project_files_dir(project_id)
                for path in root.rglob("*"):
                    if path.is_file() and ".DS_Store" not in path.parts:
                        archive.write(path, path.relative_to(root).as_posix())
            self.send_file(archive_path, "application/zip", (metadata.get("name") or project_id) + ".zip")
        finally:
            archive_path.unlink(missing_ok=True)


def main():
    migrate_legacy_jobs()
    repair_project_metadata()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("LocalOverleaf Lite listening at http://%s:%s" % (HOST, PORT))
    print("Detected TeX engines:", engine_inventory())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
