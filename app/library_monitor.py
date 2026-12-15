"""Keeps each library's availability flag and file watch in step with what is on disk."""
import logging
import threading

from db import db, get_libraries, library_available, mark_library_unavailable
from settings import get_library_paths
from tasks import enqueue_task

logger = logging.getLogger('main')

CHECK_INTERVAL = 60  # seconds


class LibraryMonitor:
    """Lives in the web process, beside the watcher it attaches and detaches."""

    def __init__(self, app, watcher):
        self.app = app
        self.watcher = watcher
        self._wake = threading.Event()
        self._stopped = False

    def start(self):
        threading.Thread(target=self._run, name='library-monitor', daemon=True).start()

    def stop(self):
        self._stopped = True
        self._wake.set()

    def wake(self):
        """Check now rather than at the next interval."""
        self._wake.set()

    def _run(self):
        while True:
            self._wake.wait(CHECK_INTERVAL)
            self._wake.clear()
            if self._stopped:
                return
            try:
                self.check()
            except Exception:
                logger.exception('Library availability check failed')

    def check(self):
        """Probe every library: detach one that went away, re-attach and rescan one that is back."""
        with self.app.app_context():
            for library in get_libraries():
                if library.path not in get_library_paths():
                    continue  # Being removed
                if not library_available(library):
                    mark_library_unavailable(library)
                    if library.path in self.watcher.directories:
                        self.watcher.remove_directory(library.path)
                    continue
                # A watch that had to be replaced means an outage too short for the probe to see
                replaced = self.watcher.refresh_directory(library.path)
                if library.unavailable_since is None and not replaced:
                    continue
                logger.info(f'Library {library.path} is back, rescanning it.')
                library.unavailable_since = None
                db.session.commit()
                enqueue_task('scan_library', {'library_path': library.path})
                enqueue_task('process_library')
