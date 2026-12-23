# Adapted from archived music_quality_v2.py; explicit tools, no site bootstrap or CLI.
#!/usr/bin/env python3

import argparse
import json
import re
import subprocess
from . import worker_runtime
import sys
import tempfile

from array import array
from pathlib import Path

from mutagen import File
from . import formats, scanner


LOSSLESS_FORMATS = {
    "aiff", "wav", "flac", "alac", "ape", "wavpack", "wmalossless"
}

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
            "format=format_name,duration,size,bit_rate:"
            "format_tags:stream_tags"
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


def collect_tag_text(audio, probe):
    values = []

    # FFprobe container and stream metadata.
    for section in ("format", "streams"):
        items = (
            [probe.get("format", {})]
            if section == "format"
            else probe.get("streams", [])
        )

        for item in items:
            for tag in (item.get("tags") or {}).values():
                values.append(str(tag))

    # Mutagen metadata.
    if audio and audio.tags:
        try:
            for key in audio.tags.keys():
                for value in audio.tags.get(key, []):
                    values.append(str(value))
        except Exception:
            pass

    # Encoder-specific information.
    info = audio.info if audio else None

    for attribute in (
        "encoder_info",
        "encoder_settings",
        "bitrate_mode"
    ):
        value = getattr(info, attribute, None) if info else None

        if value is not None:
            values.append(str(value))

    return " ".join(values)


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

    if not bitrate and audio:
        bitrate = number(
            getattr(audio.info, "bitrate", None)
        )

    if not bitrate:
        bitrate = number(
            (probe.get("format") or {}).get("bit_rate")
        )

    return bitrate


@worker_runtime.decorate('FFmpeg: infer PCM precision')
def infer_pcm_precision(path, ffmpeg):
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
        "-hide_banner",
        "-v", "error",
        "-i", str(path),
        "-map", "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-c:a", "pcm_s32le",
        "-f", "s32le",
        "pipe:1"
    ]

    # Keep stderr out of a second pipe: a noisy failed decoder must not
    # deadlock while stdout is being consumed. Bound diagnostic reads.
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors)
        aggregate = 0
        nonzero_samples = 0
        try:
            while True:
                chunk = process.stdout.read(1024 * 1024)
                if not chunk:
                    break
                if len(chunk) % 4:
                    raise RuntimeError("Incomplete signed 32-bit PCM sample")

                samples = array("i")
                samples.frombytes(chunk)
                if sys.byteorder != "little":
                    samples.byteswap()
                for sample in samples:
                    value = sample & 0xFFFFFFFF
                    if value:
                        aggregate |= value
                        nonzero_samples += 1

            return_code = process.wait()
            if return_code != 0:
                errors.seek(0)
                raise RuntimeError("PCM precision analysis failed: "
                                   + errors.read(8192).decode("utf-8", errors="replace"))

            if not nonzero_samples or not aggregate:
                return None, {
                    "status": "NO_NONZERO_SAMPLES",
                    "nonzero_samples": nonzero_samples
                }

            trailing_zero_bits = (aggregate & -aggregate).bit_length() - 1
            observed_depth = 32 - trailing_zero_bits
            return observed_depth, {
                "status": "ANALYZED",
                "nonzero_samples": nonzero_samples,
                "trailing_zero_bits": trailing_zero_bits,
                "observed_bit_depth": observed_depth
            }
        finally:
            try:
                if process.poll() is None:
                    process.kill()
                    process.wait()
            finally:
                process.stdout.close()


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


def classify_mp3(bitrate, text, audio):
    """Preserve known presets; use conservative existing rank buckets otherwise.

    Never infer a LAME preset from arbitrary song metadata or average bitrate.
    The estimate is a sorting policy, not an encoder-quality measurement.
    """
    info = audio.info if audio else None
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


def classify_lossy(
    family,
    bitrate,
    text,
    audio
):
    kbps = bitrate / 1000.0
    upper = text.upper()

    if family == "mp3":
        return classify_mp3(bitrate, text, audio)

    if family == "aac":
        if re.search(r"\bVBR\b|VARIABLE BITRATE", upper):
            return 15, "encoder_metadata"

        matched = nearest_bitrate(
            kbps, [320, 256, 192], tolerance=6
        )

        if matched == 320:
            return 12, "average_bitrate"

        if matched == 256:
            return 17, "average_bitrate"

        if matched == 192:
            return 24, "average_bitrate"

        for threshold, rank in ((320, 12), (256, 17), (192, 24)):
            if kbps >= threshold:
                return rank, "estimated_aac_average_bitrate"
        return (29, "estimated_aac_average_bitrate") if kbps > 0 else (None, "unidentified_aac")

    if family == "ogg":
        # Require an explicit encoder quality setting.
        match = re.search(
            r"(?:-Q\s*|Q(?:UALITY)?\s*[:=]?\s*)"
            r"(10|9|8|7|6|5)\b",
            upper
        )

        if match:
            quality = int(match.group(1))
            ranks = {
                10: 11,
                9: 13,
                8: 18,
                7: 21,
                6: 25,
                5: 28
            }

            return ranks[quality], "encoder_quality_setting"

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
    text,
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

    return classify_lossy(
        family,
        bitrate,
        text,
        audio
    )


def source_profile(family, rank, bit_depth):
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
        if rank == 14:
            return "mp3-320kbps"
        if rank == 29:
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



def classify_file(path, args):
    if not path.is_file():
        raise ValueError("Input file does not exist.")

    probe = run_ffprobe(path, args.ffprobe)
    stream = probe["streams"][0]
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
    bitrate = get_bitrate(stream, probe, audio)

    tags_text = collect_tag_text(audio, probe)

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
            observed_depth, pcm_details = infer_pcm_precision(path, args.ffmpeg)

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
            precision["error"] = str(error)

            # Fail closed for declared 24-bit-or-higher sources.
            if declared_depth > 16:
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
            tags_text,
            audio,
            args.lossless_verdict,
            args.lossless_codec_guess,
            scan_validated
        )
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
        source_profile(family, rank, effective_depth or 0)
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
            "channels": number(stream.get("channels")),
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
                rank is not None and rate_pass and (not lossless_format or screen_passed)
            )
        }
    }

    return result


