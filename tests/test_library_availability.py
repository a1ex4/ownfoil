"""A library whose root goes away keeps its rows, verdicts and settings; a real deletion is still pruned (#395)."""
import json
import os
import shutil
import time
import types

import pytest

import app as app_mod
import file_watcher
import settings as settings_mod
import tasks
from app import create_app
from clients.sphaira import SphairaClient
from db import (db, Apps, Files, Libraries, Task, TempFile, Titles, add_ignored_event, add_temp_file, get_filtered_files,
                library_available, mark_library_unavailable, purge_temp_files)
from gql.resolvers import _hydrate_app_download
from library import init_libraries, outdated_update_files
from library_monitor import LibraryMonitor
from utils import delete_empty_folders


def _gone(root):
    os.rename(root, f"{root}.away")


def _empty(root):
    _gone(root)
    os.mkdir(root)


def _junk(root):
    _empty(root)
    open(os.path.join(root, ".keep"), "w").close()


OUTAGES = {"root missing": _gone, "root empty": _empty, "root without game files": _junk}


def _back(root):
    shutil.rmtree(root, ignore_errors=True)
    os.rename(f"{root}.away", root)


class StubWatcher:
    def add_directory(self, path):
        return os.path.exists(path)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_mod, "CONFIG_FILE", str(tmp_path / "settings.yaml"))
    monkeypatch.setattr(settings_mod, "KEYS_FILE", str(tmp_path / "keys.txt"))
    monkeypatch.setattr(settings_mod, "_cached_settings", None)
    app = create_app(f"sqlite:///{tmp_path/'test.db'}")
    monkeypatch.setattr(app_mod, "app", app)
    with app.app_context():
        db.create_all()
        title = Titles(title_id="0100000000010000")
        roots = [str(tmp_path / name) for name in ("games", "more")]
        libraries = [Libraries(path=root) for root in roots]
        db.session.add_all(libraries + [title])
        for root in roots:
            os.makedirs(os.path.join(root, "Game"))
        with settings_mod.settings_transaction() as s:
            s["library"]["paths"] = list(roots)

        def seed(name, library=0, version="0", app_type="BASE", **columns):
            path = os.path.normpath(os.path.join(roots[library], name))
            with open(path, "wb") as fh:
                fh.write(b"x")
            f = Files(library=libraries[library], filepath=path, filename=os.path.basename(name),
                      extension="nsp", identified=True, identification_type="cnmt",
                      signature_valid=True, hash_valid=True, **columns)
            db.session.add_all([f, Apps(title=title, app_id=name, app_version=version,
                                        app_type=app_type, owned=True, files=[f])])
            db.session.commit()
            return f

        yield types.SimpleNamespace(app=app, roots=roots, seed=seed)


def _watcher(event_type, env, path):
    app_mod.on_library_change([types.SimpleNamespace(
        type=event_type, directory=env.roots[0], src_path=path, dest_path="")])
    return {t.task_name for t in Task.query.all()}


# Every path that drops rows for files it no longer sees: name -> call(env, file).
PRUNERS = {
    "scan of the library": lambda env, f: (tasks.scan_library_task(env.roots[0]),
                                           tasks.remove_missing_files_task()),
    "scan of another library": lambda env, f: (tasks.scan_library_task(env.roots[1]),
                                               tasks.remove_missing_files_task()),
    "pipeline": lambda env, f: tasks.process_file_task(f.id),
    "file deleted task": lambda env, f: tasks.handle_file_deleted_task(f.filepath),
    "folder deleted task": lambda env, f: tasks.handle_dir_deleted_task(os.path.dirname(f.filepath)),
    "root deleted task": lambda env, f: tasks.handle_dir_deleted_task(env.roots[0]),
    "startup": lambda env, f: init_libraries(env.app, StubWatcher(), env.roots),
}


@pytest.mark.parametrize("pruner", PRUNERS)
@pytest.mark.parametrize("outage", OUTAGES)
def test_an_outage_keeps_rows_verdicts_and_settings(env, outage, pruner):
    f = env.seed("Game/a.nsp")
    env.seed("b.nsp", library=1)
    OUTAGES[outage](env.roots[0])

    PRUNERS[pruner](env, f)
    _back(env.roots[0])
    tasks.remove_missing_files_task()

    row = Files.query.filter_by(filename="a.nsp").one()
    assert (row.hash_valid, row.signature_valid, row.apps[0].owned) == (True, True, True)
    assert settings_mod.get_library_paths() == env.roots
    assert Task.query.filter_by(task_name="remove_library").first() is None


@pytest.mark.parametrize("event_type,task", [("deleted", "handle_file_deleted"),
                                             ("dir_deleted", "handle_dir_deleted")])
def test_watcher_deletes_are_dropped_only_during_an_outage(env, event_type, task):
    """Dropped as they arrive: their task may only run once the files are back."""
    path = env.seed("Game/a.nsp").filepath
    env.seed("b.nsp")
    _empty(env.roots[0])
    assert task not in _watcher(event_type, env, path)

    _back(env.roots[0])
    os.remove(path)
    assert task in _watcher(event_type, env, path)


@pytest.mark.parametrize("pruner", ["scan of the library", "scan of another library", "pipeline",
                                    "file deleted task", "folder deleted task"])
def test_a_real_deletion_is_still_pruned(env, pruner):
    f = env.seed("Game/a.nsp")
    env.seed("b.nsp")
    os.remove(f.filepath)

    PRUNERS[pruner](env, f)

    assert [r.filename for r in Files.query.all()] == ["b.nsp"]


def test_a_share_dropping_between_the_probe_and_the_stats_prunes_nothing(env, monkeypatch):
    env.seed("a.nsp")
    answers = iter([True, False, True, True])
    monkeypatch.setattr("db.library_available", lambda lib: next(answers))
    _empty(env.roots[0])

    tasks.remove_missing_files_task()

    assert Files.query.count() == 1


def test_a_new_empty_library_is_available(env):
    assert all(library_available(lib) for lib in Libraries.query.all())


def test_an_outdated_update_stays_while_the_newer_one_is_unavailable(env):
    env.seed("u1.nsp", version="1", app_type="UPDATE")
    env.seed("u2.nsp", library=1, version="2", app_type="UPDATE")
    assert [f.filename for f in outdated_update_files()] == ["u1.nsp"]

    _empty(env.roots[1])
    assert outdated_update_files() == []


def test_deleting_by_hand_reports_an_unavailable_library(env):
    f = env.seed("a.nsp")
    _empty(env.roots[0])

    with pytest.raises(RuntimeError, match="unavailable"):
        tasks.delete_file_task(f.id, f.filepath)

    assert Files.query.count() == 1 and TempFile.query.count() == 0


def test_empty_folder_removal_never_takes_the_root(env):
    delete_empty_folders(env.roots[0])
    assert os.listdir(env.roots[0]) == []


@pytest.mark.parametrize("outage,recorded", [(True, True), (False, False)])
def test_a_verification_cut_short_by_an_outage_is_not_a_verdict(env, monkeypatch, outage, recorded):
    f = env.seed("a.nsp")

    def verify(*args, **kwargs):
        if outage:
            _empty(env.roots[0])
        return False, False, False, "I/O error"
    monkeypatch.setattr(tasks.verification_lib, "verify", verify)

    if outage:
        with pytest.raises(RuntimeError, match="unreachable"):
            tasks.verify_file_task(f.id, manual=True)
    else:
        tasks.verify_file_task(f.id, manual=True)

    db.session.refresh(f)
    assert f.hash_valid is recorded


@pytest.mark.parametrize("outage,attempts", [(True, 0), (False, 1)])
def test_an_identification_cut_short_by_an_outage_is_retried(env, monkeypatch, outage, attempts):
    f = env.seed("a.nsp")
    tasks.reset_file_identification(f)
    db.session.commit()

    def read_file(*args):
        if outage:
            _empty(env.roots[0])
        raise OSError("I/O error")
    monkeypatch.setattr(tasks.titles_lib.Keys, "keys_loaded", True)
    monkeypatch.setattr(tasks.container, "read_file", read_file)

    if outage:
        with pytest.raises(OSError):
            tasks.process_file_task(f.id)
    else:
        tasks.process_file_task(f.id)

    assert db.session.get(Files, f.id).identification_attempts == attempts


def _in_sync(env):
    f = env.seed("Game/a.nsp", size=1)
    f.mtime = os.path.getmtime(f.filepath)
    db.session.commit()
    return f.filepath


def _legacy(env):
    return env.seed("Game/a.nsp", size=1, mtime=None).filepath


def _replaced(env):
    path = _in_sync(env)
    os.utime(path, (1, 1))
    return path


def _new(env):
    path = os.path.join(env.roots[0], "Game", "new.nsp")
    open(path, "wb").close()
    return path


def _vanished(env):
    path = _in_sync(env)
    os.remove(path)
    return path


def _moved_by_us(env):
    path = _new(env)
    add_ignored_event("/elsewhere.nsp", path)
    return path


def _being_deleted(task, **input_data):
    def seed(env):
        path = _in_sync(env)
        tasks.enqueue_task(task, {k: v(path) for k, v in input_data.items()})
        return path
    return seed


# state of a file seen while catching up on lost events -> whether it is processed
RESYNCED = {
    "in sync": (_in_sync, False),
    "row without an mtime": (_legacy, False),
    "replaced": (_replaced, True),
    "new": (_new, True),
    "gone again": (_vanished, False),
    "moved by ownfoil": (_moved_by_us, False),
    "row about to be dropped": (_being_deleted("handle_file_deleted", filepath=str), True),
    "folder about to be dropped": (_being_deleted("handle_dir_deleted", dirpath=os.path.dirname), True),
    "other file about to be dropped": (
        _being_deleted("handle_file_deleted", filepath=lambda p: p + ".nsp"), False),
}


@pytest.mark.parametrize("state", RESYNCED)
def test_resync_only_processes_files_out_of_step(env, state):
    seed, processed = RESYNCED[state]
    assert ("handle_file_added" in _watcher("resynced", env, seed(env))) is processed


def _run_queued(task_name):
    for task in Task.query.filter_by(task_name=task_name).all():
        tasks.TASK_REGISTRY[task_name](**json.loads(task.input_json))
    db.session.expire_all()


def test_lost_events_leave_the_database_matching_the_disk(env):
    """Files out of step are caught up with, and every other row keeps its verdicts."""
    files = {name: env.seed(f"Game/{name}.nsp", size=1, download_count=7)
             for name in ("kept", "legacy", "changed", "deleted", "renamed")}
    for name, f in files.items():
        f.mtime = None if name == "legacy" else os.path.getmtime(f.filepath)
    db.session.commit()
    paths = {name: f.filepath for name, f in files.items()}
    folder = os.path.dirname(paths["kept"])

    with open(paths["changed"], "ab") as fh:
        fh.write(b"more")
    os.remove(paths["deleted"])
    os.rename(paths["renamed"], os.path.join(folder, "other name.nsp"))
    with open(os.path.join(folder, "new.nsp"), "wb") as fh:
        fh.write(b"x")

    on_disk = {os.path.join(folder, name) for name in os.listdir(folder)}
    for path in on_disk:
        _watcher("resynced", env, path)
    _watcher("events_lost", env, env.roots[0])
    for task_name in ("handle_file_added", "add_file", "remove_missing_files"):
        _run_queued(task_name)

    rows = {f.filepath: f for f in Files.query.all()}
    assert set(rows) == on_disk
    for name in ("kept", "legacy"):
        row = rows[paths[name]]
        assert (row.identified, row.signature_valid, row.hash_valid, row.download_count) == (True, True, True, 7)
    changed = rows[paths["changed"]]
    assert (changed.size, changed.identified, changed.signature_valid, changed.hash_valid) == (5, False, None, None)


def test_lost_events_schedule_one_missing_files_pass(env):
    """Joined while pending; one lost during a pass gets another, the running one may have missed it."""
    env.seed("a.nsp")
    for _ in range(2):
        _watcher("events_lost", env, env.roots[0])
    first = Task.query.one()
    assert (first.task_name, first.run_after is not None) == ("remove_missing_files", True)

    first.status = "running"
    db.session.commit()
    _watcher("events_lost", env, env.roots[0])
    assert Task.query.filter_by(task_name="remove_missing_files").count() == 2


@pytest.fixture(params=["native", "polling"])
def monitored(env, monkeypatch, request):
    """The real monitor and watcher over the library, under both observer backends."""
    monkeypatch.setattr(file_watcher, "is_network_path", lambda path: request.param == "polling")
    monkeypatch.setattr(settings_mod, "get_watcher_config",
                        lambda: {"enabled": True, "polling_interval": 0.1})
    f = env.seed("Game/a.nsp")
    watcher = file_watcher.Watcher(lambda events: None)
    watcher.run()
    init_libraries(env.app, watcher, env.roots)
    monitor = LibraryMonitor(env.app, watcher)
    monitor.check()
    yield types.SimpleNamespace(env=env, root=env.roots[0], watcher=watcher, check=monitor.check, file=f)
    watcher.stop()


def _state(m):
    """(library flagged, library watched, tasks queued)"""
    db.session.expire_all()
    library = Libraries.query.filter_by(path=m.root).one()
    return (library.unavailable_since is not None, m.root in m.watcher.directories,
            sorted(t.task_name for t in Task.query.all()))


@pytest.mark.parametrize("outage", OUTAGES)
def test_the_monitor_detaches_then_rescans(monitored, outage):
    assert _state(monitored) == (False, True, [])

    OUTAGES[outage](monitored.root)
    monitored.check()
    assert _state(monitored) == (True, False, [])

    _back(monitored.root)
    monitored.check()
    assert _state(monitored) == (False, True, ["process_library", "scan_library"])


def test_an_outage_between_two_checks_is_caught(monitored):
    """Neither watch survives its root being replaced, and no probe saw it happen."""
    shutil.copytree(monitored.root, f"{monitored.root}.copy")
    _gone(monitored.root)
    time.sleep(0.5)
    os.rename(f"{monitored.root}.copy", monitored.root)

    monitored.check()

    assert _state(monitored) == (False, True, ["process_library", "scan_library"])


def test_a_watcher_delete_during_an_outage_flags_the_library(env):
    """So the rescan happens even if the share is back before the monitor looks."""
    path = env.seed("a.nsp").filepath
    _empty(env.roots[0])
    _watcher("deleted", env, path)
    assert Libraries.query.filter_by(path=env.roots[0]).one().unavailable_since is not None


def _flag(env, index):
    mark_library_unavailable(Libraries.query.filter_by(path=env.roots[index]).one())


def test_clients_are_not_shown_files_of_an_unavailable_library(env):
    env.seed("a.nsp")
    env.seed("b.nsp", library=1)
    _flag(env, 0)

    assert [f.filename for f in get_filtered_files()] == ["b.nsp"]
    assert [f.filename for f in get_filtered_files("base")] == ["b.nsp"]
    with env.app.test_request_context():
        served = {name: SphairaClient({})._serve_file(name).headers.get("Content-Disposition")
                  or SphairaClient({})._serve_file(name).mimetype for name in ("a.nsp", "b.nsp")}
    assert served["a.nsp"] == "text/html" and served["b.nsp"] != "text/html"


def test_the_download_url_names_a_copy_that_can_be_reached(env):
    best = env.seed("a.nsp", compressed=True)
    other = env.seed("b.nsp", library=1)
    app = best.apps[0]
    app.files.append(other)
    db.session.commit()

    tokens = []
    for index in (None, 0, 1):
        if index is not None:
            _flag(env, index)
        loaded = types.SimpleNamespace(download_token_loaded=None)
        _hydrate_app_download([app.id], {app.id: loaded})
        tokens.append(loaded.download_token_loaded)

    assert tokens == [best.download_token, other.download_token, None]


def test_a_partial_output_keeps_its_mark_until_it_can_be_removed(env):
    env.seed("a.nsp")
    partial = os.path.join(env.roots[0], "a.nsz")
    open(partial, "w").close()
    add_temp_file(partial)
    _empty(env.roots[0])

    purge_temp_files()
    tasks._release_output(partial)
    assert TempFile.query.filter_by(filepath=partial).count() == 1

    _back(env.roots[0])
    purge_temp_files()
    assert not os.path.exists(partial) and TempFile.query.count() == 0
