#!/usr/bin/env python3
"""Ultracopier Finder Clipboard Helper — Zero-Silent-Failure Edition.

Features:
- Finder Copy (⌃⌘C), Verified Move (⌃⌘X), Paste (⌃⌘V) via Ultracopier CLI
- Verified Move: copies via Ultracopier first, then verifies and deletes each
  source file right after its copy finishes (exact filename + exact byte size
  for < 2 MiB; exact filename + exact byte size + 3-point sampled SHA-256 at
  start/middle/end for >= 2 MiB, or full SHA-256 when <= 12 MiB)
- Native macOS error dialog on ANY failure showing:
    App Name, Error Name, Cause, How to Solve + [Copy Error] and [OK] buttons
"""
from __future__ import annotations

import fcntl
import glob
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import traceback

APP_NAME = "Ultracopier Finder Shortcuts (ultracopier-clip.py)"
CLIP_FILE = "/tmp/ultracopier_clip.json"
LOCK_FILE = "/tmp/ultracopier_verify.lock"
WATCHDOG_LOCK_FILE = "/tmp/ultracopier_watchdog.lock"
LOG_DIR = os.path.expanduser("~/.local/state")
JOBS_DIR = os.path.join(LOG_DIR, "ultracopier-verify-jobs")
LOG_FILE = os.path.join(LOG_DIR, "ultracopier-move-verify.log")
ULTRACOPIER_APP = "/Applications/Ultracopier.app"
ULTRACOPIER_BIN = "/Applications/Ultracopier.app/Contents/MacOS/Ultracopier"
CHUNK_SIZE = 4 * 1024 * 1024        # 4 MiB chunks
SAMPLE_CHUNK_SIZE = 4 * 1024 * 1024 # 4 MiB x 3 samples (start, middle, end = 12 MiB max)
HASH_MIN_BYTES = 2 * 1024 * 1024    # Exact name + byte size for < 2 MiB; + 3-sample SHA-256 for >= 2 MiB


def log(msg: str) -> None:
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except OSError:
        pass


def beep(sound: str = "Tink") -> None:
    snd = f"/System/Library/Sounds/{sound}.aiff"
    if os.path.exists(snd):
        try:
            subprocess.Popen(["/usr/bin/afplay", snd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass


def notify(title: str, message: str) -> None:
    env = os.environ.copy()
    env["UC_TITLE"] = title
    env["UC_MSG"] = message
    script = (
        'display notification (system attribute "UC_MSG") '
        'with title (system attribute "UC_TITLE")'
    )
    subprocess.run(
        ["osascript", "-e", script],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def format_error_report(error_name: str, cause: str, solution: str, details: str = "") -> str:
    lines = [
        f"App: {APP_NAME}",
        f"Error: {error_name}",
        "",
        "Cause:",
        cause.strip(),
        "",
        "How to Solve:",
        solution.strip(),
    ]
    if details.strip():
        lines.extend(["", "Details:", details.strip()])
    return "\n".join(lines)


def copy_to_clipboard(text: str) -> None:
    subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"), check=False)


def show_error_dialog(error_name: str, cause: str, solution: str, details: str = "") -> None:
    report = format_error_report(error_name, cause, solution, details)
    log(f"ERROR_DIALOG [{error_name}] Cause: {cause} | Details: {details}")
    beep("Basso")

    # Truncate display text only if huge so dialog fits on screen; full text is copied on "Copy"
    display_text = report if len(report) <= 1400 else report[:1350] + "\n… (click Copy to copy full report)"
    env = os.environ.copy()
    env["UC_ERR_TITLE"] = f"{APP_NAME} — {error_name}"
    env["UC_ERR_BODY"] = display_text

    script = r'''
    set errTitle to system attribute "UC_ERR_TITLE"
    set errBody to system attribute "UC_ERR_BODY"
    try
        set res to display dialog errBody with title errTitle buttons {"Copy", "OK"} default button "OK" cancel button "OK" with icon stop
        return button returned of res
    on error number -128
        return "OK"
    end try
    '''
    res = subprocess.run(["osascript", "-e", script], env=env, capture_output=True, text=True)
    if res.returncode != 0:
        log(f"DIALOG_DISPLAY_FAILED: {res.stderr.strip()}")
        notify(f"{APP_NAME}: {error_name}", cause[:200])
        return

    if res.stdout.strip() == "Copy":
        copy_to_clipboard(report)
        notify(APP_NAME, "Error report copied to clipboard.")


def save_job_state(job_path: str, job: dict) -> None:
    try:
        os.makedirs(os.path.dirname(job_path), exist_ok=True)
        tmp_path = f"{job_path}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(job, f, indent=2)
        os.replace(tmp_path, job_path)
    except OSError as e:
        log(f"JOB_SAVE_ERR: {job_path} -> {e}")


def remove_job_file(job_path: str | None) -> None:
    if not job_path:
        return
    try:
        os.remove(job_path)
    except OSError:
        pass


def pid_is_running(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def primary_source_folder(remaining_files: list[str], roots: list[str]) -> tuple[str | None, str | None]:
    """Return (folder_to_open, file_to_reveal) for Finder."""
    existing_files = [p for p in remaining_files if os.path.exists(p)]
    if existing_files:
        parent = os.path.dirname(existing_files[0])
        return parent, existing_files[0]
    for r in roots:
        rc = r.rstrip("/")
        if os.path.isdir(rc):
            return rc, None
        if os.path.exists(rc):
            return os.path.dirname(rc), rc
        parent = os.path.dirname(rc)
        if os.path.isdir(parent):
            return parent, None
    return None, None


def open_source_in_finder(remaining_files: list[str], roots: list[str]) -> bool:
    folder, reveal_file = primary_source_folder(remaining_files, roots)
    if reveal_file and os.path.exists(reveal_file):
        res = subprocess.run(["open", "-R", reveal_file], capture_output=True, text=True)
        if res.returncode == 0:
            return True
    if folder and os.path.isdir(folder):
        res = subprocess.run(["open", folder], capture_output=True, text=True)
        return res.returncode == 0
    return False


def try_unlink_file(path: str) -> tuple[bool, str]:
    try:
        os.unlink(path)
        return True, ""
    except PermissionError:
        # Retry once after clearing macOS user-immutable flag (uchg) if present
        subprocess.run(["/usr/bin/chflags", "nouchg", path], capture_output=True)
        try:
            os.unlink(path)
            return True, ""
        except OSError as e2:
            return False, str(e2)
    except OSError as e:
        return False, str(e)


def verify_and_delete_items(
    items: list[dict],
    dirs: list[str],
    already_verified_srcs: set[str],
) -> tuple[int, list[str], list[str], list[str]]:
    """Verify (when not already verified) and delete remaining source files.

    Returns (deleted_count, unverified_kept, unlink_errors, rmdir_errors).
    """
    deleted = 0
    unverified_kept: list[str] = []
    unlink_errors: list[str] = []
    rmdir_errors: list[str] = []

    for item in items:
        sf = item["src"]
        df = item["dst"]
        expected = item["size"]

        if not os.path.isfile(sf):
            continue

        if sf not in already_verified_srcs:
            if not os.path.isfile(df):
                unverified_kept.append(f"Missing on destination: {os.path.basename(sf)}")
                log(f"MANUAL_DEL_SKIP_MISSING_DST: {sf}")
                continue
            if os.path.basename(sf) != os.path.basename(df):
                unverified_kept.append(
                    f"Filename mismatch: {os.path.basename(sf)} != {os.path.basename(df)}"
                )
                log(f"MANUAL_DEL_SKIP_NAME_MISMATCH: {sf} vs {df}")
                continue
            try:
                s_sz = os.path.getsize(sf)
                d_sz = os.path.getsize(df)
            except OSError as e:
                unverified_kept.append(f"Stat error on {os.path.basename(sf)}: {e}")
                log(f"MANUAL_DEL_SKIP_STAT_ERR: {sf} -> {e}")
                continue
            if s_sz != expected or d_sz != expected:
                unverified_kept.append(
                    f"Size mismatch on {os.path.basename(sf)} (src={s_sz}, dst={d_sz}, expected={expected})"
                )
                log(f"MANUAL_DEL_SKIP_SIZE_MISMATCH: {sf}")
                continue
            if expected >= HASH_MIN_BYTES:
                try:
                    s_hash = sample_sha256_file(sf, expected)
                    d_hash = sample_sha256_file(df, expected)
                except OSError as e:
                    unverified_kept.append(f"Hash read error on {os.path.basename(sf)}: {e}")
                    log(f"MANUAL_DEL_SKIP_HASH_ERR: {sf} -> {e}")
                    continue
                if s_hash != d_hash:
                    unverified_kept.append(f"3-sample SHA-256 mismatch on {os.path.basename(sf)}")
                    log(f"MANUAL_DEL_SKIP_SHA256_MISMATCH: {sf}")
                    continue

        ok, err = try_unlink_file(sf)
        if ok:
            deleted += 1
            log(f"MANUAL_CONFIRMED_DELETED_SRC: {sf}")
        else:
            unlink_errors.append(f"{os.path.basename(sf)}: {err}")
            log(f"MANUAL_UNLINK_ERR: {sf} -> {err}")

    if not unverified_kept and not unlink_errors:
        for d in dirs:
            if os.path.isdir(d):
                try:
                    os.rmdir(d)
                except OSError as e:
                    rmdir_errors.append(f"{d}: {e.strerror}")
                    log(f"MANUAL_RMDIR_WARN: {d} -> {e}")

    return deleted, unverified_kept, unlink_errors, rmdir_errors


def show_post_delete_dialog(
    title: str,
    what_happened: str,
    details: str,
    remaining_items: list[dict],
    dirs: list[str],
    dest: str,
    roots: list[str],
    already_verified_srcs: set[str],
    job_path: str | None = None,
) -> int:
    """Show native macOS alert when post-copy delete was skipped or failed.

    Offers:
      - Open Source Folder (reveals remaining source files in Finder)
      - Delete Source Files (verifies any unverified files first, then deletes)
      - Keep & Dismiss (leaves source files untouched)
    """
    existing_items = [it for it in remaining_items if os.path.isfile(it["src"])]
    remaining_paths = [it["src"] for it in existing_items]
    src_folder, _ = primary_source_folder(remaining_paths, roots)
    dest_name = os.path.basename(dest.rstrip("/")) or dest

    body_lines = [
        what_happened.strip(),
        "",
        f"Source folder: {src_folder or '(unavailable)'}",
        f"Destination:   {dest}",
    ]
    if details.strip():
        body_lines.extend(["", details.strip()])
    full_report = "\n".join(body_lines)
    display_body = (
        full_report
        if len(full_report) <= 1350
        else full_report[:1300] + f"\n… (full details in {LOG_FILE})"
    )

    log(f"POST_DELETE_DIALOG [{title}] remaining={len(existing_items)} | {what_happened}")
    beep("Basso")

    has_deletable = len(existing_items) > 0
    env = os.environ.copy()
    env["UC_PD_TITLE"] = f"Ultracopier — {title}"
    env["UC_PD_BODY"] = display_body

    if has_deletable:
        script = r'''
        set dlgTitle to system attribute "UC_PD_TITLE"
        set dlgBody to system attribute "UC_PD_BODY"
        try
            set res to display dialog dlgBody with title dlgTitle buttons {"Open Source Folder", "Delete Source Files", "Keep & Dismiss"} default button "Keep & Dismiss" cancel button "Keep & Dismiss" with icon caution
            return button returned of res
        on error number -128
            return "Keep & Dismiss"
        end try
        '''
    else:
        script = r'''
        set dlgTitle to system attribute "UC_PD_TITLE"
        set dlgBody to system attribute "UC_PD_BODY"
        try
            set res to display dialog dlgBody with title dlgTitle buttons {"Open Source Folder", "OK"} default button "OK" cancel button "OK" with icon caution
            return button returned of res
        on error number -128
            return "OK"
        end try
        '''

    res = subprocess.run(["osascript", "-e", script], env=env, capture_output=True, text=True)
    if res.returncode != 0:
        log(f"POST_DELETE_DIALOG_FAILED: {res.stderr.strip()}")
        notify(f"Ultracopier: {title}", what_happened[:200])
        return 1

    choice = res.stdout.strip()
    log(f"POST_DELETE_DIALOG_CHOICE: {choice}")

    if choice == "Open Source Folder":
        if not open_source_in_finder(remaining_paths, roots):
            notify(APP_NAME, f"Could not open source folder: {src_folder or '(not mounted)'}")
        remove_job_file(job_path)
        return 0

    if choice == "Delete Source Files":
        unverified_count = sum(1 for it in existing_items if it["src"] not in already_verified_srcs)
        if unverified_count > 0:
            confirm_msg = (
                f"{len(existing_items)} file(s) remain in the source folder "
                f"({unverified_count} not yet hash-verified).\n\n"
                f"Clicking 'Verify & Delete' will check exact filename, byte size, and 3-sample SHA-256 against "
                f"'{dest_name}' and ONLY delete files that match 100%.\n"
                f"Any missing or mismatched files will be KEPT safely."
            )
            confirm_btn = "Verify & Delete"
        else:
            confirm_msg = (
                f"All {len(existing_items)} remaining source file(s) already passed verification "
                f"against '{dest_name}', but deleting them failed earlier.\n\n"
                f"Retry deleting these {len(existing_items)} verified source file(s) now?"
            )
            confirm_btn = "Delete Verified Files"

        c_env = os.environ.copy()
        c_env["UC_CFM_TITLE"] = "Confirm Source File Deletion"
        c_env["UC_CFM_BODY"] = confirm_msg
        c_env["UC_CFM_BTN"] = confirm_btn
        c_script = r'''
        set cTitle to system attribute "UC_CFM_TITLE"
        set cBody to system attribute "UC_CFM_BODY"
        set cBtn to system attribute "UC_CFM_BTN"
        try
            set res to display dialog cBody with title cTitle buttons {"Cancel", cBtn} default button "Cancel" cancel button "Cancel" with icon caution
            return button returned of res
        on error number -128
            return "Cancel"
        end try
        '''
        c_res = subprocess.run(["osascript", "-e", c_script], env=c_env, capture_output=True, text=True)
        if c_res.stdout.strip() != confirm_btn:
            log("POST_DELETE_CONFIRM_CANCELED")
            return 0

        if unverified_count > 0:
            notify("Ultracopier Verified Move", f"Verifying {len(existing_items)} remaining file(s) before deleting…")

        deleted, unverified_kept, unlink_errors, rmdir_errors = verify_and_delete_items(
            existing_items, dirs, already_verified_srcs
        )
        if not unverified_kept and not unlink_errors and not rmdir_errors:
            remove_job_file(job_path)
            beep("Glass")
            notify("Ultracopier Verified Move", f"✓ Deleted {deleted} verified source file(s) (moved → {dest_name})")
            return 0

        still_issues = unverified_kept + [f"Delete failed: {e}" for e in unlink_errors] + [
            f"Folder not removed: {r}" for r in rmdir_errors
        ]
        preview = "\n".join(f"• {x}" for x in still_issues[:8])
        if len(still_issues) > 8:
            preview += f"\n• … and {len(still_issues) - 8} more (see {LOG_FILE})"

        still_msg = (
            f"Deleted {deleted} verified source file(s), but {len(still_issues)} item(s) could not be removed "
            f"and were KEPT on the source drive."
        )
        # Offer one final dialog with Open Source Folder
        remove_job_file(job_path)
        show_post_delete_dialog(
            "Some Source Files Could Not Be Deleted",
            still_msg,
            f"Details:\n{preview}\n\nLog: {LOG_FILE}",
            [],
            dirs,
            dest,
            roots,
            already_verified_srcs,
            job_path=None,
        )
        return 1

    # Keep & Dismiss / OK
    remove_job_file(job_path)
    return 0


def spawn_pending_check_async() -> None:
    try:
        if not os.path.isdir(JOBS_DIR):
            return
        if not glob.glob(os.path.join(JOBS_DIR, "*.json")):
            return
        subprocess.Popen(
            ["/usr/bin/python3", os.path.abspath(__file__), "check-pending"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        pass


def check_pending_jobs() -> int:
    """Check for interrupted or unfinished Verified Move jobs whose source files still exist."""
    if not os.path.isdir(JOBS_DIR):
        return 0
    job_paths = sorted(glob.glob(os.path.join(JOBS_DIR, "*.json")))
    if not job_paths:
        return 0

    try:
        lock_f = open(WATCHDOG_LOCK_FILE, "w", encoding="utf-8")
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0

    handled = 0
    try:
        for jp in job_paths:
            try:
                with open(jp, "r", encoding="utf-8") as f:
                    job = json.load(f)
            except Exception as e:
                log(f"PENDING_JOB_READ_ERR: {jp} -> {e}")
                remove_job_file(jp)
                continue

            pid = job.get("pid")
            if pid_is_running(pid):
                continue

            files = job.get("files", [])
            dirs = job.get("dirs", [])
            dest = job.get("dest", "")
            roots = job.get("roots", [])
            deleted_srcs = set(job.get("deleted_srcs", []))
            verified_not_deleted = set(job.get("verified_not_deleted", []))
            reason = job.get("reason", "")
            state = job.get("state", "unknown")

            remaining_items = [it for it in files if os.path.isfile(it["src"])]
            if not remaining_items:
                # Check if source drive is simply unmounted right now; if so, keep the job for when it mounts!
                src_vol_mounted = any(
                    os.path.exists(os.path.dirname(it["src"])) for it in files if it["src"] not in deleted_srcs
                )
                if not src_vol_mounted and len(deleted_srcs) < len(files):
                    continue
                remove_job_file(jp)
                continue

            total = len(files)
            already_del = total - len(remaining_items)
            dest_name = os.path.basename(dest.rstrip("/")) or dest
            preview = "\n".join(f"• {os.path.basename(it['src'])}" for it in remaining_items[:8])
            if len(remaining_items) > 8:
                preview += f"\n• … and {len(remaining_items) - 8} more"

            what_happened = (
                f"A previous Verified Move to '{dest_name}' did not finish its post-copy delete step "
                f"(status: {state}{f' — {reason}' if reason else ''}).\n\n"
                f"• Total files in move: {total}\n"
                f"• Already deleted from source: {already_del}\n"
                f"• Still left in source folder: {len(remaining_items)}"
            )
            details = f"Remaining source files:\n{preview}\n\nLog: {LOG_FILE}"
            show_post_delete_dialog(
                "Post-Copy Delete Interrupted",
                what_happened,
                details,
                remaining_items,
                dirs,
                dest,
                roots,
                verified_not_deleted,
                job_path=jp,
            )
            handled += 1
    finally:
        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
            lock_f.close()
        except OSError:
            pass
    return handled


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(CHUNK_SIZE)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def sample_sha256_file(path: str, size: int) -> str:
    """Fast 3-point SHA-256 (start, middle, end — 4 MiB each) or full hash if <= 12 MiB."""
    if size <= 3 * SAMPLE_CHUNK_SIZE:
        return sha256_file(path)
    offsets = (0, (size - SAMPLE_CHUNK_SIZE) // 2, size - SAMPLE_CHUNK_SIZE)
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for off in offsets:
            h.update(f"{off}:".encode("ascii"))
            f.seek(off)
            remaining = SAMPLE_CHUNK_SIZE
            while remaining > 0:
                buf = f.read(remaining)
                if not buf:
                    break
                h.update(buf)
                remaining -= len(buf)
    return h.hexdigest()


def get_finder_selection() -> tuple[list[str], str | None, str | None]:
    """Returns (paths, error_code, error_detail)."""
    script = r'''
    tell application "Finder"
        set sel to selection
        set out to ""
        set badCount to 0
        repeat with itm in sel
            try
                set out to out & POSIX path of (itm as alias) & linefeed
            on error errMsg
                set badCount to badCount + 1
            end try
        end repeat
        if badCount > 0 then
            set out to out & "__BAD_ITEMS__:" & badCount & linefeed
        end if
        return out
    end tell
    '''
    res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if res.returncode != 0:
        err = res.stderr.strip() or f"osascript exited with code {res.returncode}"
        if "-1743" in err or "Not authorized" in err:
            return [], "AUTOMATION_DENIED", err
        return [], "FINDER_APPLESCRIPT_ERROR", err

    paths = []
    bad_count = 0
    for line in res.stdout.splitlines():
        if line.startswith("__BAD_ITEMS__:"):
            try:
                bad_count = int(line.split(":", 1)[1].strip())
            except ValueError:
                bad_count = 1
        elif line.strip():
            paths.append(line)

    if bad_count > 0 and not paths:
        return [], "UNRESOLVABLE_SELECTION", f"{bad_count} selected Finder item(s) could not be resolved to disk paths."
    if bad_count > 0:
        return paths, "PARTIAL_UNRESOLVABLE", f"{bad_count} selected item(s) could not be resolved to disk paths."
    return paths, None, None


def get_finder_target() -> tuple[str | None, str | None, str | None]:
    """Returns (dest_path, error_code, error_detail)."""
    script = r'''
    tell application "Finder"
        if (count of Finder windows) > 0 then
            return POSIX path of (target of front Finder window as alias)
        else
            return POSIX path of (path to desktop folder)
        end if
    end tell
    '''
    res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if res.returncode != 0:
        err = res.stderr.strip() or f"osascript exited with code {res.returncode}"
        if "-1743" in err or "Not authorized" in err:
            return None, "AUTOMATION_DENIED", err
        return None, "INVALID_FINDER_TARGET", err

    dest = res.stdout.strip()
    if not dest or not os.path.isdir(dest):
        return None, "TARGET_NOT_DIR", f"Finder target path does not exist as a directory: {dest!r}"
    if not os.access(dest, os.W_OK):
        return None, "TARGET_NOT_WRITABLE", f"Destination directory is not writable: {dest}"
    return dest, None, None


def stage(mode: str, paths: list[str], sel_err_code: str | None = None, sel_err_detail: str | None = None) -> int:
    if sel_err_code == "AUTOMATION_DENIED":
        show_error_dialog(
            "Finder Automation Permission Denied",
            "macOS blocked this shortcut from reading Finder's selected items (-1743).",
            "Open System Settings → Privacy & Security → Automation, enable Finder access for Automator / WorkflowServiceRunner (or System Events), then press the shortcut again.",
            sel_err_detail or "",
        )
        return 1

    if sel_err_code == "FINDER_APPLESCRIPT_ERROR":
        show_error_dialog(
            "Failed to Read Finder Selection",
            "AppleScript returned an error while asking Finder for the selected files.",
            "Make sure Finder is open with a normal folder window active, then try again.",
            sel_err_detail or "",
        )
        return 1

    if sel_err_code == "UNRESOLVABLE_SELECTION":
        show_error_dialog(
            "Selected Finder Items Have No Disk Path",
            "The selected item(s) in Finder are virtual items (such as Recents, AirDrop, or a cloud placeholder) and do not resolve to local/mounted disk paths.",
            "Open the actual folder on your Mac or external drive, select real files or folders, and press the shortcut again.",
            sel_err_detail or "",
        )
        return 1

    missing = [p for p in paths if p and not os.path.exists(p)]
    clean = [os.path.abspath(p) for p in paths if p and os.path.exists(p)]

    if not clean:
        show_error_dialog(
            "No Files or Folders Selected",
            "Finder reported no valid files or folders selected when the shortcut was pressed.",
            "Click at least one file or folder in Finder to highlight it, then press ⌃⌘C (Copy) or ⌃⌘X (Move).",
            f"Missing paths: {missing}" if missing else "",
        )
        return 1

    if missing or sel_err_code == "PARTIAL_UNRESOLVABLE":
        show_error_dialog(
            "Some Selected Items Could Not Be Staged",
            "One or more selected items could not be resolved to an existing file/folder on disk, so staging was aborted to prevent a partial transfer.",
            "Check that all external drives are mounted and only real files/folders are selected, then try again.",
            f"Missing: {missing}\n{sel_err_detail or ''}".strip(),
        )
        return 1

    payload = {"mode": mode, "paths": clean, "ts": int(time.time())}
    try:
        with open(CLIP_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except OSError as e:
        show_error_dialog(
            "Unable to Save Staged Clipboard",
            f"Could not write temporary staging file {CLIP_FILE}: {e}",
            "Verify your Mac's startup disk is not full and /tmp is writable, then try again.",
        )
        return 1

    beep("Pop")
    verb = "COPY" if mode == "cp" else "VERIFIED MOVE"
    first_name = os.path.basename(clean[0].rstrip("/"))
    if len(clean) == 1:
        msg = f"Staged for {verb}: {first_name} (press ⌃⌘V in target folder)"
    else:
        msg = f"Staged {len(clean)} items for {verb} ({first_name}, …) — press ⌃⌘V"
    notify(f"Ultracopier {'Copy' if mode == 'cp' else 'Move'}", msg)
    return 0


def ensure_ultracopier_running() -> tuple[bool, str]:
    if not os.path.exists(ULTRACOPIER_BIN) or not os.access(ULTRACOPIER_BIN, os.X_OK):
        return False, f"Ultracopier binary not found or not executable at: {ULTRACOPIER_BIN}"

    chk = subprocess.run(["pgrep", "-x", "Ultracopier"], stdout=subprocess.DEVNULL)
    if chk.returncode == 0:
        return True, ""

    launch = subprocess.run(["open", "-g", "-a", ULTRACOPIER_APP], capture_output=True, text=True)
    if launch.returncode != 0:
        return False, f"'open -a {ULTRACOPIER_APP}' failed: {launch.stderr.strip()}"

    for _ in range(20):
        time.sleep(0.2)
        if subprocess.run(["pgrep", "-x", "Ultracopier"], stdout=subprocess.DEVNULL).returncode == 0:
            time.sleep(0.8)
            return True, ""

    return False, "Ultracopier did not finish launching within 4 seconds."


def has_same_volume_collision(src: str, dst: str) -> bool:
    """Return True if moving src -> dst would overwrite an existing file or hit a type mismatch."""
    if not os.path.lexists(dst):
        return False
    if os.path.isdir(src) and not os.path.islink(src) and os.path.isdir(dst) and not os.path.islink(dst):
        try:
            entries = os.listdir(src)
        except OSError:
            return True
        for name in entries:
            if has_same_volume_collision(os.path.join(src, name), os.path.join(dst, name)):
                return True
        return False
    return True


def fast_move_same_volume(src: str, dst: str) -> int:
    """Instant same-volume atomic rename (merges collision-free directories bottom-up)."""
    if not os.path.lexists(dst):
        os.rename(src, dst)
        return 1
    moved_ops = 0
    for name in os.listdir(src):
        moved_ops += fast_move_same_volume(os.path.join(src, name), os.path.join(dst, name))
    os.rmdir(src)
    return moved_ops


def build_move_manifest(paths: list[str], dest: str) -> tuple[dict | None, list[str]]:
    files = []
    dirs = []
    errors = []

    def on_walk_error(err: OSError) -> None:
        errors.append(f"Unreadable directory: {err.filename} ({err.strerror})")

    for src in paths:
        src_clean = src.rstrip("/")
        base = os.path.basename(src_clean)
        if os.path.islink(src_clean):
            errors.append(f"Symbolic link cannot be hash-verified safely: {src_clean}")
            continue
        if os.path.isfile(src_clean):
            try:
                sz = os.path.getsize(src_clean)
            except OSError as e:
                errors.append(f"Cannot read size of {src_clean}: {e}")
                continue
            files.append({"src": src_clean, "dst": os.path.join(dest, base), "size": sz})
        elif os.path.isdir(src_clean):
            for dirpath, _, filenames in os.walk(src_clean, topdown=False, onerror=on_walk_error):
                dirs.append(dirpath)
                rel_dir = os.path.relpath(dirpath, src_clean)
                for fn in filenames:
                    sf = os.path.join(dirpath, fn)
                    if os.path.islink(sf):
                        errors.append(f"Symbolic link inside folder skipped: {sf}")
                        continue
                    if not os.path.isfile(sf):
                        continue
                    rel_f = fn if rel_dir == "." else os.path.join(rel_dir, fn)
                    try:
                        sz = os.path.getsize(sf)
                    except OSError as e:
                        errors.append(f"Cannot read size of {sf}: {e}")
                        continue
                    files.append({"src": sf, "dst": os.path.join(dest, base, rel_f), "size": sz})
        else:
            errors.append(f"Unsupported item type (not a regular file or folder): {src_clean}")

    manifest = {
        "dest": dest,
        "roots": paths,
        "files": files,
        "dirs": dirs,
        "created_ts": int(time.time()),
    }
    return manifest, errors


def ultracopier_open_paths() -> tuple[set[str], bool]:
    """Returns (opened_paths, ok)."""
    res = subprocess.run(["pgrep", "-x", "Ultracopier"], capture_output=True, text=True)
    pids = [p.strip() for p in res.stdout.splitlines() if p.strip()]
    if not pids:
        return set(), True
    lsof = subprocess.run(
        ["lsof", "-F", "n", "-p", ",".join(pids)],
        capture_output=True,
        text=True,
    )
    if lsof.returncode != 0 and not lsof.stdout:
        log(f"LSOF_WARN: rc={lsof.returncode} err={lsof.stderr.strip()}")
        return set(), False
    opened = set()
    for line in lsof.stdout.splitlines():
        if line.startswith("n/"):
            opened.add(line[1:])
    return opened, True


def verify_job(job_path: str) -> int:
    try:
        with open(job_path, "r", encoding="utf-8") as f:
            job = json.load(f)
    except Exception as e:
        show_error_dialog(
            "Verification Job Could Not Be Read",
            f"The move verification manifest ({job_path}) could not be opened or parsed: {e}",
            "Your source files were NOT deleted. Check the destination folder manually and retry the move.",
        )
        return 1

    files = job.get("files", [])
    dirs = job.get("dirs", [])
    dest = job.get("dest", "")
    roots = job.get("roots", [])
    dest_name = os.path.basename(dest.rstrip("/")) or dest
    dst_set = {item["dst"] for item in files}
    src_set = {item["src"] for item in files}
    deleted_srcs: set[str] = set(job.get("deleted_srcs", []))
    verified_not_deleted: set[str] = set(job.get("verified_not_deleted", []))

    job["pid"] = os.getpid()
    job["state"] = "waiting"
    job["reason"] = ""
    save_job_state(job_path, job)

    interrupted_sig: list[str] = []

    def _on_signal(signum: int, _frame: object) -> None:
        sig_name = signal.Signals(signum).name if signum in signal.Signals._value2member_map_ else f"SIG{signum}"
        interrupted_sig.append(sig_name)
        job["state"] = "interrupted"
        job["reason"] = f"Verifier stopped by {sig_name} before finishing post-copy delete"
        job["deleted_srcs"] = sorted(deleted_srcs)
        job["verified_not_deleted"] = sorted(verified_not_deleted)
        save_job_state(job_path, job)
        log(f"VERIFY_INTERRUPTED: {sig_name} ({len(deleted_srcs)}/{len(files)} deleted) -> {dest}")
        raise SystemExit(128 + signum)

    for _sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(_sig, _on_signal)
        except (ValueError, OSError):
            pass

    log(f"VERIFY_WAIT start (per-file streaming): {len(files)} file(s) -> {dest}")

    # Phase 1 + 2 (streaming per-file):
    # Wait for each individual file to finish copying (exact target size + closed by Ultracopier
    # for 2 consecutive polls), then immediately verify (exact byte size for < 2 MiB;
    # exact byte size + SHA-256 for >= 2 MiB) and delete that source file.
    verified = 0
    failed_items: list[str] = []
    unlink_errors: list[str] = []
    missing_items: list[str] = []
    rmdir_errors: list[str] = []

    processed_srcs: set[str] = set(deleted_srcs) | set(verified_not_deleted)
    failed_srcs: set[str] = set()
    ready_streaks: dict[str, int] = {}
    verify_started_logged = False

    def verify_one_item(item: dict, allow_missing_dst: bool = False) -> str:
        """Verify and delete a single file. Returns outcome tag."""
        nonlocal verified, verify_started_logged
        sf = item["src"]
        df = item["dst"]
        expected = item["size"]

        if sf in processed_srcs or sf in failed_srcs:
            return "skip"

        if not os.path.isfile(sf):
            deleted_srcs.add(sf)
            processed_srcs.add(sf)
            log(f"SKIP_NO_SRC: {sf}")
            return "skip_no_src"

        if not os.path.isfile(df):
            if not allow_missing_dst:
                return "wait"
            msg = f"Missing on destination: {os.path.basename(sf)}"
            missing_items.append(msg)
            failed_srcs.add(sf)
            log(f"KEEP_SRC_MISSING_DST: {sf} (missing {df})")
            return "missing"

        if not verify_started_logged:
            log(
                f"VERIFY_START: per-file checking {len(files)} file(s) "
                f"(exact name + byte size for <2 MiB, + 3-sample SHA-256 for >=2 MiB)"
            )
            verify_started_logged = True

        # Acquire lock per file so concurrent jobs don't thrash the same HDD
        try:
            lock_f = open(LOCK_FILE, "w", encoding="utf-8")
        except OSError as e:
            msg = f"Could not open lock file {LOCK_FILE} for {os.path.basename(sf)}: {e}"
            failed_items.append(msg)
            failed_srcs.add(sf)
            log(f"LOCK_ERR: {sf} -> {e}")
            return "lock_error"

        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            job["state"] = "verifying"
            save_job_state(job_path, job)

            if os.path.basename(sf) != os.path.basename(df):
                msg = f"Filename mismatch: {os.path.basename(sf)} != {os.path.basename(df)}"
                failed_items.append(msg)
                failed_srcs.add(sf)
                log(f"KEEP_SRC_NAME_MISMATCH: {sf} vs {df}")
                return "failed"

            try:
                s_sz = os.path.getsize(sf)
                d_sz = os.path.getsize(df)
            except OSError as e:
                msg = f"Stat error on {os.path.basename(sf)}: {e}"
                failed_items.append(msg)
                failed_srcs.add(sf)
                log(f"KEEP_SRC_STAT_ERR: {sf} -> {e}")
                return "failed"

            if s_sz != expected or d_sz != expected:
                msg = f"Size mismatch on {os.path.basename(sf)} (src={s_sz}, dst={d_sz}, expected={expected})"
                failed_items.append(msg)
                failed_srcs.add(sf)
                log(f"KEEP_SRC_SIZE_MISMATCH: {sf} (src={s_sz}, dst={d_sz}, expected={expected})")
                return "failed"

            # Exact name + byte size for small files (< 2 MiB); + 3-sample SHA-256 (start/mid/end) for >= 2 MiB
            if expected >= HASH_MIN_BYTES:
                try:
                    s_hash = sample_sha256_file(sf, expected)
                    d_hash = sample_sha256_file(df, expected)
                except OSError as e:
                    msg = f"Read/hash error on {os.path.basename(sf)}: {e}"
                    failed_items.append(msg)
                    failed_srcs.add(sf)
                    log(f"KEEP_SRC_HASH_ERR: {sf} -> {e}")
                    return "failed"

                if s_hash != d_hash:
                    msg = f"3-sample SHA-256 mismatch on {os.path.basename(sf)} (file corrupted during copy)"
                    failed_items.append(msg)
                    failed_srcs.add(sf)
                    log(f"KEEP_SRC_SHA256_MISMATCH: {sf} (src={s_hash} != dst={d_hash})")
                    return "failed"
                tag = "SIZE+SHA256_OK" if expected <= 3 * SAMPLE_CHUNK_SIZE else "NAME+SIZE+3SAMPLE_OK"
                check_note = f"{tag} ({s_hash[:12]}…)"
            else:
                check_note = f"NAME+SIZE_OK ({expected} bytes, <2MiB skip hash)"

            # Verified -> safe to delete source file immediately!
            ok_del, del_err = try_unlink_file(sf)
            if ok_del:
                verified += 1
                deleted_srcs.add(sf)
                processed_srcs.add(sf)
                job["deleted_srcs"] = sorted(deleted_srcs)
                save_job_state(job_path, job)
                log(f"{check_note} DELETED_SRC: {sf}")
                return "deleted"
            else:
                verified_not_deleted.add(sf)
                processed_srcs.add(sf)
                job["verified_not_deleted"] = sorted(verified_not_deleted)
                save_job_state(job_path, job)
                msg = f"Verified OK but could not delete {os.path.basename(sf)}: {del_err}"
                unlink_errors.append(msg)
                log(f"UNLINK_ERR: {sf} -> {del_err}")
                return "unlink_err"
        finally:
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
                lock_f.close()
            except OSError:
                pass

    start_t = time.time()
    stalled_streak = 0
    last_dst_bytes = -1
    timed_out = True
    idle_stopped = False

    while time.time() - start_t < 86400:  # 24h ceiling
        opened, lsof_ok = ultracopier_open_paths()
        pending_items = [it for it in files if it["src"] not in processed_srcs and it["src"] not in failed_srcs]
        if not pending_items:
            timed_out = False
            break

        job_open = (not lsof_ok) or any((p in dst_set or p in src_set) for p in opened)
        cur_dst_bytes = 0
        made_progress = False
        remaining_after_pass = 0

        for item in pending_items:
            sf = item["src"]
            dp = item["dst"]
            if not os.path.isfile(sf):
                verify_one_item(item, allow_missing_dst=True)
                made_progress = True
                continue

            sz = -1
            if os.path.isfile(dp):
                try:
                    sz = os.path.getsize(dp)
                except OSError:
                    sz = -1
                if sz >= 0:
                    cur_dst_bytes += sz

            file_open = (not lsof_ok) or (sf in opened) or (dp in opened)
            if sz == item["size"] and not file_open:
                streak = ready_streaks.get(sf, 0) + 1
                ready_streaks[sf] = streak
                if streak >= 2:
                    outcome = verify_one_item(item, allow_missing_dst=False)
                    if outcome != "wait":
                        made_progress = True
                        # Re-check open handles on next iteration so we don't delete something
                        # Ultracopier just reopened during the hash pass.
                        continue
            else:
                ready_streaks[sf] = 0
            remaining_after_pass += 1

        if remaining_after_pass == 0:
            timed_out = False
            break

        if made_progress:
            stalled_streak = 0
            last_dst_bytes = cur_dst_bytes
            if job["state"] != "waiting":
                job["state"] = "waiting"
                save_job_state(job_path, job)
            continue

        if job["state"] != "waiting":
            job["state"] = "waiting"
            save_job_state(job_path, job)

        # Detect cancelled/incomplete transfer after grace period (15s)
        if not job_open and cur_dst_bytes == last_dst_bytes and (time.time() - start_t) >= 15:
            stalled_streak += 1
            if stalled_streak >= 10:  # 30s completely idle & no open handles
                log(
                    f"VERIFY_IDLE_STOP: {len(processed_srcs)}/{len(files)} file(s) already processed; "
                    f"verifying any remaining completed files and keeping incomplete ones on source."
                )
                idle_stopped = True
                timed_out = False
                break
        else:
            stalled_streak = 0

        last_dst_bytes = cur_dst_bytes
        time.sleep(3)

    if timed_out:
        job["state"] = "timed_out"
        job["reason"] = "Transfer did not finish within 24 hours"
        save_job_state(job_path, job)
        remaining = [it for it in files if os.path.isfile(it["src"])]
        show_post_delete_dialog(
            "Verification Timed Out (24 Hours)",
            f"The move to '{dest_name}' did not finish within 24 hours, so remaining post-copy deletes were skipped.\n\n"
            f"• Total files in move: {len(files)}\n"
            f"• Verified & deleted: {verified}\n"
            f"• Still left in source folder: {len(remaining)}",
            f"Remaining source files were NOT deleted automatically.\nLog: {LOG_FILE}",
            remaining,
            dirs,
            dest,
            roots,
            verified_not_deleted,
            job_path=job_path,
        )
        return 1

    # Final pass for any remaining unprocessed files (e.g., completed right before idle_stopped)
    for item in files:
        if item["src"] not in processed_srcs and item["src"] not in failed_srcs:
            verify_one_item(item, allow_missing_dst=True)

    # Remove ONLY genuinely empty source directories (bottom-up)
    clean_success = False
    if not failed_items and not missing_items and not unlink_errors:
        for d in dirs:
            if os.path.isdir(d):
                try:
                    os.rmdir(d)
                except OSError as e:
                    rmdir_errors.append(f"{d}: {e.strerror}")
                    log(f"RMDIR_WARN: {d} -> {e}")
        if not rmdir_errors:
            clean_success = True

    if clean_success:
        remove_job_file(job_path)

    log(
        f"VERIFY_DONE: verified={verified}, unlink_err={len(unlink_errors)}, failed={len(failed_items)}, "
        f"incomplete={len(missing_items)}, rmdir_warn={len(rmdir_errors)} -> {dest}"
    )

    if clean_success:
        notify("Ultracopier Verified Move", f"✓ Verified & moved {verified} file(s) → {dest_name}")
        return 0

    remaining_items = [it for it in files if os.path.isfile(it["src"])]
    all_issues = (
        unlink_errors
        + failed_items
        + missing_items
        + [f"Could not remove folder: {r}" for r in rmdir_errors]
    )
    preview = "\n".join(f"• {x}" for x in all_issues[:8])
    if len(all_issues) > 8:
        preview += f"\n• … and {len(all_issues) - 8} more (see {LOG_FILE})"

    counts_block = (
        f"• Total files in move: {len(files)}\n"
        f"• Verified & deleted: {verified}\n"
        f"• Still left in source folder: {len(remaining_items)}"
    )
    if unlink_errors:
        counts_block += f"\n• Verified OK, but delete failed (locked/permissions): {len(unlink_errors)}"
    if failed_items:
        counts_block += f"\n• Failed name/size/3-sample hash verification: {len(failed_items)}"
    if missing_items:
        counts_block += f"\n• Missing on destination (copy stopped early): {len(missing_items)}"
    if rmdir_errors:
        counts_block += f"\n• Source folder(s) could not be removed: {len(rmdir_errors)}"

    if unlink_errors and not failed_items and not missing_items:
        dlg_title = "Post-Copy Delete Failed"
        what_happened = (
            f"All copied files passed verification to '{dest_name}', but {len(unlink_errors)} source file(s) "
            f"could not be deleted (e.g., locked by Finder/Spotlight or read-only permissions).\n\n{counts_block}"
        )
    elif failed_items:
        dlg_title = "Move Integrity Check Failed — Sources Kept"
        what_happened = (
            f"{len(failed_items)} file(s) failed name/size/3-sample hash verification to '{dest_name}', "
            f"so post-copy deletion was skipped for those files to prevent data loss.\n\n{counts_block}"
        )
    elif missing_items:
        dlg_title = "Move Incomplete — Post-Copy Delete Skipped"
        stop_note = " (transfer went idle before finishing)" if idle_stopped else ""
        what_happened = (
            f"The transfer to '{dest_name}' stopped before {len(missing_items)} file(s) finished copying{stop_note}. "
            f"Unfinished source files were KEPT safely.\n\n{counts_block}"
        )
    else:
        dlg_title = "Source Folder Cleanup Warning"
        what_happened = (
            f"All {verified} file(s) passed verification and were deleted from source, "
            f"but {len(rmdir_errors)} source folder(s) could not be removed (may contain hidden/locked files).\n\n{counts_block}"
        )

    job["state"] = "pending_action"
    job["reason"] = dlg_title
    save_job_state(job_path, job)

    show_post_delete_dialog(
        dlg_title,
        what_happened,
        f"What happened:\n{preview}\n\nLog: {LOG_FILE}",
        remaining_items,
        dirs,
        dest,
        roots,
        verified_not_deleted,
        job_path=job_path,
    )
    return 1


def paste(override_dest: str | None = None) -> int:
    if not os.path.exists(CLIP_FILE):
        show_error_dialog(
            "Nothing Staged to Paste",
            "No files or folders have been staged for Ultracopier yet.",
            "Select file(s) or folder(s) in Finder and press ⌃⌘C (Copy) or ⌃⌘X (Move), then open the destination folder and press ⌃⌘V.",
        )
        return 1

    try:
        with open(CLIP_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        show_error_dialog(
            "Staged Clipboard File Corrupted",
            f"Could not read {CLIP_FILE}: {e}",
            "Re-select your file(s) in Finder and press ⌃⌘C (Copy) or ⌃⌘X (Move) again.",
        )
        return 1

    mode = data.get("mode")
    raw_paths = data.get("paths", [])
    if mode not in ("cp", "mv") or not raw_paths:
        show_error_dialog(
            "Invalid Staged Clipboard Data",
            f"The staged clipboard had an invalid mode ({mode!r}) or empty file list.",
            "Re-select your file(s) in Finder and press ⌃⌘C or ⌃⌘X again.",
        )
        return 1

    missing_srcs = [p for p in raw_paths if not os.path.exists(p)]
    if missing_srcs:
        show_error_dialog(
            "Staged Source Item(s) Missing",
            "One or more staged source files/folders no longer exist (or their external drive was disconnected).",
            "Reconnect the source drive or re-select the files in Finder and press ⌃⌘C / ⌃⌘X again.",
            "\n".join(f"• {p}" for p in missing_srcs[:10]),
        )
        return 1

    paths = raw_paths

    if override_dest:
        dest = override_dest
        if not os.path.isdir(dest):
            show_error_dialog(
                "Invalid Destination Folder",
                f"Destination path is not an existing directory: {dest}",
                "Verify the destination drive is mounted and the folder exists.",
            )
            return 1
    else:
        dest, err_code, err_detail = get_finder_target()
        if err_code == "AUTOMATION_DENIED":
            show_error_dialog(
                "Finder Automation Permission Denied",
                "macOS blocked this shortcut from reading the active Finder destination folder (-1743).",
                "Open System Settings → Privacy & Security → Automation, enable Finder access for Automator / WorkflowServiceRunner (or System Events), then press ⌃⌘V again.",
                err_detail or "",
            )
            return 1
        if not dest:
            if err_code == "TARGET_NOT_WRITABLE":
                show_error_dialog(
                    "Destination Folder Is Read-Only",
                    err_detail or "The destination folder is not writable.",
                    "Check drive mount permissions (e.g. NTFS read-only drive) or choose a writable destination folder in Finder.",
                )
            else:
                show_error_dialog(
                    "Invalid Finder Destination Window",
                    "The frontmost Finder window is not a writable disk folder (for example: Recents, Search, or AirDrop).",
                    "Open a normal folder on your Mac or an external drive in Finder, then press ⌃⌘V.",
                    err_detail or "",
                )
            return 1

    if mode == "mv":
        dest_real = os.path.realpath(dest)
        for p in paths:
            p_real = os.path.realpath(p)
            if os.path.dirname(p_real) == dest_real or dest_real == p_real or dest_real.startswith(p_real + os.sep):
                show_error_dialog(
                    "Invalid Move Destination",
                    f"Cannot move '{os.path.basename(p)}' into the same folder or into a subfolder of itself.",
                    "Open a different destination folder in Finder and press ⌃⌘V.",
                    f"Source: {p_real}\nDestination: {dest_real}",
                )
                return 1

    ok, launch_err = ensure_ultracopier_running()
    if not ok:
        show_error_dialog(
            "Ultracopier Failed to Launch",
            launch_err,
            "Make sure /Applications/Ultracopier.app is installed and opens normally when clicked, then press ⌃⌘V again.",
        )
        return 1

    dest_name = os.path.basename(dest.rstrip("/")) or dest

    if mode == "cp":
        try:
            subprocess.Popen(
                [ULTRACOPIER_BIN, "cp", *paths, dest],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as e:
            show_error_dialog(
                "Failed to Start Ultracopier Copy",
                f"Could not execute Ultracopier CLI: {e}",
                "Verify /Applications/Ultracopier.app is intact and try again.",
            )
            return 1
        beep("Pop")
        notify("Ultracopier Copy", f"Copying {len(paths)} item(s) → {dest_name}")
        return 0

    # SAME-VOLUME INSTANT MOVE FAST-PATH:
    # When source and destination are on the same filesystem (same st_dev) and have no file
    # collisions, use atomic os.rename() instead of physically copying + hashing on the same disk.
    dest_dev = os.stat(dest).st_dev
    fast_paths: list[str] = []
    verified_paths: list[str] = []
    for p in paths:
        src_clean = p.rstrip("/")
        dst_item = os.path.join(dest, os.path.basename(src_clean))
        try:
            same_dev = (os.lstat(src_clean).st_dev == dest_dev)
        except OSError:
            same_dev = False
        if same_dev and not has_same_volume_collision(src_clean, dst_item):
            fast_paths.append(src_clean)
        else:
            verified_paths.append(p)

    if fast_paths:
        fast_errors: list[str] = []
        fast_moved = 0
        for src_clean in fast_paths:
            dst_item = os.path.join(dest, os.path.basename(src_clean))
            try:
                fast_move_same_volume(src_clean, dst_item)
                fast_moved += 1
                log(f"INSTANT_SAME_VOLUME_MOVE: {src_clean} -> {dst_item}")
            except OSError as e:
                fast_errors.append(f"{os.path.basename(src_clean)}: {e}")
                log(f"INSTANT_MOVE_ERR: {src_clean} -> {dst_item}: {e}")
        if fast_errors:
            show_error_dialog(
                "Same-Drive Instant Move Error",
                f"Failed to rename {len(fast_errors)} item(s) on the same drive.",
                "Check folder permissions or open files and try again.",
                "\n".join(f"• {e}" for e in fast_errors[:10]),
            )
            return 1
        if not verified_paths:
            try:
                os.remove(CLIP_FILE)
            except OSError:
                pass
            beep("Pop")
            notify("Ultracopier Instant Move", f"✓ Moved {fast_moved} item(s) → {dest_name} (same drive)")
            return 0
        paths = verified_paths

    # SAFE VERIFIED MOVE (cross-volume or colliding items):
    # 1) Snapshot file manifest BEFORE copying
    manifest, manifest_errors = build_move_manifest(paths, dest)
    if manifest_errors:
        show_error_dialog(
            "Pre-Move Integrity Manifest Error",
            "One or more source items could not be read or verified safely before starting the move, so the move was aborted.",
            "Fix permissions or exclude unreadable items/symlinks, then try again.",
            "\n".join(f"• {e}" for e in manifest_errors[:10]),
        )
        return 1

    if not manifest["files"]:
        show_error_dialog(
            "No Regular Files to Move",
            "The selected folder(s) contain 0 regular files to verify and move.",
            "Move empty folders directly in Finder or select folders containing files.",
        )
        return 1

    os.makedirs(JOBS_DIR, exist_ok=True)
    job_file = os.path.join(JOBS_DIR, f"job_{int(time.time())}_{os.getpid()}.json")
    manifest["state"] = "queued"
    manifest["deleted_srcs"] = []
    manifest["verified_not_deleted"] = []
    try:
        save_job_state(job_file, manifest)
    except OSError as e:
        show_error_dialog(
            "Unable to Create Verification Manifest",
            f"Could not write {job_file}: {e}",
            "Ensure ~/.local/state is writable and startup disk has free space, then retry.",
        )
        return 1

    # 2) Run Ultracopier in VerifiedMove mode (vmv: copies safely without deleting sources,
    #    while displaying "Verified Move" in the window title and Transfer History!)
    try:
        subprocess.Popen(
            [ULTRACOPIER_BIN, "vmv", *paths, dest],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as e:
        remove_job_file(job_file)
        show_error_dialog(
            "Failed to Start Ultracopier Transfer",
            f"Could not execute Ultracopier CLI for verified move: {e}",
            "Verify /Applications/Ultracopier.app is intact and try again.",
        )
        return 1

    # 3) Spawn detached verifier wrapped in caffeinate -ims
    try:
        subprocess.Popen(
            ["/usr/bin/caffeinate", "-ims", "/usr/bin/python3", os.path.abspath(__file__), "verify", job_file],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as e:
        manifest["state"] = "launch_failed"
        manifest["reason"] = f"Background verifier failed to launch: {e}"
        save_job_state(job_file, manifest)
        show_post_delete_dialog(
            "Post-Copy Delete Did Not Start",
            f"Ultracopier copy to '{dest_name}' started, but the background verification & delete script failed to launch ({e}).\n\n"
            f"• Total files in move: {len(manifest['files'])}\n"
            f"• Source files will NOT be deleted automatically.",
            "Wait for Ultracopier to finish copying, then click 'Delete Source Files' (which verifies SHA-256 first) or 'Open Source Folder'.",
            manifest["files"],
            manifest["dirs"],
            dest,
            manifest["roots"],
            set(),
            job_path=job_file,
        )
        return 1

    try:
        os.remove(CLIP_FILE)
    except OSError:
        pass

    beep("Pop")
    notify(
        "Ultracopier Verified Move",
        f"Copying {len(manifest['files'])} file(s) → {dest_name} (each file deleted right after verification)",
    )
    return 0


def main() -> int:
    try:
        if len(sys.argv) < 2:
            show_error_dialog(
                "Invalid Invocation",
                "ultracopier-clip.py was called with no command arguments.",
                "Invoke via the Finder shortcuts (⌃⌘C, ⌃⌘X, ⌃⌘V) or pass: stage-finder <cp|mv> | paste | verify <job.json>.",
            )
            return 2

        cmd = sys.argv[1]
        if cmd == "stage" and len(sys.argv) >= 4 and sys.argv[2] in ("cp", "mv"):
            spawn_pending_check_async()
            return stage(sys.argv[2], sys.argv[3:])
        if cmd == "stage-finder" and len(sys.argv) == 3 and sys.argv[2] in ("cp", "mv"):
            spawn_pending_check_async()
            paths, err_code, err_detail = get_finder_selection()
            return stage(sys.argv[2], paths, err_code, err_detail)
        if cmd == "paste":
            spawn_pending_check_async()
            override = sys.argv[2] if len(sys.argv) >= 3 else None
            return paste(override)
        if cmd == "verify" and len(sys.argv) == 3:
            return verify_job(sys.argv[2])
        if cmd == "check-pending":
            return 0 if check_pending_jobs() >= 0 else 1

        show_error_dialog(
            "Unknown Command Arguments",
            f"Received unrecognized arguments: {' '.join(sys.argv[1:])}",
            "Reinstall or inspect the Quick Actions in ~/Library/Services/Ultracopier *.workflow.",
        )
        return 2
    except Exception as exc:
        tb = traceback.format_exc()
        show_error_dialog(
            f"Unexpected Exception ({type(exc).__name__})",
            str(exc) or f"An unhandled {type(exc).__name__} occurred.",
            "Click 'Copy' to copy the full error report and share it for debugging. No source files were deleted.",
            tb,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
