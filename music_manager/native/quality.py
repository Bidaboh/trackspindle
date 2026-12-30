# Adapted from archived music_quality_v2.py; explicit tools, no site bootstrap or CLI.
#!/usr/bin/env python3

import argparse
import json
import os
import re
import selectors
import subprocess
from . import worker_runtime
import numpy as np
from time import monotonic

from pathlib import Path

from mutagen import File
from . import formats, pcm, scanner


LOSSLESS_FORMATS = {
    "aiff", "wav", "flac", "alac", "ape", "wavpack", "wmalossless"
}

PCM_PRECISION_TIMEOUT = 300

RANK_LABELS = {
    1: "AIFF 24-bit or higher",
    2: "WAV 24-bit",
    3: "ALAC 24-bit",
    4: "FLAC 24-bit",
    5: "AIFF",
    6: "WAV",
    7: "FLAC",
    8: "ALAC",
    9: "APE",
    10: "WavPack",
    11: "OGG Vorbis Q10",
    12: "AAC 320kbps",
    13: "OGG Vorbis Q9",
    14: "MP3 320kbps",
    15: "AAC VBR",
    16: "MP3 VBR V0",
    17: "AAC 256kbps",
    18: "OGG Vorbis Q8",
    19: "MP3 256kbps",
    20: "MP3 VBR V2",
    21: "OGG Vorbis Q7",
    22: "MP3 224kbps",
    23: "WMA",
    24: "AAC 192kbps",
    25: "OGG Vorbis Q6",
    26: "MP3 192kbps",
    27: "MP3 160kbps",
    28: "OGG Vorbis Q5",
    29: "MP3 128kbps or less"
}


@worker_runtime.decorate('FFprobe: inspect source stream')
def run_ffprobe(path, executable):
    command = [
        executable,
        "-v", "error", "-protocol_whitelist", "file,pipe",
        "-select_streams", "a:0",
        "-show_entries",
        (
            "stream=codec_name,profile,sample_fmt,"
            "sample_rate,channels,bits_per_sample,"
            "bits_per_raw_sample,bit_rate:"
            "format=format_name,duration,size,bit_rate"
        ),
        "-of", "json",
        str(path)
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=60
    )

    if result.returncode != 0:
        raise RuntimeError(
            "FFprobe failed: " + result.stderr
        )

    data = json.loads(result.stdout)

    if not data.get("streams"):
        raise RuntimeError("No audio stream detected.")

    return data


def number(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def determine_family(codec, format_name, extension):
    family=formats.lossless_family(extension,codec,format_name)
    if family: return family
    if not formats.supported_lossy(extension,codec,format_name): return "unknown"
    return {"vorbis":"ogg", "opus":"opus", "aac":"aac", "mp3":"mp3"}.get(codec,"wma")

def get_bit_depth(stream, audio, codec):
    depth = number(stream.get("bits_per_raw_sample"))

    if not depth:
        depth = number(stream.get("bits_per_sample"))

    # Mutagen often provides the actual source bit depth.
    info = audio.info if audio else None

    if not depth and info:
        depth = number(
            getattr(info, "bits_per_sample", None)
        )

    # For uncompressed PCM, sample_fmt can be a useful fallback.
    if not depth and codec.startswith("pcm_"):
        sample_fmt = str(stream.get("sample_fmt") or "")

        match = re.search(r"^[su](8|16|24|32|64)", sample_fmt)

        if match:
            depth = int(match.group(1))

    return depth


def get_bitrate(stream, probe, audio):
    bitrate = number(stream.get("bit_rate"))

    if not bitrate and audio is not None:
        bitrate = number(
            getattr(audio.info, "bitrate", None)
        )

    if bitrate > 0:
        return bitrate, True
    # Container bitrate can include artwork, padding and other tag bytes.
    # Preserve it for display and playback sorting only.
    return number((probe.get("format") or {}).get("bit_rate")), False


@worker_runtime.decorate('FFmpeg: infer PCM precision')
def infer_pcm_precision(path, ffmpeg, channels, *, pcm_digest=None):
    """
    Decode audio as signed 32-bit PCM and determine the minimum
    number of significant sample bits actually observed.

    FFmpeg left-aligns lower-depth PCM in its 32-bit output:
      16-bit PCM -> 16 lowest bits zero
      24-bit PCM -> 8 lowest bits zero

    An aggregate bitwise OR identifies the lowest bit position
    that is actually used anywhere in the decoded audio.
    """

    command = [
        ffmpeg,
        "-hide_banner", "-nostdin",
        "-v", "error", "-xerror", *pcm.LOCAL_INPUT,
        "-i", str(path),
        "-map", "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-c:a", "pcm_s32le",
        "-f", "s32le",
        "pipe:1"
    ]

    # Bound both reads and process exit, even if the decoder stops writing
    # or closes its pipes and hangs. Never buffer a whole track or error log.
    deadline = monotonic() + PCM_PRECISION_TIMEOUT
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    errors = bytearray()
    aggregate = nonzero_samples = decoded = 0
    tail = b""
    try:
        with process.stdout, process.stderr, selectors.DefaultSelector() as streams:
            for pipe in (process.stdout, process.stderr):
                os.set_blocking(pipe.fileno(), False)
                streams.register(pipe, selectors.EVENT_READ)
            while streams.get_map():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("PCM precision decode timed out")
                for key, _ in streams.select(remaining):
                    try:
                        chunk = os.read(key.fd, 256 * 1024)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        streams.unregister(key.fileobj)
                        continue
                    if key.fileobj is process.stderr:
                        errors.extend(chunk[:8192-len(errors)])
                        continue
                    # A pipe read may end in the middle of an s32le sample.
                    # Include every original byte once, before carrying partial samples.
                    if pcm_digest is not None:
                        pcm_digest.update(chunk)
                    decoded += len(chunk)
                    chunk = tail + chunk
                    end = len(chunk) - len(chunk) % 4
                    tail = chunk[end:]
                    samples = np.frombuffer(chunk, dtype='<u4', count=end // 4)
                    aggregate |= int(np.bitwise_or.reduce(samples, initial=0))
                    nonzero_samples += int(np.count_nonzero(samples))
        if process.wait(timeout=max(0, deadline - monotonic())) != 0:
            raise RuntimeError("PCM precision analysis failed: "
                               + errors.decode("utf-8", errors="replace"))
    except subprocess.TimeoutExpired:
        raise TimeoutError("PCM precision decode timed out") from None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)

    if channels <= 0 or not decoded or decoded % (4 * channels):
        raise RuntimeError("Empty or incomplete signed 32-bit PCM output")
    if not nonzero_samples:
        return None, {"status": "NO_NONZERO_SAMPLES", "nonzero_samples": 0}

    trailing_zero_bits = (aggregate & -aggregate).bit_length() - 1
    observed_depth = 32 - trailing_zero_bits
    return observed_depth, {
        "status": "ANALYZED",
        "nonzero_samples": nonzero_samples,
        "trailing_zero_bits": trailing_zero_bits,
        "observed_bit_depth": observed_depth
    }


def nearest_bitrate(kbps, supported, tolerance=5):
    if kbps <= 0:
        return None

    matches = [
        value for value in supported
        if abs(kbps - value) <= tolerance
    ]

    return min(
        matches,
        key=lambda value: abs(kbps - value)
    ) if matches else None


def classify_mp3(bitrate, audio):
    """Preserve known presets; use conservative existing rank buckets otherwise.

    Never infer a LAME preset from arbitrary song metadata or average bitrate.
    The estimate is a sorting policy, not an encoder-quality measurement.
    """
    info = getattr(audio, "info", None)
    mode = str(getattr(info, "bitrate_mode", "")).upper()
    settings = str(getattr(info, "encoder_settings", "") or "").upper()
    kbps = bitrate / 1000.0
    if kbps <= 0:
        return None, "unidentified_mp3_bitrate"
    if "CBR" not in mode and "ABR" not in mode:
        if re.search(r"(?:-V\s*0\b|VBR\s*V?0\b|\bV0\b)", settings):
            return 16, "encoder_settings"
        if re.search(r"(?:-V\s*2\b|VBR\s*V?2\b|\bV2\b)", settings):
            return 20, "encoder_settings"
    supported = {320: 14, 256: 19, 224: 22, 192: 26, 160: 27}
    if "CBR" in mode:
        matched = nearest_bitrate(kbps, list(supported), 5)
        if matched:
            return supported[matched], "confirmed_cbr"
        if kbps <= 128:
            return 29, "confirmed_cbr_low_bitrate"
    # 320 CBR gets its own rank only with corroborating encoder mode.
    # Unknown and variable bitrates are rounded DOWN into a bucket.
    for threshold in (256, 224, 192, 160):
        if kbps >= threshold:
            return supported[threshold], "estimated_mp3_average_bitrate"
    return 29, "estimated_mp3_average_bitrate"


def classify_lossy(family, bitrate, audio):
    # Only use properties parsed from the audio stream. Descriptive metadata
    # (including free-text encoder tags) is preserved separately by the adapter.
    kbps = bitrate / 1000.0
    info = getattr(audio, "info", None)

    if family == "mp3":
        return classify_mp3(bitrate, audio)

    if family == "aac":
        mode = str(getattr(info, "bitrate_mode", "")).upper().rsplit(".", 1)[-1]
        if mode == "VBR":
            return 15, "aac_stream_vbr"

        matched = nearest_bitrate(
            kbps, [320, 256, 192], tolerance=6
        )

        for threshold, rank in ((320, 12), (256, 17), (192, 24)):
            if matched == threshold or kbps >= threshold:
                return rank, "estimated_aac_average_bitrate"
        return (29, "estimated_aac_average_bitrate") if kbps > 0 else (None, "unidentified_aac")

    if family == "ogg":
        settings = str(getattr(info, "encoder_settings", "") or "").upper()
        presets = re.findall(r"(?:^|\s)(?:-Q\s*|Q(?:UALITY)?\s*[:=]?\s*)(10|[5-9])(?=\s|$)", settings)
        if len(presets) == 1:
            quality = int(presets[0])
            ranks = {
                10: 11,
                9: 13,
                8: 18,
                7: 21,
                6: 25,
                5: 28
            }

            return ranks[quality], "vorbis_stream_quality"

        return (29, "estimated_vorbis_average_bitrate") if kbps > 0 else (None, "vorbis_quality_not_known")

    if family == "opus":
        return (29, "estimated_opus_average_bitrate") if kbps > 0 else (None, "opus_bitrate_unknown")

    if family == "wma":
        return 23, "estimated_wma_average_bitrate"

    return None, "unsupported_codec"


def classify_quality(
    family,
    codec,
    bit_depth,
    bitrate,
    audio,
    verdict,
    codec_guess,
    scan_validated=False
):
    if family in LOSSLESS_FORMATS:

        if not scan_validated:
            return None, "lossless_scan_not_validated"

        # A FLAC container can conceal lossy-source audio.
        if verdict == "TRANSCODED":

            match = re.search(
                r"MP3\s*~?\s*(\d+)\s*KBPS",
                str(codec_guess or '').upper()
            )

            if match:
                source_rate = int(match.group(1))

                if source_rate <= 128:
                    return 29, "detected_lossy_source_mp3"

                if source_rate >= 320:
                    return 14, "detected_lossy_source_mp3"

                ranks = {
                    160: 27,
                    192: 26,
                    224: 22,
                    256: 19
                }

                if source_rate in ranks:
                    return ranks[source_rate], "detected_lossy_source_mp3"

            return None, "transcoded_source_needs_review"

        if verdict not in ("GENUINE", "INCONCLUSIVE"):
            return None, "lossless_screen_not_passed"

        if family == "aiff":
            if bit_depth >= 24:
                return 1, "codec_and_bit_depth"
            if bit_depth >= 16:
                return 5, "codec_and_bit_depth"

        if family == "wav":
            if bit_depth >= 24:
                return 2, "codec_and_bit_depth"
            if bit_depth >= 16:
                return 6, "codec_and_bit_depth"

        if family == "alac":
            if bit_depth >= 24:
                return 3, "codec_and_bit_depth"
            if bit_depth >= 16:
                return 8, "codec_and_bit_depth"

        if family == "flac":
            if bit_depth >= 24:
                return 4, "codec_and_bit_depth"
            if bit_depth >= 16:
                return 7, "codec_and_bit_depth"

        if family == "ape":
            return 9, "screened_lossless_codec"

        if family in ("wavpack", "wmalossless"):
            return 10, "screened_lossless_codec"

        return None, "unsupported_bit_depth"

    return classify_lossy(family, bitrate, audio)


def source_profile(family, rank, bit_depth, *, bitrate=None):
    if family == "aiff":
        if rank == 1 and bit_depth >= 24:
            return "aiff-24bit"
        if rank == 5 and bit_depth == 16:
            return "aiff-16bit"

    if family == "flac":
        if rank == 4 and bit_depth >= 24:
            return "flac-24bit"
        if rank == 7 and bit_depth == 16:
            return "flac-16bit"

    if family == "mp3":
        # Sorting buckets include nearby rates and the whole low-rate band.
        # An exact source profile requires the matching audio stream rate.
        if rank == 14 and bitrate == 320000:
            return "mp3-320kbps"
        if rank == 29 and bitrate == 128000:
            return "mp3-128kbps"

    return None


def compatible_output_profiles(bit_depth):
    profiles = []

    if bit_depth >= 24:
        profiles.extend([
            "aiff-24bit",
            "flac-24bit"
        ])

    if bit_depth >= 16:
        profiles.extend([
            "aiff-16bit",
            "flac-16bit"
        ])

    if bit_depth >= 16:
        profiles.extend([
            "mp3-320kbps",
            "mp3-128kbps"
        ])

    return profiles



def classify_file(path, args, *, decoded_precision=None, probe=None):
    if not path.is_file():
        raise ValueError("Input file does not exist.")

    if probe is None:
        probe = run_ffprobe(path, args.ffprobe)
        stream = probe['streams'][0]
    else:
        stream = next((s for s in probe['streams'] if s.get('codec_type') == 'audio'), None)
    if stream is None:
        raise RuntimeError('No audio stream detected.')
    format_info = probe.get("format") or {}

    codec = str(stream.get("codec_name") or "").lower()
    format_name = str(format_info.get("format_name") or "")
    extension = path.suffix.lower()

    family = determine_family(
        codec,
        format_name,
        extension
    )

    audio = File(str(path))
    if family == "wavpack" and not formats.wavpack_pure(path):
        raise ValueError("Hybrid or invalid WavPack is not qualified as lossless")

    # Preserve the container's declared bit depth.
    declared_depth = get_bit_depth(
        stream,
        audio,
        codec
    )

    sample_rate = number(stream.get("sample_rate"))
    bitrate, stream_bitrate = get_bitrate(stream, probe, audio)
    channels = number(stream.get("channels"))

    # Initialize precision assessment.
    effective_depth = declared_depth or None

    precision = {
        "status": "NOT_APPLICABLE",
        "declared_bit_depth": declared_depth,
        "observed_bit_depth": None,
        "effective_bit_depth": effective_depth,
        "padding_detected": False
    }

    # Eligibility and authenticity are separate: only independently
    # validated scans can pass the transcode screen. Apply exactly the same
    # PCM precision safeguards to either acceptable verdict.
    lossless_format = family in LOSSLESS_FORMATS
    scan_validated = (lossless_format and getattr(args, "scan_validated", False) is True
                      and args.lossless_verdict in scanner.VERDICTS)
    screen_passed = scan_validated and args.lossless_verdict in ("GENUINE", "INCONCLUSIVE")
    if screen_passed:
        try:
            if decoded_precision is not None and decoded_precision[:2] == (sample_rate, channels):
                observed_depth, pcm_details = decoded_precision[2]
            else:
                observed_depth, pcm_details = infer_pcm_precision(path, args.ffmpeg, channels)

            precision.update(pcm_details)
            precision["declared_bit_depth"] = declared_depth

            if observed_depth is not None:
                precision["observed_bit_depth"] = observed_depth

                if not declared_depth:
                    effective_depth = observed_depth

                elif declared_depth - observed_depth >= 4:
                    # Suspect padded or expanded bit depth.
                    effective_depth = observed_depth
                    precision["padding_detected"] = True

                else:
                    # Minor unused lower bits do not automatically
                    # prove that the declared source depth is false.
                    effective_depth = declared_depth

            elif declared_depth <= 16:
                # A declared 16-bit-or-lower source cannot qualify
                # for the 24-bit category anyway.
                effective_depth = declared_depth

            else:
                # Do not grant a high-resolution classification
                # when the PCM analysis could not establish it.
                effective_depth = None

        except Exception as error:
            precision["status"] = "ANALYSIS_FAILED"
            # Keep external decoder output and source metadata out of JSONB.
            precision["error"] = ("PCM precision decode timed out"
                                  if isinstance(error, (TimeoutError, subprocess.TimeoutExpired))
                                  else "PCM precision analysis failed (" + type(error).__name__ + ")")

            # Only a successful decode can distinguish valid digital silence
            # from a broken or interrupted stream, even at 16 bits.
            effective_depth = None

    rank = None
    method = "unclassified"

    # Lossy formats do not have a meaningful PCM bit depth.
    # Their quality rank is determined by codec, bitrate,
    # and available encoder metadata instead.
    #
    # Lossless formats still require a known effective bit depth.
    if (
        effective_depth is not None
        or family not in LOSSLESS_FORMATS
    ):
        rank, method = classify_quality(
            family,
            codec,
            effective_depth or 0,
            bitrate,
            audio,
            args.lossless_verdict,
            args.lossless_codec_guess,
            scan_validated
        )
        if not lossless_format and rank is not None and not stream_bitrate:
            method = "estimated_container_bitrate"
    else:
        method = "effective_bit_depth_unknown"

    # The 44.1 kHz minimum applies specifically to AIFF and FLAC.
    rate_restriction_applies = family in LOSSLESS_FORMATS

    rate_pass = (
        not rate_restriction_applies
        or sample_rate >= 44100
    )

    is_verified_lossless = scan_validated and args.lossless_verdict == "GENUINE"

    album_eligible = (
        screen_passed
        and rate_pass
        and effective_depth is not None
        and effective_depth >= 16
    )
    if not lossless_format:
        eligibility_reason = "NOT_APPLICABLE"
    elif not scan_validated:
        eligibility_reason = "SCAN_NOT_VALIDATED"
    elif not screen_passed:
        eligibility_reason = "SCREEN_REJECTED"
    elif precision["status"] == "ANALYSIS_FAILED":
        eligibility_reason = "PRECISION_ANALYSIS_FAILED"
    elif not rate_pass:
        eligibility_reason = "BELOW_SAMPLE_RATE_MINIMUM"
    elif not album_eligible:
        eligibility_reason = "INSUFFICIENT_EFFECTIVE_PRECISION"
    else:
        eligibility_reason = "GENUINE" if is_verified_lossless else "ACCEPTED_INCONCLUSIVE"

    profile_candidates = (
        compatible_output_profiles(effective_depth)
        if album_eligible
        else []
    )

    profile = (
        source_profile(family, rank, effective_depth or 0,
                       bitrate=bitrate if stream_bitrate else None)
        if rank is not None
        else None
    )

    estimated_rank = method.startswith("estimated_")
    if estimated_rank:
        profile = None

    if not rate_pass:
        status = "BELOW_SAMPLE_RATE_MINIMUM"

    elif rank is None:
        status = "REVIEW_REQUIRED"

    else:
        status = "CLASSIFIED"

    # Keep the nested precision report consistent with
    # the effective depth used for quality classification.
    precision["effective_bit_depth"] = effective_depth

    result = {
        "status": status,
        "file": str(path),

        "audio": {
            "container": format_name,
            "codec": codec,
            "format_family": family,

            # Backward-compatible field: now represents
            # effective rather than merely declared depth.
            "bit_depth": effective_depth,

            "declared_bit_depth": declared_depth,
            "effective_bit_depth": effective_depth,

            "sample_rate": sample_rate,
            "channels": channels,
            "bitrate": bitrate,
            "bitrate_kbps": round(bitrate / 1000, 2),
            "duration": float(format_info.get("duration") or 0) if format_info.get("duration") not in (None,"","N/A") else 0,
            "size": number(format_info.get("size"))
        },

        "pcm_precision": precision,

        "lossless": {
            "verdict": args.lossless_verdict,
            "codec_guess": args.lossless_codec_guess,
            "scan_validated": scan_validated,
            "scan_status": "VALIDATED" if scan_validated else "NOT_SCANNED" if lossless_format else "NOT_APPLICABLE",
            "screen_passed": screen_passed,
            "verified_genuine": is_verified_lossless,
            "album_eligible": album_eligible,
            "eligibility_reason": eligibility_reason
        },

        "quality": {
            "rank": rank,
            "label": (family.upper()+" (conservative estimated rank "+str(rank)+")" if estimated_rank and family != "mp3" else "WMA Lossless" if family == "wmalossless" else RANK_LABELS.get(rank)),
            "method": method,
            "source_profile": profile,
            "estimated": estimated_rank,
            "ranking_note": (
                "Existing rank bucket based on average bitrate; not a confirmed encoder preset or CBR profile."
                if estimated_rank else None
            )
        },

        "profiles": {
            "resolution_compatible": profile_candidates,
            "note": (
                "Profiles are calculated using effective source "
                "precision, not the declared container bit depth."
            )
        },

        "eligibility": {
            "minimum_sample_rate_pass": rate_pass,
            "lossless_album_eligible": album_eligible,
            "quality_classified": rank is not None,
            "automatic_comparison_eligible": (
                rank is not None and not estimated_rank and rate_pass and (not lossless_format or screen_passed)
            )
        }
    }

    return result
