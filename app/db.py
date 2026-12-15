from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm.exc import NoResultFound
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.sqlite import insert
from flask_migrate import Migrate, upgrade
from alembic.runtime.migration import MigrationContext
from alembic.config import Config
from alembic.script import ScriptDirectory
from flask_login import UserMixin
from alembic import command
import os, sys
import secrets
import shutil
import logging
import datetime
from constants import *
from flask import request, send_from_directory
from utils import throttle, client_address, has_library_files, is_library_file, path_is_within
import titledb

# Retrieve main logger
logger = logging.getLogger('main')

db = SQLAlchemy()
migrate = Migrate()


def _titledb_signature():
    try:
        st = os.stat(TITLES_DB_FILE)
        return (st.st_dev, st.st_ino)
    except FileNotFoundError:
        return None


@event.listens_for(Engine, "connect")
def _set_sqlite_pragmas(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=30000")

    rows = cursor.execute("PRAGMA database_list").fetchall()
    main_path = next((r[2] for r in rows if r[1] == 'main'), None)
    is_main = bool(
        main_path and os.path.realpath(main_path) == os.path.realpath(DB_FILE)
    )
    if is_main:
        # Main-db only: titles.db is os.replace'd and read back through `mode=ro` connections,
        # and SQLite cannot open a WAL database read-only without an existing -shm. Keep the
        # schema qualifier too - unqualified, the pragma applies to attached databases as well.
        cursor.execute("PRAGMA main.journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
    connection_record.info['is_main_db'] = is_main
    connection_record.info['titledb_signature'] = None
    cursor.close()


@event.listens_for(Engine, "checkout")
def _sync_titledb_attach(dbapi_connection, connection_record, connection_proxy):
    # Keep `titledb` ATTACH state in sync with the on-disk titles.db inode.
    # Handles two cases the connect-time ATTACH cannot: titles.db not yet
    # built when the connection was opened, and atomic replacement of
    # titles.db by another process (the new inode replaces the old one).
    info = connection_record.info
    if not info.get('is_main_db'):
        return
    current_sig = _titledb_signature()
    if current_sig == info.get('titledb_signature'):
        return
    cursor = dbapi_connection.cursor()
    try:
        if info.get('titledb_signature') is not None:
            cursor.execute("DETACH DATABASE titledb")
        if current_sig is not None:
            cursor.execute("ATTACH DATABASE ? AS titledb", (TITLES_DB_FILE,))
        info['titledb_signature'] = current_sig
    finally:
        cursor.close()

# Alembic functions
def get_alembic_cfg():
    cfg = Config(ALEMBIC_CONF)
    cfg.set_main_option("script_location", ALEMBIC_DIR)
    return cfg

def get_current_db_version():
    engine = create_engine(OWNFOIL_DB)
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            current_rev = context.get_current_revision()
            return current_rev or '0'
    finally:
        # Undisposed, this pool keeps a connection with titles.db ATTACHed for the whole
        # process, which can defeat the replace at the end of a titledb import on Windows.
        engine.dispose()
    
def create_db_backup():
    current_revision = get_current_db_version()
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_filename = f".backup_v{current_revision}_{timestamp}.db"
    backup_path = os.path.join(CONFIG_DIR, backup_filename)
    shutil.copy2(DB_FILE, backup_path)
    logger.info(f"Database backup created: {backup_path}")
    
def is_migration_needed():
    alembic_cfg = get_alembic_cfg()
    script = ScriptDirectory.from_config(alembic_cfg)
    latest_revision = script.get_current_head()
    current_revision = get_current_db_version()
    if current_revision != latest_revision:
        logger.info(f'Database migration needed, from {current_revision} to {latest_revision}')
        return True
    else:
        logger.info(f"Database version is up to date ({current_revision})")
        return False

class Libraries(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    path = db.Column(db.String, unique=True, nullable=False)
    last_scan = db.Column(db.DateTime)
    # Null while available. For display and listings only: anything destructive calls library_available.
    unavailable_since = db.Column(db.DateTime)

class Files(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    library_id = db.Column(db.Integer, db.ForeignKey('libraries.id', ondelete="CASCADE"), nullable=False)
    filepath = db.Column(db.String, unique=True, nullable=False)
    folder = db.Column(db.String)
    filename = db.Column(db.String, nullable=False)
    extension = db.Column(db.String)
    size = db.Column(db.Integer)
    compressed = db.Column(db.Boolean, default=False)
    multicontent = db.Column(db.Boolean, default=False)
    nb_content = db.Column(db.Integer, default=0)
    download_count = db.Column(db.Integer, default=0)
    identified = db.Column(db.Boolean, default=False)
    identification_type = db.Column(db.String)
    identification_error = db.Column(db.String)
    identification_attempts = db.Column(db.Integer, default=0)
    last_attempt = db.Column(db.DateTime, default=datetime.datetime.now())
    organized = db.Column(db.Boolean, default=False)
    metadata_extracted = db.Column(db.Boolean, default=False)
    signature_valid = db.Column(db.Boolean)
    hash_valid = db.Column(db.Boolean)
    hash_modified = db.Column(db.Boolean)
    verification_error = db.Column(db.String)
    verified_at = db.Column(db.DateTime)
    mtime = db.Column(db.Float)
    # When ownfoil first saw the file. Distinct from mtime, which a re-organize or a
    # copy rewrites - only this one can answer "recently added".
    added_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    download_token = db.Column(db.String, unique=True, index=True,
                               default=lambda: secrets.token_urlsafe(16))

    library = db.relationship('Libraries', backref=db.backref('files', lazy=True, cascade="all, delete-orphan"))

# Durable home of the title metadata that isn't downloaded: user-authored ('custom') and
# extracted from the files themselves ('extract'). Sparse - a row only sets the
# fields that source knows about. titles.db is disposable and gets these projected into it
# on every rebuild, which is why they live here instead. Core table, not a model: it has
# no ORM relationships and its columns come from the titledb schema.
# The extract source alone carries the content version its record was read from: a title's
# files each hold their own Control NCA and the newest one describes the title best. It is
# not a metadata column, so it stays out of the titledb schema and out of every projection.
title_overrides = db.Table(
    'title_overrides', db.metadata,
    db.Column('id', db.String, primary_key=True),
    db.Column('source', db.String, primary_key=True),
    *titledb.schema.metadata_columns(),
    db.Column('extract_version', db.Integer),
)


def list_title_overrides(source):
    rows = db.session.execute(
        title_overrides.select().where(title_overrides.c.source == source)).all()
    return [dict(row._mapping) for row in rows]


def get_extract_version(title_id):
    """Content version the extract override of a title was read from, None if unknown."""
    return db.session.execute(
        db.select(title_overrides.c.extract_version).where(
            (title_overrides.c.id == title_id)
            & (title_overrides.c.source == titledb.schema.SOURCE_EXTRACT))
    ).scalar()


def upsert_title_override(title_id, source, values):
    stmt = insert(title_overrides).values(id=title_id, source=source, **values)
    db.session.execute(stmt.on_conflict_do_update(
        index_elements=['id', 'source'], set_=values))
    db.session.commit()


def delete_title_override(title_id, source):
    """Delete an override row. Returns False when there was nothing to delete."""
    result = db.session.execute(title_overrides.delete().where(
        (title_overrides.c.id == title_id) & (title_overrides.c.source == source)))
    db.session.commit()
    return bool(result.rowcount)


class Titles(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title_id = db.Column(db.String, unique=True)
    have_base = db.Column(db.Boolean, default=False)
    up_to_date = db.Column(db.Boolean, default=False)
    complete = db.Column(db.Boolean, default=False)


# One row per artwork slot a title has a local copy of. The file itself is content-addressed
# and shared, so this is what says which title the bytes belong to - and the only record of
# it, since nothing about the on-disk layout names a title.
class Media(db.Model):
    __tablename__ = 'media'

    id = db.Column(db.Integer, primary_key=True)
    title_id = db.Column(db.String, nullable=False, index=True)
    kind = db.Column(db.String, nullable=False)
    # 0 for the slots a title has one of; the array index for screenshots.
    position = db.Column(db.Integer, nullable=False, default=0)
    source = db.Column(db.String, nullable=False)
    source_url = db.Column(db.String)
    filename = db.Column(db.String, nullable=False)
    # The original's size; renditions follow via `media.fit`.
    width = db.Column(db.Integer)
    height = db.Column(db.Integer)
    downloaded_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

    __table_args__ = (db.UniqueConstraint('title_id', 'kind', 'position',
                                          name='uq_media_slot'),)


def upsert_media(title_id, kind, position, *, source, source_url, filename, size):
    """Record the local copy filling one artwork slot, replacing whatever filled it before.
    `size` is the original's."""
    values = {
        'source': source, 'source_url': source_url, 'filename': filename,
        'width': size[0], 'height': size[1],
        'downloaded_at': datetime.datetime.utcnow(),
    }
    stmt = insert(Media.__table__).values(
        title_id=title_id.upper(), kind=kind, position=position, **values)
    db.session.execute(stmt.on_conflict_do_update(
        index_elements=['title_id', 'kind', 'position'], set_=values))
    db.session.commit()


def get_title_media(title_ids):
    """{(title_id, kind, position): row} for the given titles, in one query."""
    ids = [t.upper() for t in title_ids]
    if not ids:
        return {}
    rows = db.session.execute(
        Media.__table__.select().where(Media.__table__.c.title_id.in_(ids))).all()
    return {(r.title_id, r.kind, r.position): r for r in rows}


def delete_media_slots(title_id, keep):
    """Drop this title's slots that are no longer filled, e.g. a screenshot list that shrank."""
    table = Media.__table__
    clause = table.c.title_id == title_id.upper()
    for kind, position in keep:
        clause &= ~((table.c.kind == kind) & (table.c.position == position))
    db.session.execute(table.delete().where(clause))
    db.session.commit()


def get_media_title_ids():
    """Every id the media table holds rows for."""
    rows = db.session.execute(db.select(Media.title_id).distinct()).all()
    return [r[0] for r in rows]


def get_media_files():
    """Every (kind, filename) a row names, which is what keeps a stored file alive."""
    rows = db.session.execute(db.select(Media.kind, Media.filename).distinct()).all()
    return {(r[0], r[1]) for r in rows}


def delete_media_for_titles(title_ids):
    """Drop every artwork row of these ids. Returns the number of rows deleted."""
    ids = [t.upper() for t in title_ids]
    if not ids:
        return 0
    result = db.session.execute(
        Media.__table__.delete().where(Media.__table__.c.title_id.in_(ids)))
    db.session.commit()
    return result.rowcount

# Association table for many-to-many relationship between Apps and Files.
# The composite PK indexes (app_id, file_id) left-to-right, so the explicit
# index on file_id is what makes back-link queries (WHERE file_id IN ...) fast.
app_files = db.Table('app_files',
    db.Column('app_id', db.Integer, db.ForeignKey('apps.id', ondelete="CASCADE"), primary_key=True),
    db.Column('file_id', db.Integer, db.ForeignKey('files.id', ondelete="CASCADE"), primary_key=True),
    db.Index('ix_app_files_file_id', 'file_id'),
)

class Apps(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title_id = db.Column(db.Integer, db.ForeignKey('titles.id', ondelete="CASCADE"), nullable=False)
    app_id = db.Column(db.String)
    app_version = db.Column(db.String)
    app_type = db.Column(db.String)
    owned = db.Column(db.Boolean, default=False)
    release_date = db.Column(db.String)
    display_version = db.Column(db.String)

    title = db.relationship('Titles', backref=db.backref('apps', lazy=True, cascade="all, delete-orphan"))
    files = db.relationship('Files', secondary=app_files, backref=db.backref('apps', lazy='select'))

    __table_args__ = (db.UniqueConstraint('app_id', 'app_version', name='uq_apps_app_version'),)

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user = db.Column(db.String(100), unique=True)
    password = db.Column(db.String(100))
    admin_access = db.Column(db.Boolean)
    shop_access = db.Column(db.Boolean)
    backup_access = db.Column(db.Boolean)

    @property
    def is_admin(self):
        return self.admin_access

    def has_shop_access(self):
        return self.shop_access

    def has_backup_access(self):
        return self.backup_access
    
    def has_admin_access(self):
        return self.admin_access

    def has_access(self, access):
        if access == 'admin':
            return self.has_admin_access()
        elif access == 'shop':
            return self.has_shop_access()
        elif access == 'backup':
            return self.has_backup_access()

class Task(db.Model):
    __tablename__ = 'tasks'

    id = db.Column(db.Integer, primary_key=True)
    parent_id = db.Column(db.Integer, db.ForeignKey('tasks.id'), nullable=True)
    task_name = db.Column(db.String, nullable=False, index=True)
    status = db.Column(db.String, nullable=False, default='pending')
    completion_pct = db.Column(db.Integer, default=0)
    input_json = db.Column(db.Text, nullable=False, default='{}')
    input_hash = db.Column(db.String(64), nullable=False)
    output_json = db.Column(db.Text)
    exit_code = db.Column(db.Integer)
    error_message = db.Column(db.Text)
    run_after = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    started_at = db.Column(db.DateTime)
    completed_at = db.Column(db.DateTime)
    worker_id = db.Column(db.Integer, nullable=True)

    children = db.relationship('Task', backref=db.backref('parent', remote_side=[id]), lazy='dynamic')

    __table_args__ = (
        db.Index('ix_tasks_status_created', 'status', 'created_at'),
        db.Index('ix_tasks_parent_id', 'parent_id'),
    )


class IgnoredEvent(db.Model):
    """File events the watcher should ignore (written by worker before move/delete)."""
    __tablename__ = 'ignored_events'
    id = db.Column(db.Integer, primary_key=True)
    src_path = db.Column(db.String, nullable=False)
    dest_path = db.Column(db.String, nullable=False, default='')


def add_ignored_event(src_path, dest_path=''):
    db.session.add(IgnoredEvent(src_path=src_path, dest_path=dest_path))
    db.session.commit()


def pop_ignored_event(src_path=None, dest_path=None):
    """Remove and return True if a matching ignored event exists."""
    query = IgnoredEvent.query
    if src_path is not None:
        query = query.filter_by(src_path=src_path)
    if dest_path is not None:
        query = query.filter_by(dest_path=dest_path)
    event = query.first()
    if event:
        db.session.delete(event)
        db.session.commit()
        return True
    return False


def pop_ignored_move(src_path):
    """True if a move away from src_path is ours. The mark stays while its destination is a library
    file on disk: a move into a new folder is also reported as that file created, which consumes it."""
    event = IgnoredEvent.query.filter_by(src_path=src_path).first()
    if event is None:
        return False
    if not (is_library_file(event.dest_path) and os.path.exists(event.dest_path)):
        db.session.delete(event)
        db.session.commit()
    return True


class TempFile(db.Model):
    """A path a background task is actively writing that is not a library file yet."""
    __tablename__ = 'temp_files'
    id = db.Column(db.Integer, primary_key=True)
    filepath = db.Column(db.String, unique=True, nullable=False)


def add_temp_file(filepath):
    stmt = insert(TempFile).values(filepath=filepath).on_conflict_do_nothing()
    db.session.execute(stmt)
    db.session.commit()


def claim_temp_file(filepath):
    """Atomically mark a path in-progress; return True if this call inserted the mark."""
    stmt = insert(TempFile).values(filepath=filepath).on_conflict_do_nothing()
    result = db.session.execute(stmt)
    db.session.commit()
    return result.rowcount > 0


def remove_temp_file(filepath):
    TempFile.query.filter_by(filepath=filepath).delete()
    db.session.commit()


def is_temp_file(filepath):
    return TempFile.query.filter_by(filepath=filepath).first() is not None


def get_temp_file_paths():
    return {row.filepath for row in TempFile.query.all()}


def purge_temp_files():
    """Delete every temp file that is not commited, keeping the mark of one that cannot be reached."""
    for entry in TempFile.query.all():
        committed = Files.query.filter_by(filepath=entry.filepath).first()
        if committed is None and unavailable_library_at(entry.filepath):
            continue
        if committed is None and os.path.exists(entry.filepath):
            try:
                os.remove(entry.filepath)
                logger.info(f"Removed interrupted temp file: {entry.filepath}")
            except OSError:
                pass
        db.session.delete(entry)
    db.session.commit()


def init_db(app):
    # Before the ownfoil.db block: every main connection ATTACHes titles.db, and recreating it
    # while a connection holds it open is exactly what the file swap cannot survive.
    titledb.store.init_titledb()
    with app.app_context():
        # create or migrate database
        if "db" not in sys.argv:
            if not os.path.exists(DB_FILE):
                db.create_all()
                command.stamp(get_alembic_cfg(), "head")
                logger.info("Database created and stamped to the latest migration version.")
            else:
                logger.info('Checking database migration...')
                if is_migration_needed():
                    create_db_backup()
                    upgrade(directory=ALEMBIC_DIR)
                    logger.info("Database migration applied successfully.")

def file_exists_in_db(filepath):
    return Files.query.filter_by(filepath=filepath).first() is not None

def get_file_from_db(file_id):
    return Files.query.filter_by(id=file_id).first()

def create_file(library_id, filepath, file_info):
    """Insert a Files row from an already-fetched file_info dict. Returns the new row."""
    new_file = Files(
        filepath=filepath,
        library_id=library_id,
        folder=file_info["filedir"],
        filename=file_info["filename"],
        extension=file_info["extension"],
        size=file_info["size"],
        mtime=file_info["mtime"],
        compressed=file_info["compressed"],
    )
    db.session.add(new_file)
    db.session.commit()
    return new_file


def update_file_path(library, old_path, new_path):
    try:
        # Find the file entry in the database using the old_path
        file_entry = Files.query.filter_by(filepath=old_path).one()

        # Extract the new folder and filename from the new_path
        folder = os.path.dirname(new_path)
        filename = os.path.basename(new_path)

        # Update the file entry with the new path values
        file_entry.filename = filename
        file_entry.filepath = new_path
        file_entry.folder = folder
        
        # Commit the changes to the database
        db.session.commit()

    except NoResultFound:
        logger.warning(f"No file entry found for the path: {old_path}.")
    except IntegrityError:
        db.session.rollback()
        raise
    except Exception as e:
        db.session.rollback()  # Roll back the session in case of an error
        logger.error(f"An error occurred while updating the file path: {str(e)}")

def get_all_apps():
    apps_list = [
        {
            "id": app.id,
            "title_id": app.title.title_id,  # Access the actual title_id from Titles
            "app_id": app.app_id,
            "app_version": app.app_version,
            "app_type": app.app_type,
            "owned": app.owned
        }
        for app in Apps.query.options(db.joinedload(Apps.title)).all()  # Optimized with joinedload
    ]
    return apps_list

def get_filtered_files(content_filter=None) -> list:
    """Get the files of available libraries with optional content type filtering."""
    query = Files.query.filter(Files.library.has(unavailable_since=None))

    # No filter: get all files regardless of identification status
    if content_filter:
        query = query.filter_by(identified=True)

        if content_filter == 'multi':
            query = query.filter_by(multicontent=True)
        elif content_filter in APP_TYPE_FILTERS.keys():
            expected_type = APP_TYPE_FILTERS[content_filter]
            query = query.filter_by(multicontent=False).join(Files.apps).filter(Apps.app_type == expected_type)
    
    # Execute query and return files
    return query.all()

def get_libraries():
    return Libraries.query.all()

def library_available(library):
    """Probe whether a library's files can be judged missing. An unmounted share is a missing or an
    empty root, so a root without any library file counts as unavailable while rows exist for it."""
    if has_library_files(library.path):
        return True
    return os.path.isdir(library.path) and not Files.query.filter_by(library_id=library.id).first()

def unavailable_library_at(path):
    """The first unavailable library containing path or lying under it, None if there is none."""
    return next((lib for lib in get_libraries()
                 if (path_is_within(path, lib.path) or path_is_within(lib.path, path))
                 and not library_available(lib)), None)

def mark_library_unavailable(library):
    if library.unavailable_since is None:
        logger.warning(f'Library {library.path} is unavailable, keeping its files until it is back.')
        library.unavailable_since = datetime.datetime.utcnow()
        db.session.commit()

def add_library(library_path):
    stmt = insert(Libraries).values(path=library_path).on_conflict_do_nothing()
    db.session.execute(stmt)
    db.session.commit()

def get_library(library_id):
    return Libraries.query.filter_by(id=library_id).first()

def get_library_path(library_id):
    library_path = None
    library = Libraries.query.filter_by(id=library_id).first()
    if library:
        library_path = library.path
    return library_path

def get_library_id(library_path):
    library_id = None
    library = Libraries.query.filter_by(path=library_path).first()
    if library:
        library_id = library.id
    return library_id

def get_library_file_paths(library_id):
    return [file.filepath for file in Files.query.filter_by(library_id=library_id).all()]

def set_library_scan_time(library_id, scan_time=None):
    library = get_library(library_id)
    library.last_scan = scan_time or datetime.datetime.now()
    db.session.commit()

def get_all_titles():
    return Titles.query.all()

def get_title(title_id):
    return Titles.query.filter_by(title_id=title_id).first()

def get_title_id_db_id(title_id):
    title = get_title(title_id)
    return title.id

def add_title_id_in_db(title_id):
    existing_title = Titles.query.filter_by(title_id=title_id).first()

    if not existing_title:
        try:
            new_title = Titles(title_id=title_id)
            db.session.add(new_title)
            db.session.commit()
        except Exception:
            # Another worker inserted the same title concurrently
            db.session.rollback()

def get_app_by_id_and_version(app_id, app_version):
    """Get app entry for a specific app_id and version (unique due to constraint)"""
    return Apps.query.filter_by(app_id=app_id, app_version=app_version).first()

def add_file_to_app(app_id, app_version, file_id):
    """Add a file to an existing app using many-to-many relationship"""
    app = get_app_by_id_and_version(app_id, app_version)
    if app:
        file_obj = get_file_from_db(file_id)
        if file_obj and file_obj not in app.files:
            try:
                app.files.append(file_obj)
                app.owned = True
                db.session.commit()
            except Exception:
                # Another worker added the same file association concurrently
                db.session.rollback()
            return True
    return False

def reset_file_identification(file):
    """Clear identification state on a Files row so it will be re-identified."""
    file.identified = False
    file.identification_error = None
    file.identification_type = None
    file.identification_attempts = 0
    file.nb_content = 0
    file.multicontent = False

def reset_file_verification(file):
    """Clear verification state on a Files row: the verdicts described the old bytes."""
    file.signature_valid = None
    file.hash_valid = None
    file.hash_modified = None
    file.verification_error = None
    file.verified_at = None

def verification_status(file):
    """The verification status of a Files row, given the row or its id."""
    from containers.verification import status_of
    if isinstance(file, int):
        file = db.session.get(Files, file)
    return status_of(file.signature_valid, file.hash_valid, file.hash_modified)

def file_rank(file, prefer_multicontent=False):
    """Sort key of a copy of an app, lowest best; takes a Files row or a raw row with its columns."""
    from containers.verification import STATUS_BROKEN, STATUS_RANK, status_of
    status = status_of(file.signature_valid, file.hash_valid, file.hash_modified)
    return (
        status in STATUS_BROKEN,
        bool(file.multicontent) != prefer_multicontent,
        file.identification_type != 'cnmt',
        STATUS_RANK[status],
        not file.compressed,
        not file.organized,
        file.added_at is None, file.added_at or '',
        int(file.id))

# What each position of file_rank compares, in order.
RANK_KEYS = ('broken', 'bundle', 'identification', 'verification', 'compressed', 'organized',
             'added', 'added', 'order')

def rank_reason(best, other, prefer_multicontent=False):
    """The file_rank key on which `best` beat `other`."""
    pairs = zip(file_rank(best, prefer_multicontent), file_rank(other, prefer_multicontent))
    return next(key for key, (a, b) in zip(RANK_KEYS, pairs) if a != b)

def best_file(files, prefer_multicontent=False):
    """The copy to serve or keep among files carrying the same app, None if there are none."""
    return min(files, key=lambda f: file_rank(f, prefer_multicontent), default=None)

def remove_file_from_apps(file_id):
    """Remove a file from all apps that reference it and update owned status"""
    apps_updated = 0
    file_obj = get_file_from_db(file_id)
    
    if file_obj:
        # Snapshot the list — iterating file_obj.apps while removing mutates it
        associated_apps = list(file_obj.apps)

        for app in associated_apps:
            # Remove the file from the app's files relationship
            app.files.remove(file_obj)
            
            # Update owned status based on remaining files
            app.owned = len(app.files) > 0
            apps_updated += 1
            
            logger.debug(f"Removed file_id {file_id} from app {app.app_id} v{app.app_version}. Owned: {app.owned}")
        
        if apps_updated > 0:
            db.session.commit()
    
    return apps_updated

def has_owned_apps(title_id):
    """Check if a title has any owned apps"""
    title = get_title(title_id)
    if not title:
        return False
    
    owned_apps = Apps.query.filter_by(title_id=title.id, owned=True).first()
    return owned_apps is not None

def remove_titles_without_owned_apps():
    """Remove titles that have no owned apps."""
    titles_removed = 0
    for title in get_all_titles():
        if not has_owned_apps(title.title_id):
            logger.debug(f"Removing title {title.title_id} - no owned apps remaining")
            db.session.delete(title)
            titles_removed += 1
    if titles_removed:
        db.session.commit()
    return titles_removed

def delete_files_under_dir(dirpath):
    """Delete all library files under a directory (folder moved out/removed). Returns count.
    Matches the prefix case-sensitively, unlike LIKE: a folder renamed by case only must not take the
    moved files with it (#406). Stored filepaths carry the host separator, so the prefix does too."""
    prefix = dirpath.rstrip('/' + os.sep) + os.sep
    files = Files.query.filter(db.func.substr(Files.filepath, 1, len(prefix)) == prefix).all()
    for f in files:
        remove_file_from_apps(f.id)
        db.session.delete(f)
    db.session.commit()
    return len(files)

def delete_file_by_filepath(filepath):
    try:
        # Find file with the given filepath
        file_to_delete = Files.query.filter_by(filepath=filepath).one()
        file_id = file_to_delete.id
        
        # Update Apps table before deleting file
        apps_updated = remove_file_from_apps(file_id)
        
        # Delete file
        db.session.delete(file_to_delete)
        
        # Commit the changes
        db.session.commit()
        
        logger.info(f"File '{filepath}' removed from database.")
        if apps_updated > 0:
            logger.info(f"Updated {apps_updated} app entries to remove file reference.")
            
    except NoResultFound:
        logger.info(f"File '{filepath}' not present in database.")
    except Exception as e:
        # If there's an error, rollback the session
        db.session.rollback()
        logger.error(f"An error occurred while removing the file path: {str(e)}")

def remove_missing_files_from_db():
    """Bulk-delete Files rows whose path no longer exists on disk; recompute affected app ownership."""
    missing = []
    for library in get_libraries():
        # Probed on both sides of the stats: a share dropping in between makes every file look gone
        if library_available(library):
            gone = [f for f in library.files if not os.path.exists(f.filepath)]
            if library_available(library):
                missing += gone
                continue
        logger.warning(f'Library {library.path} is unavailable, keeping its files.')
    if not missing:
        return
    affected_apps = {a for f in missing for a in f.apps}
    for f in missing:
        db.session.delete(f)
    db.session.flush()
    for app in affected_apps:
        app.owned = len(app.files) > 0
    db.session.commit()
    logger.info(f"Removed {len(missing)} missing files from database.")

def increment_download_count(filepath):
    """Increment the download count for a file by filepath"""
    try:
        file_entry = Files.query.filter_by(filepath=filepath).first()
        if file_entry:
            previous = file_entry.download_count
            file_entry.download_count += 1
            db.session.commit()
            logger.debug(f"Download count incremented for '{filepath}': {file_entry.download_count}")
            return True
    except Exception as e:
        db.session.rollback()
        logger.error(f"An error occurred while incrementing download count for '{filepath}': {str(e)}")
        return False

@throttle(60, key_func=lambda filepath, host: (filepath, host))
def increment_download_count_throttled(filepath, host):
    """Throttled wrapper around increment_download_count per (filepath, host) pair."""
    increment_download_count(filepath)


def send_library_file(filepath):
    """Serve a library file to the requesting client and count the download."""
    filedir, filename = os.path.split(filepath)
    # Count only once the response exists: clients probe files with a Range before taking
    # them, and a range past the end of the file raises out of here without transferring.
    response = send_from_directory(filedir, filename)
    increment_download_count_throttled(filepath, client_address(request))
    return response


def reset_files_organized():
    """Reset the organized flag on all files so the organizer re-evaluates them."""
    Files.query.update({Files.organized: False})
    db.session.commit()


def reset_files_metadata_extracted():
    """Reset the extraction flag on all files so their metadata is read again."""
    Files.query.update({Files.metadata_extracted: False})
    db.session.commit()
