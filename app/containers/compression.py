"""Compression/decompression wrappers for nsz and hacBrewPackLZ.

Owns all nsz and hacBrewPackLZ interaction. Compression writes into a caller-provided
working directory and verifies the result before returning its path; the caller finalizes
(updates the database and removes the source).
"""
from collections import deque
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from hashlib import sha256 as _sha256
from pathlib import Path
from multiprocessing import cpu_count

import nsz
from nsz import Decompressor as _nsz_decompressor
from nsz.nut import Print as _nsz_print
from nsz.Decompressor import VerificationException

# nsz's in-memory NCZ->NCA reconstruction (returns the reconstructed NCA's sha256).
_decompress_ncz = getattr(_nsz_decompressor, '__decompressNcz')

from constants import (
    BACKEND_HACBREWPACKLZ,
    BACKEND_NSZ,
    COMPRESS_EXT,
    COMPRESSION_BACKENDS,
    CONFIG_DIR,
    DATA_DIR,
    DECOMPRESS_EXT,
    HACBREWPACKLZ_BLOCK_SIZES,
    KEYS_FILE,
)

from .container import open_container

logger = logging.getLogger('main')

POLL_INTERVAL = 2.0   # seconds between statusReport polls
COMPRESS_SPAN = 90    # compress fills 0..COMPRESS_SPAN, verify the rest (empirically ~90/10 of wall time)

HACBREWPACKLZ_BIN_NAMES = (
    'hacbrewpacklz',
    'hacbrewpacklz.exe',
    'hacbrewpacklz-linux-x64',
    'hacbrewpacklz-macos-arm64',
    'hacbrewpacklz-macos-x64',
)
HACBREWPACKLZ_ENV_VARS = ('OWNFOIL_HACBREWPACKLZ_PATH', 'HACBREWPACKLZ_PATH')
_HBP_PROGRESS_RE = re.compile(r':\s*(\d+(?:\.\d+)?)%')

# suppress nsz's progress bars; containers owns the output flags
_nsz_print.progress = lambda *a, **k: None


def _with_progress(run, progress, base, span):
    """Run one nsz phase, mapping its statusReport to base..base+span percent via a poller thread."""
    if progress is None:
        return run(None)
    report, key = {}, 0
    stop = threading.Event()

    def poll():
        last = -1
        while not stop.is_set():
            entry = report.get(key)
            if entry and entry[2]:
                pct = int(base + span * min(1.0, entry[0] / entry[2]))
                if pct > last:  # ignore nsz's per-NCA resets; keep it monotonic
                    last = pct
                    progress(pct)
            stop.wait(POLL_INTERVAL)

    t = threading.Thread(target=poll, name='nsz-progress', daemon=True)
    t.start()
    try:
        result = run((report, key))
    finally:
        stop.set()
        t.join(timeout=2)
    progress(int(base + span))
    return result


def _ensure_keys():
    from settings import ensure_keys
    ensure_keys('compress')


def backend_of(opts=None):
    """Return the configured compression backend name ('nsz' or 'hacbrewpacklz')."""
    backend = ((opts or {}).get('backend') or BACKEND_NSZ).lower()
    if backend not in COMPRESSION_BACKENDS:
        raise ValueError(f'Unknown compression backend: {backend}')
    return backend


def compressed_extension(ext, opts=None):
    """Target extension for compressing a file with extension `ext`."""
    ext = ext.lstrip('.').lower()
    if ext not in COMPRESS_EXT:
        raise KeyError(ext)
    if backend_of(opts) == BACKEND_HACBREWPACKLZ:
        return 'nsp'
    return COMPRESS_EXT[ext]


def compressed_path(source, opts=None):
    """Final path a compressed source will occupy (same dir, mapped extension)."""
    source = Path(source)
    return source.with_suffix('.' + compressed_extension(source.suffix, opts))


def decompressed_path(source):
    source = Path(source)
    ext = source.suffix.lstrip('.').lower()
    if ext == 'nsp':
        return source
    return source.with_suffix('.' + DECOMPRESS_EXT[ext])


def conversion_target(file_obj, opts=None):
    """The output path a (de)compression of this file would produce, or None."""
    if not file_obj.compressed and file_obj.extension in COMPRESS_EXT:
        return str(compressed_path(file_obj.filepath, opts))
    if file_obj.compressed and (file_obj.extension in DECOMPRESS_EXT or file_obj.extension == 'nsp'):
        return str(decompressed_path(file_obj.filepath))
    return None


def _is_executable_file(path):
    return bool(path) and os.path.isfile(path) and (sys.platform == 'win32' or os.access(path, os.X_OK))


def find_hacbrewpacklz(opts=None):
    """Locate the hacBrewPackLZ executable, or return None if auto-detection finds nothing.

    Raises RuntimeError if an explicitly configured binary_path does not exist or is not executable.
    """
    hbp_opts = (opts or {}).get('hacbrewpacklz') or {}
    configured = (hbp_opts.get('binary_path') or '').strip()
    if configured:
        if _is_executable_file(configured):
            return os.path.abspath(configured)
        resolved = shutil.which(configured)
        if resolved:
            return resolved
        raise RuntimeError(f'Configured hacBrewPackLZ binary not found or not executable: {configured}')

    for env_var in HACBREWPACKLZ_ENV_VARS:
        env_val = (os.environ.get(env_var) or '').strip()
        if not env_val:
            continue
        if _is_executable_file(env_val):
            return os.path.abspath(env_val)
        resolved = shutil.which(env_val)
        if resolved:
            return resolved

    for name in HACBREWPACKLZ_BIN_NAMES:
        resolved = shutil.which(name)
        if resolved:
            return resolved

    for base_dir in (CONFIG_DIR, DATA_DIR):
        for name in HACBREWPACKLZ_BIN_NAMES:
            candidate = os.path.join(base_dir, name)
            if _is_executable_file(candidate):
                return os.path.abspath(candidate)
    return None


def hacbrewpacklz_status(opts=None):
    """Safe availability summary for Settings/UI without raising."""
    try:
        path = find_hacbrewpacklz(opts)
        return {'available': path is not None, 'path': path, 'error': None}
    except RuntimeError as e:
        return {'available': False, 'path': None, 'error': str(e)}


def hacbrewpacklz_staging_paths(out_dir, source):
    """Hidden staging paths used while hacBrewPackLZ writes and verifies an output NSP."""
    staged = Path(out_dir) / f'.{Path(source).name}.hacbrewpacklz.tmp'
    part = Path(str(staged) + '.part')
    return staged, part


def _use_block(ext, opts):
    """Solid vs block selection, mirroring nsz's own default (block for XCI)."""
    mode = opts.get('mode', 'auto')
    if mode == 'block':
        return True
    if mode == 'solid':
        return False
    return ext == 'xci'


def _nca_content_hashes(path, sri=None):
    """Map each NCA's identity (name minus .nca/.ncz) to the sha256 of its content."""
    path = Path(path)
    is_xci = path.suffix.lower() in ('.xci', '.xcz')
    hashes = {}
    with open_container(path) as container:
        members = (f for part in container.hfs0 for f in part) if is_xci else iter(container)
        for f in members:
            if f._path.endswith('.ncz'):
                _, hexhash = _decompress_ncz(f, None, sri, None)
            elif f._path.endswith('.nca'):
                h = _sha256()
                f.seek(0)
                while not f.eof():
                    h.update(f.read(0x100000))
                hexhash = h.hexdigest()
            else:
                continue
            hashes[f._path[:-4]] = hexhash
    return hashes


def _verify_roundtrip(source, out, progress):
    """Confirm compression didn't corrupt content: every NCA must decompress back to
    the same hash of its source counterpart. Raises VerificationException otherwise."""
    src = _nca_content_hashes(source)
    got = _with_progress(lambda sri: _nca_content_hashes(out, sri), progress, COMPRESS_SPAN, 100 - COMPRESS_SPAN)
    corrupted = sorted(k for k in src if k in got and got[k] != src[k])
    missing = sorted(k for k in src if k not in got)
    unexpected = sorted(k for k in got if k not in src)
    if corrupted or missing or unexpected:
        raise VerificationException(
            f'Round-trip verification failed for {source.name}: '
            f'{len(corrupted)} corrupted, {len(missing)} missing, {len(unexpected)} unexpected NCA(s)')


def _terminate_subprocess(proc):
    """Best-effort termination of hacbrewpacklz (and its process group on POSIX)."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name != 'nt':
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            if os.name != 'nt':
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


def _run_hacbrewpacklz(cmd, progress=None):
    """Execute hacbrewpacklz, stream progress monotonically, and raise on failure."""
    popen_kwargs = {
        'stdout': subprocess.PIPE,
        'stderr': subprocess.STDOUT,
        'text': True,
        'encoding': 'utf-8',
        'errors': 'replace',
        'bufsize': 1,
    }
    if os.name != 'nt':
        popen_kwargs['start_new_session'] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    is_main = threading.current_thread() is threading.main_thread()
    prev_sigterm = None

    if is_main:
        def _on_sigterm(signum, frame):
            _terminate_subprocess(proc)
            if callable(prev_sigterm):
                prev_sigterm(signum, frame)
            raise SystemExit(128 + signum)
        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    recent_lines = deque(maxlen=30)
    error_lines = []
    last_pct = -1
    in_verify = False

    def emit(pct):
        nonlocal last_pct
        if progress is not None and pct > last_pct:
            last_pct = pct
            progress(pct)

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            recent_lines.append(line)
            if line.startswith(('Error:', 'FAILED:')):
                error_lines.append(line)
            if line.startswith('Verifying '):
                in_verify = True
                emit(COMPRESS_SPAN)
                continue
            if not in_verify and line.startswith(('Compressing RomFS:', 'Checking RomFS:')):
                match = _HBP_PROGRESS_RE.search(line)
                if match:
                    pct = int(COMPRESS_SPAN * min(1.0, float(match.group(1)) / 100.0))
                    emit(pct)
        returncode = proc.wait()
    except BaseException:
        _terminate_subprocess(proc)
        raise
    finally:
        if is_main and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)

    if returncode != 0:
        detail = '; '.join(error_lines) if error_lines else ' | '.join(list(recent_lines)[-5:])
        raise RuntimeError(f'hacBrewPackLZ failed (exit {returncode}): {detail or "unknown error"}')
    emit(100)


def _run_hacbrewpacklz_convert(source, out_dir, opts, *, compress, progress=None):
    """Run hacBrewPackLZ in `out_dir` via a hidden staging file and move onto final output."""
    _ensure_keys()
    binary = find_hacbrewpacklz(opts)
    if not binary:
        raise RuntimeError(
            'hacBrewPackLZ binary not found. Install hacbrewpacklz on PATH, place it in '
            'the config directory, or configure its binary path in Settings.'
        )

    source = Path(source).resolve()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    final_name = compressed_path(source, opts).name if compress else decompressed_path(source).name
    final_out = out_dir / final_name
    staged, part = hacbrewpacklz_staging_paths(out_dir, source)

    hbp_opts = (opts or {}).get('hacbrewpacklz') or {}
    level = int(hbp_opts.get('level', 9))
    if not 1 <= level <= 12:
        raise ValueError(f'hacBrewPackLZ level must be between 1 and 12 (got {level})')
    block_size = str(hbp_opts.get('block_size', '64K')).upper()
    if block_size not in HACBREWPACKLZ_BLOCK_SIZES:
        raise ValueError(f'hacBrewPackLZ block_size must be one of {HACBREWPACKLZ_BLOCK_SIZES} (got {block_size})')
    threads = int(hbp_opts.get('threads', 0))

    staged.unlink(missing_ok=True)
    part.unlink(missing_ok=True)

    cmd = [
        binary,
        'compress',
        '-k', KEYS_FILE,
        str(source),
        '-o', str(staged),
        '--tempdir', str(out_dir),
        '--verify',
    ]
    if compress:
        cmd.extend(['--level', str(level), '--blocksize', block_size])
    else:
        cmd.append('--nocompress')
    if threads > 0:
        cmd.extend(['--threads', str(threads)])

    try:
        logger.info(f'Running hacBrewPackLZ ({"compress" if compress else "decompress"}): {source.name}')
        _run_hacbrewpacklz(cmd, progress=progress)
        if not staged.is_file():
            raise RuntimeError(f'hacBrewPackLZ produced no output for {source.name}')
        os.replace(staged, final_out)
    except BaseException:
        staged.unlink(missing_ok=True)
        part.unlink(missing_ok=True)
        if final_out.resolve() != source:
            final_out.unlink(missing_ok=True)
        raise
    return final_out


def _compress_nsz(source, out_dir, opts, progress=None):
    source = Path(source).resolve()
    out_dir = Path(out_dir)
    ext = source.suffix.lstrip('.').lower()
    level = int(opts.get('level', 18))
    long_mode = bool(opts.get('long_distance', False))
    threads = int(opts.get('threads', 0)) or -1
    use_block = _use_block(ext, opts)

    def _solid(sri):
        report, key = sri if sri else ({}, 0)
        solid_threads = threads if threads > 0 else 3
        return nsz.solidCompress(source, level, True, False, long_mode, out_dir, solid_threads, report, key, None)

    def _block(sri):
        report, key = sri if sri else ({}, 0)
        bs = int(opts.get('block_size_exponent', 20))
        block_threads = threads if threads > 0 else cpu_count()
        return nsz.blockCompress(source, level, True, False, long_mode, bs, out_dir, block_threads, report, key)

    out = Path(_with_progress(_block if use_block else _solid, progress, 0, COMPRESS_SPAN))
    if not out.is_file():
        raise RuntimeError(f'Compression produced no output for {source.name}')

    try:
        logger.info(f'Verifying compressed file (NCA round-trip): {out.name}')
        _verify_roundtrip(source, out, progress)
    except BaseException:
        out.unlink(missing_ok=True)  # never leave an unverified/partial output behind
        raise
    return out


def compress_to(source, out_dir, opts, progress=None):
    """Compress source into out_dir, verify it, and return the compressed file path."""
    if backend_of(opts) == BACKEND_HACBREWPACKLZ:
        return _run_hacbrewpacklz_convert(source, out_dir, opts, compress=True, progress=progress)
    _ensure_keys()
    return _compress_nsz(source, out_dir, opts, progress=progress)


def decompress_to(source, out_dir, progress=None, opts=None):
    """Decompress source into out_dir and return the decompressed file path."""
    source_path = Path(source)
    if source_path.suffix.lstrip('.').lower() == 'nsp':
        return _run_hacbrewpacklz_convert(source_path, out_dir, opts, compress=False, progress=progress)
    _ensure_keys()
    source = source_path.resolve()
    out_dir = Path(out_dir)
    out = out_dir / decompressed_path(source).name
    try:
        _with_progress(lambda sri: nsz.decompress(source, out_dir, False, sri), progress, 0, 100)
    except BaseException:
        out.unlink(missing_ok=True)  # never leave a partial output behind
        raise
    if not out.is_file():
        raise RuntimeError(f'Decompression produced no output for {source.name}')
    return out
