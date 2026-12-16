"""Task queue model, registry, and helpers."""
import hashlib
import json
import datetime
import logging
import os
from collections import namedtuple
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
import media
import titles as titles_lib
import titledb
from containers import compression
from containers import container
from containers import nacp
from containers import verification as verification_lib
from constants import COMPRESS_EXT, DECOMPRESS_EXT
from db import (
    db, Task, Files, Apps, IgnoredEvent, Libraries, Titles, get_library_id, get_library_path, get_library_file_paths,
    get_libraries, library_available, unavailable_library_at, add_title_id_in_db, get_title_id_db_id, add_file_to_app,
    file_exists_in_db, update_file_path, delete_file_by_filepath,
    delete_files_under_dir, add_ignored_event, pop_ignored_event,
    add_temp_file, remove_temp_file, claim_temp_file, get_temp_file_paths, purge_temp_files,
    set_library_scan_time, remove_missing_files_from_db,
    remove_file_from_apps, reset_file_identification, reset_file_verification, create_file,
    verification_status,
    upsert_media, get_title_media, delete_media_slots, get_extract_version,
)
from settings import get_settings, local_media_enabled, organizer_layout
from utils import interval_string_to_timedelta, delete_empty_folders, human_size, path_is_within
from library import (
    add_missing_apps_for_title, update_title_flags,
    add_missing_apps_to_db, update_titles, organize_file,
    files_with_free_base_name, delete_library_file, duplicate_files, outdated_update_files,
)

logger = logging.getLogger('main')

# How long to wait before retrying a titledb update that failed to reach the release
TITLEDB_RETRY_DELAY = datetime.timedelta(hours=1)
MAINTENANCE_THROTTLE = datetime.timedelta(seconds=30)

# --- Task Registry ---
TASK_REGISTRY = {}
TASK_CONTINUATIONS = {}
TASK_CLEANUP = {}
TASK_GROUPS = {}  # task_name -> concurrency-group name
# Groups whose limit is a correctness requirement, not a tuning knob: never read from settings.
FIXED_GROUP_LIMITS = {'maintenance': 1}


def register_task(name, group=None):
    """Register a callable as a named task. `group` assigns it to a concurrency group whose
    parallelism is capped by worker.group_limits."""
    def decorator(func):
        TASK_REGISTRY[name] = func
        if group:
            TASK_GROUPS[name] = group
        return func
    return decorator


def blocked_task_names(running_task_names):
    """Task names that must not be claimed right now because their concurrency group is already
    at its configured limit, given the task_names currently running."""
    limits = {**get_settings().get('worker', {}).get('group_limits', {}), **FIXED_GROUP_LIMITS}
    running_per_group = {}
    for name in running_task_names:
        group = TASK_GROUPS.get(name)
        if group is not None:
            running_per_group[group] = running_per_group.get(group, 0) + 1
    full = {g for g, limit in limits.items() if running_per_group.get(g, 0) >= limit}
    return {name for name, group in TASK_GROUPS.items() if group in full}


def register_continuation(task_name):
    """Register a function to call when all children of a parent task complete."""
    def decorator(func):
        TASK_CONTINUATIONS[task_name] = func
        return func
    return decorator


def register_cleanup(task_name):
    """Register a function to call when a running task is cancelled.

    Receives the task's input_data as kwargs. Should be idempotent — the task
    may have been killed at any point, so any intermediate state (temp files,
    partial output) should be removed if present and ignored otherwise.
    """
    def decorator(func):
        TASK_CLEANUP[task_name] = func
        return func
    return decorator


def get_registered_task(name):
    return TASK_REGISTRY.get(name)


# --- Display names ---
def register_display(task_name):
    """Register a function building a task's human-readable label from its input kwargs."""
    def decorator(func):
        TASK_DISPLAY[task_name] = func
        return func
    return decorator


def _file_label(file_id=None, **kwargs):
    """Basename for a file task.

    A caller listing many tasks resolves the path in its own query and passes it in -
    including as None for a file that is gone, which is why the key being *present*
    is what suppresses the lookup here. Only the enqueue path, one task at a time,
    arrives without it.
    """
    if 'filepath' in kwargs:
        filepath = kwargs['filepath']
    else:
        file_obj = db.session.get(Files, file_id)
        filepath = file_obj.filepath if file_obj else None
    return os.path.basename(filepath) if filepath else f'file #{file_id}'


TASK_DISPLAY = {
    'startup': lambda **kw: 'Startup',
    'update_titledb': lambda **kw: 'Update TitleDB',
    'scan_libraries': lambda **kw: 'Scan all libraries',
    'scan_library': lambda library_path, **kw: f'Scan {library_path}',
    'add_file': lambda filepath, **kw: f'Add {os.path.basename(filepath)}',
    'process_file': lambda **kw: f'Process {_file_label(**kw)}',
    'process_library': lambda **kw: 'Process library files',
    'library_maintenance': lambda library_path=None, **kw: (
        f'Maintain {library_path}' if library_path else 'Library maintenance'),
    'add_missing_apps_for_title': lambda title_id, **kw: f'Add missing content for {title_id}',
    'update_titles_for_title': lambda title_id, **kw: f'Update title {title_id}',
    'verify_file': lambda **kw: f'Verify {_file_label(**kw)}',
    'compress_file': lambda **kw: f'Compress {_file_label(**kw)}',
    'decompress_file': lambda **kw: f'Decompress {_file_label(**kw)}',
    'add_missing_apps': lambda **kw: 'Add missing content',
    'remove_missing_files': lambda **kw: 'Remove missing files',
    'update_titles': lambda **kw: 'Update titles',
    'download_media': lambda **kw: 'Download title artwork',
    'download_title_media': lambda title_id, **kw: f'Download artwork for {title_id}',
    'remove_library': lambda library_path, **kw: f'Remove library {library_path}',
    'handle_file_added': lambda filepath, **kw: f'New file {os.path.basename(filepath)}',
    'handle_file_moved': lambda src_path, dest_path, **kw: (
        f'Moved {os.path.basename(src_path)} to {os.path.basename(dest_path)}'),
    'handle_file_deleted': lambda filepath, **kw: f'Deleted {os.path.basename(filepath)}',
    'handle_dir_deleted': lambda dirpath, **kw: f'Deleted folder {os.path.basename(dirpath)}',
    'delete_file': lambda filepath, **kw: f'Delete {os.path.basename(filepath)}',
    'remove_duplicates': lambda files, **kw: f'Remove {len(files)} duplicate file(s)',
    'remove_outdated_updates': lambda files, **kw: f'Remove {len(files)} outdated update(s)',
}


def task_display_name(task_name, input_data):
    """Human-readable label for a task, falling back to the humanised task name.

    input_json is persisted data that can outlive a change to a task's arguments, so a
    label that no longer builds must never break enqueueing, the worker loop or the UI.
    """
    build = TASK_DISPLAY.get(task_name)
    if build:
        try:
            return build(**(input_data or {}))
        except Exception as e:
            logger.debug(f"Could not build display name for '{task_name}': {e}")
    return task_name.replace('_', ' ').capitalize()


# --- Progress ---
_current_task_id = None


def _task_progress(task_id):
    """Return a callback that writes live percent to a task row, or None outside a task."""
    if task_id is None:
        return None
    engine = db.engine
    logged = [-1]

    def report(pct):
        connection = engine.raw_connection()
        try:
            cursor = connection.cursor()
            cursor.execute("UPDATE tasks SET completion_pct = ? WHERE id = ? AND status = 'running'",
                           (pct, task_id))
            connection.commit()
        finally:
            connection.close()
        if pct // 5 != logged[0]:
            logged[0] = pct // 5
            logger.debug(f"Task {task_id} progress: {pct}%")

    return report

# --- Child task helpers ---
def create_child_task(parent_id, task_name, input_data=None):
    """Create a child task, deduped against existing active children of the same parent."""
    if task_name not in TASK_REGISTRY:
        raise ValueError(f"Unknown task: {task_name}")
    input_data = input_data or {}
    input_json = json.dumps(input_data, sort_keys=True)
    input_hash = compute_input_hash(input_data)
    now = datetime.datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')

    connection = db.engine.raw_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute(
            "SELECT id FROM tasks WHERE parent_id = ? AND task_name = ? AND input_hash = ? "
            "AND status IN ('pending', 'running', 'waiting_for_children', 'completed') LIMIT 1",
            (parent_id, task_name, input_hash)
        )
        row = cursor.fetchone()
        if row:
            connection.commit()
            return row[0]
        cursor.execute(
            "INSERT INTO tasks (parent_id, task_name, status, completion_pct, input_json, input_hash, created_at) "
            "VALUES (?, ?, 'pending', 0, ?, ?, ?)",
            (parent_id, task_name, input_json, input_hash, now)
        )
        child_id = cursor.lastrowid
        # logger.debug(f"Enqueued task child '{task_name}' (id={child_id}) of parent_id={parent_id}")
        connection.commit()
        return child_id
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def enqueue_or_child(task_name, input_data=None):
    """Create as child of the running task, or top-level if called outside a task."""
    if _current_task_id is not None:
        return create_child_task(_current_task_id, task_name, input_data)
    return enqueue_task(task_name, input_data)[0].id


def set_waiting_for_children():
    """Mark the current task as waiting for its children to complete."""
    task = db.session.get(Task, _current_task_id)
    task.status = 'waiting_for_children'
    task.worker_id = None
    db.session.commit()


def on_task_completed(task_id, parent_id):
    """Called by the worker after any task completes. Updates parent progress and checks for completion."""
    if not parent_id:
        return
    _try_complete_parent(parent_id)


def _try_complete_parent(parent_id):
    """Atomically update parent progress and complete if all children are done."""
    connection = db.engine.raw_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute("SELECT status, task_name, input_json, parent_id FROM tasks WHERE id = ?", (parent_id,))
        row = cursor.fetchone()
        if not row or row[0] != 'waiting_for_children':
            connection.commit()
            return
        grandparent_id = row[3]

        # Count children atomically under the lock
        cursor.execute("SELECT COUNT(*) FROM tasks WHERE parent_id = ?", (parent_id,))
        total = cursor.fetchone()[0]
        cursor.execute(
            "SELECT COUNT(*) FROM tasks WHERE parent_id = ? AND status IN ('completed', 'failed')",
            (parent_id,)
        )
        done = cursor.fetchone()[0]
        pct = int(done * 100 / total) if total else 0

        if done < total:
            cursor.execute("UPDATE tasks SET completion_pct = ? WHERE id = ?", (pct, parent_id))
            connection.commit()
            return

        # All children done — mark parent complete
        now = datetime.datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute(
            "UPDATE tasks SET status = 'completed', completion_pct = 100, exit_code = 0, completed_at = ? WHERE id = ?",
            (now, parent_id)
        )
        connection.commit()

        # Run continuation outside the transaction
        task_name = row[1]
        continuation = TASK_CONTINUATIONS.get(task_name)
        if continuation:
            input_data = json.loads(row[2])
            continuation(**input_data)

        # Delete parent and its children
        Task.query.filter_by(parent_id=parent_id).delete()
        Task.query.filter_by(id=parent_id).delete()
        db.session.commit()

        # Propagate completion up the chain
        if grandparent_id:
            _try_complete_parent(grandparent_id)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


# --- Cancellation ---

def _cancel_atomic(task_id, removable=('pending', 'running', 'waiting_for_children')):
    """Delete the task and any pending descendants under one transaction.
    Running descendants are orphaned (parent_id=NULL) so they finish naturally
    and self-delete on completion. Waiting descendants are recursed into.

    `removable` is which statuses may be taken out, so cancelling (live work) and
    dismissing (a failed row) share one transaction and one set of descendant rules.
    """
    connection = db.engine.raw_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute(
            "SELECT status, task_name, input_json, parent_id, worker_id FROM tasks WHERE id = ?",
            (task_id,)
        )
        row = cursor.fetchone()
        if not row:
            connection.commit()
            return False, None, None, None, None
        status, task_name, input_json, parent_id, worker_id = row
        if status not in removable:
            connection.commit()
            return False, None, None, None, None

        running_worker_id = worker_id if status == 'running' else None
        cancelled_task_name = task_name if status == 'running' else None
        cancelled_input_json = input_json if status == 'running' else None

        def _walk(pid):
            cursor.execute("SELECT id, status FROM tasks WHERE parent_id = ?", (pid,))
            for child_id, child_status in cursor.fetchall():
                if child_status == 'pending':
                    cursor.execute("DELETE FROM tasks WHERE id = ?", (child_id,))
                elif child_status == 'running':
                    cursor.execute("UPDATE tasks SET parent_id = NULL WHERE id = ?", (child_id,))
                elif child_status == 'waiting_for_children':
                    _walk(child_id)
                    cursor.execute("DELETE FROM tasks WHERE id = ?", (child_id,))

        if status == 'waiting_for_children':
            _walk(task_id)

        cursor.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        connection.commit()
        return True, parent_id, running_worker_id, cancelled_task_name, cancelled_input_json
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def cancel_task(task_id):
    """Cancel a task. Returns True if cancelled, False if not found or already terminal.

    - pending: deleted.
    - running: worker is restarted (mid-task termination), cleanup hook runs.
    - waiting_for_children: pending descendants deleted, running descendants
      orphaned (allowed to finish), parent deleted.
    """
    found, parent_id, worker_id, task_name, input_json = _cancel_atomic(task_id)
    if not found:
        return False

    if worker_id is not None:
        import app as app_mod
        if app_mod.pool is not None:
            app_mod.pool.restart_worker(worker_id)

    if task_name is not None:
        _run_cleanup_hook(task_name, input_json)

    if parent_id:
        _try_complete_parent(parent_id)
    return True


def dismiss_task(task_id):
    """Remove a failed task. Returns True if a row was removed, False otherwise.

    Failed tasks are kept on purpose so a failure is not lost between page loads, which
    makes this the only way to clear one. Nothing is running by definition, so unlike
    cancel there is no worker to restart and no cleanup hook to run - the failure path
    in the worker already ran it.
    """
    found, parent_id, _worker_id, _task_name, _input_json = _cancel_atomic(
        task_id, removable=('failed',))
    if not found:
        return False
    if parent_id:
        _try_complete_parent(parent_id)
    return True


def purge_failed_tasks():
    """Remove every failed task. Returns how many were removed."""
    connection = db.engine.raw_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT id FROM tasks WHERE status = 'failed'")
        task_ids = [r[0] for r in cursor.fetchall()]
    finally:
        connection.close()
    # One at a time rather than a bulk DELETE: each has descendants to unpick and a
    # parent that may now be able to complete, which dismiss_task already handles.
    return sum(1 for task_id in task_ids if dismiss_task(task_id))


def _run_cleanup_hook(task_name, input_json):
    """Run a task's registered @register_cleanup hook (idempotent) if it has one."""
    cleanup = TASK_CLEANUP.get(task_name)
    if not cleanup:
        return
    input_data = json.loads(input_json) if input_json else {}
    try:
        cleanup(**input_data)
    except Exception as e:
        logger.error(f"Cleanup hook for task '{task_name}' failed: {e}")


def reap_worker_task(worker_id):
    """Fail and clean up the task a worker was running when it was stopped mid-task."""
    task = Task.query.filter_by(status='running', worker_id=worker_id).first()
    if task is None:
        return
    task_name, input_json, parent_id = task.task_name, task.input_json, task.parent_id
    task.status = 'failed'
    task.error_message = 'Interrupted by worker stop'
    task.exit_code = 1
    task.completed_at = datetime.datetime.utcnow()
    db.session.commit()
    logger.info(f"Reaped task {task.id} ({task_name}) from stopped worker {worker_id}")
    _run_cleanup_hook(task_name, input_json)
    if parent_id:
        _try_complete_parent(parent_id)


# --- Startup cleanup ---

def cleanup_tasks():
    """Startup cleanup: clear the pending queue and fail interrupted tasks."""
    # Remove completed tasks
    Task.query.filter_by(status='completed').delete()

    # Clear the entire pending queue
    Task.query.filter_by(status='pending').delete()

    # Mark running/waiting tasks as failed — they can't survive a restart
    stale = Task.query.filter(Task.status.in_(['running', 'waiting_for_children'])).all()
    for task in stale:
        task.status = 'failed'
        task.error_message = 'Interrupted by application restart'
        task.exit_code = 1
        task.completed_at = datetime.datetime.utcnow()
        logger.info(f"Reset stale task {task.id} ({task.task_name})")

    # The watcher is not running yet, so no mark from a previous run can ever be consumed
    IgnoredEvent.query.delete()
    db.session.commit()

    # Sweep leftover output from any (de)compression interrupted by the restart.
    purge_temp_files()


# --- Helpers ---

def compute_input_hash(input_data):
    canonical = json.dumps(input_data, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def enqueue_task(task_name, input_data=None, run_after=None):
    """Enqueue a task. Returns (task, created) — created is False if a duplicate exists."""
    if task_name not in TASK_REGISTRY:
        raise ValueError(f"Unknown task: {task_name}")

    input_data = input_data or {}
    input_hash = compute_input_hash(input_data)
    input_json = json.dumps(input_data, sort_keys=True)

    # Scheduled tasks only dedup against pending; immediate tasks dedup against running too
    if run_after:
        dedup_statuses = "('pending', 'waiting_for_children')"
    else:
        dedup_statuses = "('pending', 'running', 'waiting_for_children')"

    connection = db.engine.raw_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute(
            f"SELECT id FROM tasks WHERE task_name = ? AND input_hash = ? AND status IN {dedup_statuses}",
            (task_name, input_hash)
        )
        existing = cursor.fetchone()

        if existing:
            connection.commit()
            task = db.session.get(Task, existing[0])
            return task, False

        now = datetime.datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
        run_after_str = run_after.strftime('%Y-%m-%d %H:%M:%S') if run_after else None
        cursor.execute(
            "INSERT INTO tasks (task_name, status, completion_pct, input_json, input_hash, run_after, created_at) "
            "VALUES (?, 'pending', 0, ?, ?, ?, ?)",
            (task_name, input_json, input_hash, run_after_str, now)
        )
        new_id = cursor.lastrowid
        connection.commit()

        if run_after:
            local_run_after = run_after + (datetime.datetime.now() - datetime.datetime.utcnow())
            schedule_info = f", run_after={local_run_after.strftime('%Y-%m-%d %H:%M:%S')}"
        else:
            schedule_info = ""
        logger.debug(f"Enqueued task '{task_display_name(task_name, input_data)}' "
                     f"(id={new_id}{schedule_info})")
        task = db.session.get(Task, new_id)
        return task, True
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def update_scheduled_task(task_name, run_after):
    """Update run_after on a pending scheduled task, delete if None, or create if missing."""
    connection = db.engine.raw_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        if run_after is None:
            cursor.execute(
                "DELETE FROM tasks WHERE task_name = ? AND status = 'pending' AND run_after IS NOT NULL",
                (task_name,)
            )
            logger.debug(f"Deleted scheduled task '{task_name}' (disabled)")
        else:
            cursor.execute(
                "UPDATE tasks SET run_after = ? WHERE task_name = ? AND status = 'pending' AND run_after IS NOT NULL",
                (run_after.strftime('%Y-%m-%d %H:%M:%S'), task_name)
            )
            if cursor.rowcount == 0:
                # No existing scheduled task — create one
                now = datetime.datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
                input_hash = compute_input_hash({})
                cursor.execute(
                    "INSERT INTO tasks (task_name, status, completion_pct, input_json, input_hash, run_after, created_at) "
                    "VALUES (?, 'pending', 0, '{}', ?, ?, ?)",
                    (task_name, input_hash, run_after.strftime('%Y-%m-%d %H:%M:%S'), now)
                )
                local_ra = run_after + (datetime.datetime.now() - datetime.datetime.utcnow())
                logger.debug(f"Created scheduled task '{task_name}' run_after={local_ra.strftime('%Y-%m-%d %H:%M:%S')}")
            else:
                local_ra = run_after + (datetime.datetime.now() - datetime.datetime.utcnow())
                # logger.debug(f"Updated scheduled task '{task_name}' run_after={local_ra.strftime('%Y-%m-%d %H:%M:%S')}")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def get_task(task_id):
    return db.session.get(Task, task_id)



@register_task('startup')
def startup_task(**kwargs):
    """Startup task: resume interrupted per-file work, then kick off the titledb update."""
    # Enqueued here rather than only from update_titledb_task, whose network fetch can fail:
    # recovery of an interrupted pipeline must not wait for the next scheduled titledb run.
    enqueue_task('process_library')
    try:
        update_titledb_task()
    except Exception:
        # A retry is already scheduled; scanning must not be held hostage to the network
        logger.exception('titledb update failed at startup')
    scan_libraries_task()

# --- Periodic tasks ---
@register_task('update_titledb')
def update_titledb_task(**kwargs):
    settings = get_settings()
    try:
        titledb.update_titledb(settings)
        enqueue_task('process_library')
        add_missing_apps_to_db()
        update_titles()
        # Artwork URLs are per region/language, so this is the one place that runs after a
        # locale-driven rebuild as well as after a plain refresh.
        enqueue_task('download_media')
    except Exception:
        # Without this the chain simply stops: nothing re-enqueues a failed task, so a single
        # network blip would leave titledb frozen until the next restart.
        update_scheduled_task('update_titledb', datetime.datetime.utcnow() + TITLEDB_RETRY_DELAY)
        raise
    # Re-enqueue for next scheduled run
    interval_str = settings.get('scheduler', {}).get('titledb_update_interval', '12h')
    delta = interval_string_to_timedelta(interval_str)
    if delta:
        update_scheduled_task('update_titledb', datetime.datetime.utcnow() + delta)


# --- Scan pipeline ---
@register_task('scan_libraries')
def scan_libraries_task(**kwargs):
    """Scan all library paths for new files."""
    libraries = get_libraries()
    if not libraries:
        logger.info('No libraries to scan.')
        return
    for lib in libraries:
        enqueue_or_child('scan_library', {'library_path': lib.path})
    set_waiting_for_children()

@register_task('scan_library')
def scan_library_task(library_path, **kwargs):
    """Scan a library path for new files, creating a child task per file."""
    library = Libraries.query.filter_by(path=library_path).first()
    if library is None or not library_available(library):
        logger.warning(f'Library {library_path} is unavailable, skipping scan.')
        return
    library_id = library.id

    logger.info(f'Scanning library path {library_path} ...')
    _, files = titles_lib.get_dirs_and_files(library_path)
    skip = set(get_library_file_paths(library_id)) | get_temp_file_paths()
    new_files = [f for f in files if f not in skip]

    if not new_files:
        logger.info(f'No new files found in {library_path}.')
        _scan_library_done(library_path=library_path)
        return

    enqueued = 0
    for fp in new_files:
        new_file = _insert_file(library_path, library_id, fp)
        if new_file is not None:
            enqueue_or_child('process_file', {'file_id': new_file.id})
            enqueued += 1

    if enqueued:
        set_waiting_for_children()
    else:
        _scan_library_done(library_path=library_path)


@register_continuation('scan_library')
def _scan_library_done(library_path, **kwargs):
    set_library_scan_time(get_library_id(library_path))
    enqueue_task('remove_missing_files')


def _insert_file(library_path, library_id, filepath):
    """Read file info from disk and insert a Files row. Returns the row, or None on failure."""
    file_display = filepath.replace(library_path, "").lstrip("/")
    logger.info(f'Getting file info: {file_display}')
    file_info = titles_lib.get_file_info(filepath)
    if file_info is None:
        logger.error(f'Failed to get info for file: {file_display}')
        return None
    return create_file(library_id, filepath, file_info)


@register_task('add_file')
def add_file_task(library_path, filepath, **kwargs):
    """Add a single file to the library DB."""
    library_id = get_library_id(library_path)
    if filepath in get_library_file_paths(library_id):
        return

    new_file = _insert_file(library_path, library_id, filepath)
    if new_file is None:
        raise ValueError(f'Failed to add file: {filepath}')

    enqueue_task('process_file', {'file_id': new_file.id})


# --- Per-file pipeline ---
#
# Every stage a file can need, in the order it needs them. A stage either runs inline in
# the driver (`run`) or is delegated to a registered task (`task`) that re-drives the file
# when it finishes — delegation is what buys a concurrency group, a cancel hook and a
# progress bar, so it is reserved for the stages that want them.
Stage = namedtuple('Stage', 'name applies run task')


def _needs_identify(file, mgmt):
    """The per-file form of library.get_files_to_identify."""
    if not file.identified and not file.identification_attempts:
        return True
    return bool(titles_lib.Keys.keys_loaded) and file.identification_type == 'filename'


def _store_identification(file, identification, file_contents, error):
    """Record what a file was identified as and upsert its Apps/Titles."""
    identified_title_ids = []

    if file_contents and not error:
        title_ids = list(dict.fromkeys([c['title_id'] for c in file_contents]))
        for title_id in title_ids:
            add_title_id_in_db(title_id)

        nb_content = 0
        for file_content in file_contents:
            logger.info(f'Found content Title ID: {file_content["title_id"]} App ID: {file_content["app_id"]} Type: {file_content["type"]} Version: {file_content["version"]}')
            title_id_in_db = get_title_id_db_id(file_content["title_id"])

            # Atomic owned-OR upsert: on conflict, flip owned=True without
            # clobbering an existing row's title_id/app_type.
            stmt = sqlite_insert(Apps.__table__).values(
                app_id=file_content["app_id"],
                app_version=file_content["version"],
                app_type=file_content["type"],
                owned=True,
                title_id=title_id_in_db,
            ).on_conflict_do_update(
                index_elements=['app_id', 'app_version'],
                set_={'owned': True},
            )
            db.session.execute(stmt)
            db.session.commit()

            add_file_to_app(file_content["app_id"], file_content["version"], file.id)
            nb_content += 1

        if nb_content > 1:
            file.multicontent = True
        file.nb_content = nb_content
        file.identified = True
        identified_title_ids = title_ids
    else:
        logger.warning(f"Error identifying file {file.filename}: {error}")
        file.identification_error = error
        file.identified = False

    file.identification_type = identification
    file.identification_attempts += 1
    file.last_attempt = datetime.datetime.now()
    db.session.commit()

    for title_id in identified_title_ids:
        enqueue_task('add_missing_apps_for_title', {'title_id': title_id})


def _needs_extract(file, mgmt):
    return bool(titles_lib.Keys.keys_loaded) and file.identified and not file.metadata_extracted


def _store_metadata(file, contents):
    """File a container's own metadata as the 'extract' source."""
    for content in contents:
        Apps.query.filter_by(app_id=content['app_id'],
                             app_version=str(content['version'])).update(
            {'display_version': content['display_version']})
        stored_version = get_extract_version(content['title_id'])
        if stored_version is not None and content['version'] < stored_version:
            continue
        record = {'id': content['title_id'], 'name': content['name'],
                  'publisher': content['publisher']}
        if content['icon']:
            try:
                record['iconUrl'] = media.store_extracted(
                    content['title_id'], media.ICON, content['icon'])
            except Exception as e:
                # The bytes won't decode any better next pass; the name and publisher still count.
                logger.warning(f"Could not store the icon of {content['title_id']}: {e}")
        titledb.store.set_extract_override(content['title_id'], record, content['version'])

    # Set even when nothing came back: a DLC ships no Control NCA and never will, so
    # retrying it on every pass would re-read the container forever.
    file.metadata_extracted = True
    db.session.commit()


def _needs_read(file, mgmt):
    return _needs_identify(file, mgmt) or _needs_extract(file, mgmt)


def _read(file, mgmt):
    """Identify one file and read its own metadata, both off a single container open.

    Whichever half is pending is what gets written: a locale change resets only the extraction
    flag, so re-reading a name in the new language costs no re-identification.
    """
    logger.info(f'Reading file: {file.filename}')
    identify = _needs_identify(file, mgmt)

    if not titles_lib.Keys.keys_loaded:
        # Without keys nothing in the container can be read, so extraction never applies here.
        contents, error = titles_lib.identify_from_filename(file.filename)
        _store_identification(file, 'filename', contents, error)
        return

    locale = get_settings()['titles']
    language = nacp.language_for_locale(locale['region'], locale['language'])
    try:
        cnmt_contents, metadata = container.read_file(file.filepath, language)
        error = ''
    except Exception as e:
        if not os.path.exists(file.filepath):
            raise  # Not a verdict on the file: recording it would never be retried
        logger.error(f'Could not read file {file.filepath}: {e}')
        cnmt_contents, metadata, error = [], [], str(e)

    if identify:
        _store_identification(file, 'cnmt', titles_lib.resolve_cnmt_contents(cnmt_contents), error)
    # Read back off the file: a file identified just now was not identified when the stage began.
    if file.identified and not file.metadata_extracted:
        _store_metadata(file, metadata)


def _needs_verify(file, mgmt):
    verification = mgmt['verification']
    if not verification['enabled'] or file.extension not in verification_lib.VERIFY_EXT:
        return False
    if not titles_lib.Keys.keys_loaded:
        return False
    if verification['depth'] == verification_lib.DEPTH_HASH:
        return file.hash_valid is None or (file.hash_valid is False
                                           and file.hash_modified is None)
    return file.signature_valid is None


def _needs_organize(file, mgmt):
    return mgmt['organizer']['enabled'] and file.identified and not file.organized


def _organize(file, mgmt):
    """Place one file under the organizer templates, holding the path claim across the move."""
    if not mgmt['organizer']['enabled']:
        return
    claimed = file.filepath
    if not claim_temp_file(claimed):
        return
    library_path = get_library_path(file.library_id)
    stale = False
    try:
        if organize_file(file, library_path, mgmt['organizer']):
            file.organized = True
            db.session.commit()
            # Committed before re-reading the layout: a save racing this move either sees the
            # flag and resets it, or is seen here and the file is moved again.
            current = get_settings()['library']['management']
            if organizer_layout(current['organizer']) != organizer_layout(mgmt['organizer']):
                file.organized = False
                db.session.commit()
                stale = True
    finally:
        remove_temp_file(claimed)
    if stale:
        return _organize(file, current)
    request_maintenance(library_path)


def _needs_compress(file, mgmt):
    if not mgmt['compression']['enabled'] or file.compressed or file.extension not in COMPRESS_EXT:
        return False
    if verification_status(file) == verification_lib.STATUS_CORRUPT:
        return False
    target = compression.conversion_target(file)
    return Files.query.filter(Files.filepath == target, Files.id != file.id).first() is None


# `read` runs before `organize` on purpose: the organizer resolves {titleName} through
# titles.db, so a title titledb never heard of is only filed under its real name if its own
# metadata has been read first. Inline: it opens the container `meta_only` once and reads the
# Control NCAs its cnmts name, which costs about what identifying the file alone used to.
STAGES = [
    Stage('read', _needs_read, _read, None),
    Stage('organize', _needs_organize, _organize, None),
    Stage('verify', _needs_verify, None, 'verify_file'),
    Stage('compress', _needs_compress, None, 'compress_file'),
]


def _has_pending_stage(file, mgmt):
    return any(s.applies(file, mgmt) for s in STAGES)


@register_task('process_file')
def process_file_task(file_id, **kwargs):
    """Drive one file down the stage list: inline stages here, delegated stages by task."""
    done = set()
    while True:
        file = db.session.get(Files, file_id)
        if file is None:
            return
        if not os.path.exists(file.filepath):
            if not library_available(file.library):
                logger.warning(f'Library {file.library.path} is unavailable, skipping {file.filename}.')
                return
            logger.warning(f'File {file.filename} no longer exists, deleting from database.')
            remove_file_from_apps(file_id)
            Files.query.filter_by(id=file_id).delete(synchronize_session=False)
            db.session.commit()
            return
        mgmt = get_settings()['library']['management']
        stage = next((s for s in STAGES if s.name not in done and s.applies(file, mgmt)), None)
        if stage is None:
            # Settled - not merely deferred this drive: the pass that skipped it needs a successor.
            if not _has_pending_stage(file, mgmt):
                request_maintenance(get_library_path(file.library_id))
            return
        done.add(stage.name)
        if stage.task:
            enqueue_task(stage.task, {'file_id': file_id})
            return
        stage.run(file, mgmt)


@register_task('process_library')
def process_library_task(**kwargs):
    """Drive every file that still has pipeline work."""
    mgmt = get_settings()['library']['management']
    files = [f for lib in get_libraries() if library_available(lib)
             for f in lib.files if _has_pending_stage(f, mgmt)]
    logger.info(f'Processing library: {len(files)} file(s) with pending work.')
    for f in files:
        enqueue_or_child('process_file', {'file_id': f.id})
    if files:
        set_waiting_for_children()


@register_continuation('process_library')
def _process_library_done(**kwargs):
    request_maintenance()
    enqueue_task('update_titles')


def request_maintenance(library_path=None):
    """Queue a maintenance pass to start within MAINTENANCE_THROTTLE, joining one already pending.

    Scheduled, so it only dedups against pending passes: a request made while a pass runs gets
    the next pass rather than folding into one that already read the library. Joining never
    postpones the pending pass, so a busy pipeline gets one pass per window, not none.
    """
    enqueue_task('library_maintenance', {'library_path': library_path} if library_path else {},
                 run_after=datetime.datetime.utcnow() + MAINTENANCE_THROTTLE)


@register_task('library_maintenance', group='maintenance')
def library_maintenance_task(library_path=None, **kwargs):
    """Post-organization GC: outdated updates, duplicates, freed "(n)" names, then empty folders.

    Inline and in this order: dedup judges the library outdated updates left, which decides
    whether a bundle carrying an outdated update is still needed, and both can free a name.
    One pass at a time (the fixed-limit group): two passes would judge the same duplicates and
    race to delete them.
    """
    mgmt = get_settings()['library']['management']
    if mgmt['delete_older_updates']:
        _delete_files(outdated_update_files(), 'outdated update')
        enqueue_task('update_titles')
    if mgmt['deduplication']['enabled']:
        _delete_files(duplicate_files(mgmt['deduplication']['prefer_multicontent'],
                                      lambda f: _has_pending_stage(f, mgmt)), 'duplicate')
    organizer = mgmt['organizer']
    if organizer.get('enabled'):
        _release_suffixed_files(mgmt)
        if organizer.get('remove_empty_folders'):
            paths = [library_path] if library_path else [lib.path for lib in get_libraries()]
            for path in paths:
                if not unavailable_library_at(path):
                    delete_empty_folders(path)


def _release_suffixed_files(mgmt):
    """Hand "(n)" files whose base name is free back to the organizer, through their own pipeline.

    A file with a stage in flight is only flagged: that stage re-drives it when done, so it is
    never moved while being verified or compressed.
    """
    for f in files_with_free_base_name(mgmt['organizer']):
        idle = not _has_pending_stage(f, mgmt)
        f.organized = False
        db.session.commit()
        if idle:
            enqueue_task('process_file', {'file_id': f.id})


# --- Deletion ---
# Every deletion, automatic or manual, runs in the maintenance group, so it never runs alongside
# another one judging the same files. The manual tasks are one-offs: no settings toggle to re-check.
FILE_TASKS = ('process_file', 'verify_file', 'compress_file', 'decompress_file')


def _file_busy(file_id):
    """Whether a task reading or rewriting this file is running."""
    running = Task.query.filter(Task.status == 'running', Task.task_name.in_(FILE_TASKS)).all()
    return any(json.loads(t.input_json or '{}').get('file_id') == file_id for t in running)


def _delete_files(candidates, what, shown=None):
    """Delete library files no task is using. With `shown`, only those the caller saw: the
    same id at the same path."""
    wanted = None if shown is None else {(f['id'], f['filepath']) for f in shown}
    for f in candidates:
        path = f.filepath
        if wanted is not None and (f.id, path) not in wanted:
            continue
        if _file_busy(f.id) or not claim_temp_file(path):
            logger.info(f'Skipping busy {what}: {path}')
            continue
        try:
            logger.info(f'Removing {what}: {path}')
            delete_library_file(f)
        finally:
            remove_temp_file(path)


@register_task('delete_file', group='maintenance')
def delete_file_task(file_id, filepath, **kwargs):
    """Delete one library file from disk and the database."""
    file = db.session.get(Files, file_id)
    if file is None or file.filepath != filepath:
        return
    library_path = get_library_path(file.library_id)
    if _file_busy(file_id) or not claim_temp_file(filepath):
        raise RuntimeError(f'{os.path.basename(filepath)} is being processed, try again later.')
    try:
        if os.path.exists(filepath):
            delete_library_file(file)
        elif unavailable_library_at(filepath):
            raise RuntimeError(f'Library {library_path} is unavailable, try again once it is back.')
        else:
            delete_file_by_filepath(filepath)
    finally:
        remove_temp_file(filepath)
    enqueue_task('update_titles')
    request_maintenance(library_path)


@register_task('remove_duplicates', group='maintenance')
def remove_duplicates_task(files, **kwargs):
    """Delete the previewed duplicates that are still duplicates."""
    mgmt = get_settings()['library']['management']
    _delete_files(duplicate_files(mgmt['deduplication']['prefer_multicontent'],
                                  lambda f: _has_pending_stage(f, mgmt)), 'duplicate', files)
    request_maintenance()


@register_task('remove_outdated_updates', group='maintenance')
def remove_outdated_updates_task(files, **kwargs):
    """Delete the previewed outdated update files that are still outdated."""
    _delete_files(outdated_update_files(), 'outdated update', files)
    enqueue_task('update_titles')
    request_maintenance()


@register_task('add_missing_apps_for_title')
def add_missing_apps_for_title_task(title_id, **kwargs):
    """Per-title: expand a title's apps, recompute its flags and fetch its artwork.

    This is the only chain a newly identified title goes down, so artwork hangs off it
    rather than off the file pipeline: a title is what has artwork, and one file can carry
    several of them while an UPDATE app is not a title at all. `update_titledb` covers the
    other direction, a locale change rewriting the URLs of titles already known.
    """
    add_missing_apps_for_title(title_id)
    enqueue_or_child('update_titles_for_title', {'title_id': title_id})
    # Cheap when nothing changed - a few stat calls - so re-identifying a file costs nothing.
    if local_media_enabled():
        for media_id in media_title_ids(title_id):
            enqueue_or_child('download_title_media', {'title_id': media_id})
    set_waiting_for_children()


@register_task('update_titles_for_title')
def update_titles_for_title_task(title_id, **kwargs):
    """Per-title: recompute have_base / up_to_date / complete under BEGIN IMMEDIATE."""
    update_title_flags(title_id)


# --- Verification ---
@register_task('verify_file', group='io')
def verify_file_task(file_id, manual=False, **kwargs):
    """Verify one file's signatures and, at hash depth, its NCA content hashes. A `manual`
    run was asked for by hand, so it goes ahead with automatic verification off."""
    file_obj = db.session.get(Files, file_id)
    if not file_obj or file_obj.extension not in verification_lib.VERIFY_EXT:
        return
    if not os.path.exists(file_obj.filepath):
        return
    opts = get_settings()['library']['management']['verification']
    if not opts['enabled'] and not manual:
        return
    depth = opts['depth']
    logger.info(f'Verifying file ({depth}): {file_obj.filename}')
    signature_valid, hash_valid, hash_modified, error = verification_lib.verify(
        file_obj.filepath, depth, progress=_task_progress(_current_task_id))
    if error and not os.path.exists(file_obj.filepath):
        raise RuntimeError(f'{file_obj.filename} became unreachable: {error}')  # Not a verdict on the file

    file_obj.signature_valid = signature_valid
    if hash_valid is not None:
        file_obj.hash_valid = hash_valid
        file_obj.hash_modified = hash_modified
    file_obj.verification_error = error
    file_obj.verified_at = datetime.datetime.now()
    db.session.commit()

    if error:
        logger.warning(f'Verification failed for {file_obj.filename}: {error}')
    enqueue_task('process_file', {'file_id': file_id})


# --- Compression pipeline ---
def _finalize_conversion(file_obj, target, new_extension, compressed):
    """Flip the Files row onto the verified output, then drop the now-redundant source."""
    source = file_obj.filepath
    add_ignored_event(source, '')  # our own deletion of the source
    file_obj.filepath = target
    file_obj.extension = new_extension
    file_obj.size = os.path.getsize(target)
    file_obj.mtime = os.path.getmtime(target)
    file_obj.compressed = compressed
    db.session.commit()
    if os.path.abspath(source) != os.path.abspath(target):
        os.remove(source)


def _release_output(target):
    """Drop a conversion output's mark, unless it may be a partial file on an unavailable library:
    the mark is what keeps the next scan from taking it for a game."""
    if file_exists_in_db(target) or not unavailable_library_at(target):
        remove_temp_file(target)


def _convert_file(file_obj, produce, new_extension, compressed):
    """Run a (de)compression: produce the verified output at its final path, then finalize.
    Returns whether the row was flipped onto the new file - a caller that re-drives the
    pipeline must not do so after a no-op, or it delegates the same stage forever."""
    source = file_obj.filepath
    target = compression.conversion_target(file_obj)
    if Files.query.filter(Files.filepath == target, Files.id != file_obj.id).first() is not None:
        logger.warning(f'Skipping conversion of {os.path.basename(source)}: '
                       f'{os.path.basename(target)} is already in the library.')
        return False
    if not claim_temp_file(source):
        logger.debug(f'Skipping conversion of {os.path.basename(source)}: file is busy.')
        return False
    before = file_obj.size
    add_temp_file(target)
    try:
        out = str(produce(source, os.path.dirname(source)))
        _finalize_conversion(file_obj, out, new_extension, compressed)
    finally:
        _release_output(target)
        remove_temp_file(source)
    after = file_obj.size
    ratio = after / before if before else 0
    verb = 'compressing' if compressed else 'decompressing'
    logger.info(f'Finished {verb} {os.path.basename(target)}: '
                f'{human_size(before)} -> {human_size(after)} (ratio {ratio:.1%})')
    return True


@register_task('compress_file', group='io')
def compress_file_task(file_id, manual=False, **kwargs):
    """Compress a single file in place: NSP->NSZ / XCI->XCZ, preserving its DB row. A
    `manual` run was asked for by hand, so it goes ahead with automatic compression off."""
    file_obj = db.session.get(Files, file_id)
    if not file_obj or file_obj.compressed or file_obj.extension not in COMPRESS_EXT:
        return
    if not os.path.exists(file_obj.filepath):
        return
    logger.info(f'Compressing file: {file_obj.filename}')
    opts = get_settings()['library']['management']['compression']
    if not opts['enabled'] and not manual:
        return
    progress = _task_progress(_current_task_id)
    if _convert_file(file_obj,
                     lambda source, out_dir: compression.compress_to(source, out_dir, opts, progress=progress),
                     COMPRESS_EXT[file_obj.extension], True):
        enqueue_task('process_file', {'file_id': file_id})


@register_task('decompress_file', group='io')
def decompress_file_task(file_id, **kwargs):
    """Decompress a single file in place: NSZ->NSP / XCZ->XCI, preserving its DB row."""
    file_obj = db.session.get(Files, file_id)
    if not file_obj or not file_obj.compressed or file_obj.extension not in DECOMPRESS_EXT:
        return
    if not os.path.exists(file_obj.filepath):
        return
    progress = _task_progress(_current_task_id)
    _convert_file(file_obj,
                  lambda source, out_dir: compression.decompress_to(source, out_dir, progress=progress),
                  DECOMPRESS_EXT[file_obj.extension], False)


@register_cleanup('compress_file')
@register_cleanup('decompress_file')
def _compression_cleanup(file_id, **kwargs):
    """Idempotent cancel/crash cleanup: clear the in-progress mark, remove the partial
    output if it isn't a committed file, and pop the source-deletion ignored event."""
    file_obj = db.session.get(Files, file_id)
    if not file_obj:
        return
    remove_temp_file(file_obj.filepath)  # release the source in-progress claim
    target = compression.conversion_target(file_obj)
    if target:
        if Files.query.filter_by(filepath=target).first() is None and os.path.exists(target):
            add_ignored_event(target, '')  # our own deletion of the partial output
            os.remove(target)
        _release_output(target)
    pop_ignored_event(src_path=file_obj.filepath, dest_path='')

# --- Batch maintenance ---
@register_task('add_missing_apps')
def add_missing_apps_task(**kwargs):
    """Batch: expand missing apps for every title. Used post-titledb-update."""
    add_missing_apps_to_db()
    enqueue_task('update_titles')


@register_task('remove_missing_files')
def remove_missing_files_task(**kwargs):
    """Delete DB entries for files missing from disk, then recompute all title flags and maintain."""
    remove_missing_files_from_db()
    enqueue_task('update_titles')
    request_maintenance()


@register_task('update_titles')
def update_titles_task(**kwargs):
    """Batch: recompute flags for every title. Used post-titledb-update."""
    update_titles()


# --- Artwork ---
#
# The slots a title can have artwork for, as (kind, titledb key). Screenshots are a list and
# fill one slot per entry, so they are handled apart from these.
MEDIA_SLOTS = ((media.ICON, 'iconUrl'), (media.BANNER, 'bannerUrl'))

# A slot that failed is retried on its own schedule, doubling each time, rather than waiting
# on the next titledb refresh - twelve hours out by default, which is a long time to hotlink.
MEDIA_RETRY_DELAY = datetime.timedelta(minutes=15)
MEDIA_RETRY_LIMIT = 3


def media_title_ids(title_id):
    """Every id the API can serve artwork for under one title: the title, its apps, its DLC.

    DLC carry their own banners and screenshots but are not rows in `titles`, so covering
    that table alone leaves them hotlinked. Both routes to one are needed: an owned DLC
    reaches the client as `App.titledb`, an unowned one only through `Title.availableDlc`,
    and cnmts does not always link an owned DLC back to its base title. Ids with no artwork
    to fetch are dropped rather than enqueued - every UPDATE app is one of those.
    """
    apps = Apps.query.join(Titles, Apps.title_id == Titles.id).filter(
        Titles.title_id == title_id).with_entities(Apps.app_id).all()
    ids = [title_id] + [a.app_id for a in apps] + titledb.store.get_all_existing_dlc(title_id)
    return titledb.store.filter_with_artwork(ids)


@register_task('download_media')
def download_media_task(**kwargs):
    """Fetch artwork for every title in the library, one child task per title and DLC."""
    if not local_media_enabled():
        return
    title_ids = [t.title_id for t in Titles.query.all() if t.title_id]
    for title_id in title_ids:
        for media_id in media_title_ids(title_id):
            enqueue_or_child('download_title_media', {'title_id': media_id})
    if title_ids:
        set_waiting_for_children()


@register_task('download_title_media', group='net')
def download_title_media_task(title_id, attempt=0, **kwargs):
    """Store local copies of one title's artwork.

    Reads the merged titledb record, so which source a given image comes from has already
    been decided by SOURCE_PRIORITY and this never re-implements it.
    """
    if not local_media_enabled():
        return
    record = titledb.store.get_title_record(title_id)
    if record is None:
        # No record means "cannot say", not "has no artwork" - titles.db is rebuilt from
        # scratch whenever its schema fingerprint changes, and a scan landing in that window
        # would otherwise take the deletion below as licence to empty the title's store.
        return
    wanted = [(kind, 0, record.get(key)) for kind, key in MEDIA_SLOTS]
    wanted += [(media.SCREENSHOT, i, url)
               for i, url in enumerate(record.get('screenshots') or [])]

    existing = get_title_media([title_id])
    filled = []
    failed = False
    for kind, position, url in wanted:
        if not url:
            continue
        if media.is_local(url):
            # Already in the store - an extracted icon files itself at extraction time.
            filled.append((kind, position))
            continue
        filename = media.filename_from_url(url)
        row = existing.get((title_id.upper(), kind, position))
        if row is not None and row.filename == filename and media.have(kind, filename):
            filled.append((kind, position))
            continue
        try:
            if media.have(kind, filename):
                # Original already stored: rebuild the row from it instead of downloading.
                size = media.dimensions(kind, filename)
            else:
                filename, size = media.store_bytes(kind, media.fetch(url), filename)
        except Exception as e:
            # One dead URL must not fail the task: the slot stays hotlinked, and a red task
            # per unreachable image would bury the real failures.
            logger.warning(f'Could not store {kind} for {title_id} from {url}: {e}')
            failed = True
            continue
        upsert_media(title_id, kind, position, source=record['source'], source_url=url,
                     filename=filename, size=size)
        filled.append((kind, position))

    delete_media_slots(title_id, filled)

    if failed and attempt < MEDIA_RETRY_LIMIT:
        # Enqueued rather than made a child: the retry is minutes away, and a parent must not
        # sit in waiting_for_children for that. Backs off, so a CDN outage is not hammered,
        # and gives up to the next titledb refresh after that.
        delay = MEDIA_RETRY_DELAY * 2 ** attempt
        enqueue_task('download_title_media', {'title_id': title_id, 'attempt': attempt + 1},
                     run_after=datetime.datetime.utcnow() + delay)


# --- Library lifecycle ---
@register_task('remove_library')
def remove_library_task(library_path, **kwargs):
    """Delete a library and its files (flipping app ownership), then recompute titles."""
    library = Libraries.query.filter_by(path=library_path).first()
    if not library:
        return
    for file_id in [f.id for f in library.files]:
        remove_file_from_apps(file_id)
    db.session.delete(library)
    db.session.commit()
    logger.info(f"Removed library: {library_path}")
    enqueue_task('update_titles')


# --- Watcher event handlers ---
@register_task('handle_file_added')
def handle_file_added_task(library_path, filepath, **kwargs):
    file = Files.query.filter_by(filepath=filepath).first()
    if file is None:
        enqueue_task('add_file', {'library_path': library_path, 'filepath': filepath})
        return

    new_size = titles_lib.get_file_size(filepath)
    new_mtime = os.path.getmtime(filepath)
    if file.size == new_size and file.mtime == new_mtime:
        return

    logger.info(f'File changed on disk, re-identifying: {file.filename}')
    remove_file_from_apps(file.id)
    file.size = new_size
    file.mtime = new_mtime
    file.organized = False
    reset_file_identification(file)
    reset_file_verification(file)
    file.metadata_extracted = False
    db.session.commit()
    enqueue_task('process_file', {'file_id': file.id})


def is_file_current(filepath):
    """Whether a file's row matches the disk, and no queued deletion is about to drop it.
    Rows older than the mtime column have none: they are judged on size, not re-identified."""
    try:
        stat = os.stat(filepath)
    except OSError:
        return True  # Gone since it was seen, which is remove_missing_files' job
    file = Files.query.filter_by(filepath=filepath).first()
    if file is None or file.size != stat.st_size or file.mtime not in (None, stat.st_mtime):
        return False
    deletions = Task.query.filter(Task.task_name.in_(('handle_file_deleted', 'handle_dir_deleted')),
                                  Task.status.in_(('pending', 'running')))
    return not any(path_is_within(filepath, path) for t in deletions for path in json.loads(t.input_json).values())


@register_task('handle_file_moved')
def handle_file_moved_task(library_path, src_path, dest_path, **kwargs):
    if file_exists_in_db(src_path):
        update_file_path(library_path, src_path, dest_path)
    else:
        # A finished download renamed into place, possibly over a file already in the library.
        handle_file_added_task(library_path, dest_path)


@register_task('handle_file_deleted')
def handle_file_deleted_task(filepath, **kwargs):
    if unavailable_library_at(filepath):
        return
    delete_file_by_filepath(filepath)
    enqueue_task('update_titles')
    request_maintenance()


@register_task('handle_dir_deleted')
def handle_dir_deleted_task(dirpath, **kwargs):
    """A folder was moved out/removed: delete all its files from the library."""
    if unavailable_library_at(dirpath):
        return
    if delete_files_under_dir(dirpath):
        enqueue_task('update_titles')
