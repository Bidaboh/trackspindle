"""Validate actual scanner output and source audio parameters."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
from . import worker_runtime


VERDICTS = frozenset(('GENUINE', 'TRANSCODED', 'SUSPICIOUS', 'INCONCLUSIVE'))
REPORT_LIMIT = 2 * 1024 * 1024


class ScannerError(RuntimeError):
    pass


def require(ok, message):
    if not ok:
        raise ScannerError(message)


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def validate_report(report, source):
    """Match the archived scanner's report contract, fail closed on partial scans."""
    require(isinstance(report, dict), 'Invalid scanner report')
    require(report.get('errors') == [] and report.get('skipped') == [],
            'Incomplete scanner report')
    rows = report.get('results')
    require(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict),
            'Expected one scanner result')
    scan = rows[0]
    require(scan.get('path') == str(source), 'Scanner result source differs')
    verdict = scan.get('transcode_verdict')
    require(isinstance(verdict, str) and verdict in VERDICTS, 'Unsupported scanner verdict')
    confidence = scan.get('confidence')
    require(type(confidence) in (int, float) and 0 <= confidence <= 1
            and math.isfinite(confidence), 'Invalid scanner confidence')
    guess = scan.get('codec_guess')
    require(guess is None or (isinstance(guess, str) and len(guess) <= 256),
            'Invalid scanner codec guess')
    for key in ('sample_rate', 'channels'):
        require(type(scan.get(key)) is int and scan[key] > 0, 'Invalid scanner audio parameters')
    # Upstream AnalysisResult serializes Option<u16> as an integer or null.
    require('bits_per_sample' in scan, 'Missing scanner bit depth field')
    depth = scan['bits_per_sample']
    require(depth is None or (type(depth) is int and 0 < depth <= 64), 'Invalid scanner bit depth')
    return scan


def validate_audio_parameters(scan, audio):
    """Cross-check a validated scanner row against independent probe evidence.

    flaccheck 0.1.2 may report null for bits_per_sample (Symphonia's
    optional bits_per_coded_sample). Do not infer or overwrite that value.
    A reported depth must agree with the independently declared depth.
    Effective PCM precision is assessed separately by the quality classifier.
    """
    for key in ('sample_rate', 'channels'):
        value = audio.get(key)
        require(type(value) is int and value > 0 and value == scan.get(key),
                'Scanner/classifier '+key+' mismatch: scanner='+str(scan.get(key))+' independent='+str(value))
    declared = audio.get('declared_bit_depth')
    require(type(declared) is int and 0 < declared <= 64,
            'Independent declared bit depth unavailable')
    depth = scan['bits_per_sample']
    require(depth is None or (type(depth) is int and depth == declared),
            'Scanner/classifier bit depth mismatch')


def canonical_regular(path):
    require(isinstance(path, Path) and path.is_absolute()
            and path.resolve(strict=True) == path and stat.S_ISREG(path.lstat().st_mode),
            'Expected canonical regular file')


@worker_runtime.decorate('FLACCheck: scan audio authenticity')
def scan_file(binary, source, *, mode='max', timeout=300):
    require(mode in ('max', 'balanced'), 'Unsupported lossless scanner mode')
    canonical_regular(binary)
    canonical_regular(source)
    require(os.access(binary, os.X_OK), 'Scanner not executable')
    original = sha(source)
    from .erase_paths import temporary_directory
    with temporary_directory(prefix='scanner-report-') as tmp:
        output = Path(tmp) / 'report.json'
        # Preserve per-detector explanations in either scan mode.
        subprocess.run([str(binary), 'scan', str(source), '--mode', mode,
                        '--explain', '--format', 'json', '--quiet', '--workers', '1',
                        '-o', str(output)], check=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
        canonical_regular(output)
        require(output.stat().st_size <= REPORT_LIMIT, 'Oversized scanner report')
        with output.open('rb') as stream:
            raw = stream.read(REPORT_LIMIT + 1)
        require(len(raw) <= REPORT_LIMIT, 'Oversized scanner report')
        try:
            report = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ScannerError('Invalid scanner JSON') from None
        result = validate_report(report, source)
    require(sha(source) == original, 'Source changed during scan')
    return result

