"""Probe a video, decide copy vs transcode, and run ffmpeg to produce an HLS (fMP4) stream.

Every client plays the same HLS stream. Timestamps are kept with -copyts, so after a
restart with -ss the stream still knows where it is in the film; we measure the first
segment's start time and send it to clients as `streamStart`:

    film time = video.currentTime + streamStart
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Iterable, Optional

from .addons import subtitle_lang
from .config import Settings

log = logging.getLogger("cowatch.media")

BROWSER_PIX_FMTS = {"yuv420p", "yuvj420p"}
HEVC_10BIT_PIX_FMTS = {"yuv420p10le", "yuv420p10be"}
HEVC_PIX_FMTS = BROWSER_PIX_FMTS | HEVC_10BIT_PIX_FMTS
# Subtitles inside a video file that are text (MKV's SRT and ASS, MP4's mov_text): these become
# tracks. Picture subtitles (Blu-ray PGS, DVD) cannot be turned into text.
TEXT_SUBTITLE_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}

# encoder -> (extra args, pixel format it wants)
# The graphics card encoders make -force_key_frames frames plain I frames unless told to make
# them IDR; the HLS muxer cuts only at IDR, so segments came out as long as the card's GOP
# (10.4 s with NVENC instead of 4 s): slower start and coarser seeking.
ENCODER_PRESETS: dict[str, tuple[list[str], str]] = {
    "libx264": (["-preset", "veryfast", "-tune", "film", "-profile:v", "high"], "yuv420p"),
    "h264_nvenc": (["-preset", "p5", "-rc", "vbr", "-profile:v", "high", "-forced-idr", "1"], "yuv420p"),
    "h264_qsv": (["-preset", "veryfast", "-profile:v", "high", "-forced_idr", "1"], "nv12"),
    "h264_amf": (["-quality", "balanced", "-profile:v", "high", "-forced_idr", "1"], "nv12"),
    "h264_videotoolbox": (["-profile:v", "high", "-allow_sw", "1"], "nv12"),
}
SOFTWARE_ENCODER = "libx264"
# Tried in this order with VIDEO_ENCODER=auto: NVIDIA, Intel, AMD (Apple's on a Mac).
HARDWARE_ENCODERS = ("h264_videotoolbox",) if sys.platform == "darwin" else ("h264_nvenc", "h264_qsv", "h264_amf")
_encoders: dict[str, str] = {}  # ffmpeg -> the encoder chosen for it
_encoders_lock = threading.Lock()

# Decoding on the graphics card. A 4K HEVC 10-bit film took 30 s of CPU time per 20 s of film to
# decode in software, 6.7 s with NVIDIA's decoder (cuda) and 11.5 s with Windows' own (d3d11va).
# Asked for by name, a decoder ffmpeg cannot open stops ffmpeg with an error (it does not fall
# back by itself): the test at start and the fallback in MediaSession.start_at rely on that. A
# card that opens but cannot decode one particular film's profile is fine: ffmpeg decodes that
# film in software.
HW_DECODE_CODECS = {"h264", "hevc", "av1", "vp9"}
_hwaccels: dict[tuple[str, str], Optional[str]] = {}  # (ffmpeg, encoder) -> decoder, None = CPU

# HDR films converted to SDR (normal colours), else they look grey and washed out on an ordinary
# screen. "libplacebo" does it on the graphics card through Vulkan, also scales there, and reads
# Dolby Vision; "zscale" does it on the CPU (2.4 cores busy for a 1080p picture here), and gets
# only HDR10 and HLG right, not a Dolby Vision-only film (profile 5).
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}  # PQ (HDR10, Dolby Vision 8.1) and HLG
_tonemaps: dict[str, Optional[str]] = {}  # ffmpeg -> "libplacebo" | "zscale" | None


class MediaError(Exception):
    pass


def _float(value) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result else None  # drop NaN


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


@dataclass
class ProbeInfo:
    duration: float
    size: int
    start_time: float
    format_name: str
    bitrate_kbps: int
    video: dict
    audio: list[dict]
    subtitles: list[dict] = field(default_factory=list)  # the text subtitle streams in the file

    @property
    def video_codec(self) -> str:
        return self.video.get("codec_name", "")


async def probe(cfg: Settings, source: str, timeout: float = 180) -> ProbeInfo:
    cmd = [cfg.ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", source]
    try:
        proc = await asyncio.to_thread(_run, cmd, timeout)
    except subprocess.TimeoutExpired as exc:
        raise MediaError("ffprobe timed out (torrent too slow?)") from exc
    except FileNotFoundError as exc:
        raise MediaError(f"ffprobe not found: {cfg.ffprobe}") from exc
    if proc.returncode != 0:
        raise MediaError((proc.stderr or "ffprobe failed").strip()[-400:])

    data = json.loads(proc.stdout or "{}")
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    videos = [
        s for s in streams
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not videos:
        raise MediaError("no video stream found")

    duration = _float(fmt.get("duration")) or _float(videos[0].get("duration")) or 0.0
    size = int(_float(fmt.get("size")) or 0)
    bitrate = _float(fmt.get("bit_rate"))
    if not bitrate and size and duration:
        bitrate = size * 8 / duration
    return ProbeInfo(
        duration=duration,
        size=size,
        start_time=_float(fmt.get("start_time")) or 0.0,
        format_name=fmt.get("format_name", ""),
        bitrate_kbps=int((bitrate or 0) / 1000),
        video=videos[0],
        audio=audios,
        subtitles=[s for s in streams if s.get("codec_type") == "subtitle"
                   and s.get("codec_name") in TEXT_SUBTITLE_CODECS],
    )


async def extract_subtitles(cfg: Settings, source: str, streams: list[dict], timeout: float = 900) -> dict[int, str]:
    """The text of the given subtitle streams (stream index -> SRT or ASS text), in one ffmpeg
    pass. Subtitles are spread over the whole file, so this reads all of it."""
    with tempfile.TemporaryDirectory(prefix="cowatch-subs-") as tmp:
        cmd = [cfg.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", source]
        outputs: dict[int, Path] = {}
        for stream in streams:
            fmt = "ass" if stream.get("codec_name") in ("ass", "ssa") else "srt"  # ASS keeps its line breaks
            out = Path(tmp) / f"{stream['index']}.{fmt}"
            cmd += ["-map", f"0:{stream['index']}", "-c:s", fmt, "-f", fmt, _ffmpeg_out(out)]
            outputs[stream["index"]] = out
        try:
            proc = await asyncio.to_thread(_run, cmd, timeout)
        except subprocess.TimeoutExpired as exc:
            raise MediaError("reading the subtitles took too long") from exc
        except FileNotFoundError as exc:
            raise MediaError(f"ffmpeg not found: {cfg.ffmpeg}") from exc
        texts = {}
        for index, out in outputs.items():
            try:
                text = out.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                continue
            if text.strip():
                texts[index] = text
        if not texts and proc.returncode != 0:
            raise MediaError((proc.stderr or "ffmpeg failed").strip()[-300:])
        return texts


def choose_audio(info: ProbeInfo, preferred: Optional[int] = None) -> Optional[dict]:
    """`preferred` is an index into info.audio; otherwise the default-flagged track, else the first."""
    if not info.audio:
        return None
    if preferred is not None and 0 <= preferred < len(info.audio):
        return info.audio[preferred]
    for stream in info.audio:
        if (stream.get("disposition") or {}).get("default"):
            return stream
    return info.audio[0]


def encoder_works(ffmpeg: str, encoder: str, timeout: float = 20) -> bool:
    """A dozen frames through the encoder: ffmpeg lists the graphics card encoders it was built
    with even when this computer has no such card, or its driver is too old."""
    extra, pix_fmt = ENCODER_PRESETS.get(encoder, ([], "yuv420p"))
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24",
           "-frames:v", "12", "-vf", f"format={pix_fmt}", "-c:v", encoder, *extra, "-b:v", "2000k", "-f", "null", "-"]
    try:
        return _run(cmd, timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def pick_encoder(cfg: Settings) -> str:
    """The encoder for converting: VIDEO_ENCODER if it names one; with "auto" (the default) the
    first graphics card encoder that works here, else libx264 on the CPU. Tried once per ffmpeg
    (the server does it in the background at start); slow, so not on the event loop."""
    if cfg.video_encoder != "auto":
        return cfg.video_encoder
    with _encoders_lock:
        if cfg.ffmpeg not in _encoders:
            _encoders[cfg.ffmpeg] = next((e for e in HARDWARE_ENCODERS if encoder_works(cfg.ffmpeg, e)), SOFTWARE_ENCODER)
            log.info("video encoder: %s", _encoders[cfg.ffmpeg])
        return _encoders[cfg.ffmpeg]


def give_up_on(cfg: Settings, encoder: str) -> None:
    """A graphics card encoder that passed the test but failed on a real film: libx264 from now on."""
    with _encoders_lock:
        if cfg.video_encoder == "auto" and _encoders.get(cfg.ffmpeg) == encoder:
            _encoders[cfg.ffmpeg] = SOFTWARE_ENCODER


def hwaccel_candidates(encoder: str) -> list[str]:
    if sys.platform == "darwin":
        return ["videotoolbox"]
    if os.name == "nt":
        return (["cuda"] if encoder == "h264_nvenc" else []) + ["d3d11va"]
    return []  # Linux: VAAPI wants a device path; left to the CPU


def hwaccel_works(ffmpeg: str, hwaccel: str, encoder: str, timeout: float = 20) -> bool:
    """Twelve frames made with the working encoder, decoded with `hwaccel`."""
    extra, pix_fmt = ENCODER_PRESETS.get(encoder, ([], "yuv420p"))
    with tempfile.TemporaryDirectory(prefix="cowatch-hw-") as tmp:
        sample = str(Path(tmp) / "sample.mp4")
        make = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24",
                "-frames:v", "12", "-vf", f"format={pix_fmt}", "-c:v", encoder, *extra, "-b:v", "1000k", sample]
        decode = [ffmpeg, "-hide_banner", "-loglevel", "error", "-hwaccel", hwaccel, "-i", sample, "-f", "null", "-"]
        try:
            return _run(make, timeout).returncode == 0 and _run(decode, timeout).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False


def pick_hwaccel(cfg: Settings, encoder: str) -> Optional[str]:
    """HW_DECODE: "auto" (the default) tries the candidates for this encoder once per ffmpeg;
    "off" (or "cpu") decodes in software; anything else is passed to ffmpeg's -hwaccel as is."""
    choice = cfg.hw_decode
    if choice in ("off", "cpu", "none", "0"):
        return None
    if choice != "auto":
        return choice
    key = (cfg.ffmpeg, encoder)
    with _encoders_lock:
        if key not in _hwaccels:
            _hwaccels[key] = next((h for h in hwaccel_candidates(encoder) if hwaccel_works(cfg.ffmpeg, h, encoder)), None)
            log.info("video decoder: %s", _hwaccels[key] or "CPU")
        return _hwaccels[key]


def give_up_on_hwaccel(cfg: Settings, encoder: str) -> None:
    with _encoders_lock:
        if cfg.hw_decode == "auto":
            _hwaccels[(cfg.ffmpeg, encoder)] = None


def hdr_kind(info: ProbeInfo) -> Optional[str]:
    """"pq" or "hlg" for an HDR picture, "dovi" for Dolby Vision without an HDR10 base, else None."""
    transfer = info.video.get("color_transfer")
    if transfer == "smpte2084":
        return "pq"
    if transfer == "arib-std-b67":
        return "hlg"
    for side in info.video.get("side_data_list") or []:
        if side.get("side_data_type") == "DOVI configuration record":
            return "dovi"
    return None


def _tonemap_filter(kind: str, hlg: bool, max_height: int, pix_fmt: str) -> str:
    height = f"'min({max_height},ih)'"
    if kind == "libplacebo":
        return (f"libplacebo=w=-2:h={height}:colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv:"
                f"format={pix_fmt}:tonemapping=auto")
    # zscale needs the input's colours spelled out: frames often reach the filter without them.
    trc = "arib-std-b67" if hlg else "smpte2084"
    return (f"scale=-2:{height},setparams=color_primaries=bt2020:color_trc={trc}:colorspace=bt2020nc:range=tv,"
            "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
            f"zscale=t=bt709:m=bt709:r=tv,format={pix_fmt}")


def tonemap_works(ffmpeg: str, kind: str, timeout: float = 30) -> bool:
    """A few PQ frames through the filter: the filter may be missing from this ffmpeg build, or
    (libplacebo) there may be no Vulkan graphics card."""
    vf = "format=yuv420p10le," + _tonemap_filter(kind, False, 360, "yuv420p")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", *_tonemap_device(kind),
           "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24", "-frames:v", "3", "-vf", vf, "-f", "null", "-"]
    try:
        return _run(cmd, timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _tonemap_device(kind: Optional[str]) -> list[str]:
    return ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"] if kind == "libplacebo" else []


def pick_tonemap(cfg: Settings) -> Optional[str]:
    """HDR_TONEMAP: "auto" (the default) takes libplacebo if it works here, else zscale;
    "libplacebo" or "zscale" names one; "off" sends HDR films unconverted."""
    choice = cfg.hdr_tonemap
    if choice in ("off", "none", "0"):
        return None
    if choice in ("libplacebo", "zscale"):
        return choice
    with _encoders_lock:
        if cfg.ffmpeg not in _tonemaps:
            _tonemaps[cfg.ffmpeg] = next((k for k in ("libplacebo", "zscale") if tonemap_works(cfg.ffmpeg, k)), None)
            log.info("HDR tone mapping: %s", _tonemaps[cfg.ffmpeg] or "none")
        return _tonemaps[cfg.ffmpeg]


def give_up_on_tonemap(cfg: Settings, kind: str) -> Optional[str]:
    """libplacebo failed on a real film: zscale from now on (if it works). Returns the next one."""
    nxt = "zscale" if kind == "libplacebo" and tonemap_works(cfg.ffmpeg, "zscale") else None
    with _encoders_lock:
        if cfg.hdr_tonemap == "auto" and _tonemaps.get(cfg.ffmpeg) == kind:
            _tonemaps[cfg.ffmpeg] = nxt
    return nxt


def prepare_converting(cfg: Settings) -> None:
    """At start, in the background: find the encoder, the decoder for it and the HDR filter."""
    pick_hwaccel(cfg, pick_encoder(cfg))
    pick_tonemap(cfg)


def tonemap_for(info: ProbeInfo, kind: Optional[str]) -> Optional[str]:
    """The filter this film gets: none for SDR; zscale cannot read a Dolby Vision-only picture."""
    hdr = hdr_kind(info)
    if hdr is None or kind is None or (hdr == "dovi" and kind != "libplacebo"):
        return None
    return kind


def hevc_need(info: ProbeInfo) -> Optional[tuple[str, Optional[str]]]:
    """For HEVC video: `(needed_profile, hdr_kind)` where `needed_profile` is 'main', 'main10',
    'uhd', or 'unsupported'. None for non-HEVC video."""
    if info.video_codec != "hevc":
        return None
    hdr = hdr_kind(info)
    pix_fmt = str(info.video.get("pix_fmt") or "")
    profile = str(info.video.get("profile") or "").strip().lower()
    if profile and profile not in ("main", "main 10", "main10"):
        return "unsupported", hdr
    if pix_fmt and pix_fmt not in HEVC_PIX_FMTS:
        return "unsupported", hdr
    is10 = (pix_fmt in HEVC_10BIT_PIX_FMTS) or (profile in ("main 10", "main10"))
    width = int(info.video.get("width") or 0)
    height = int(info.video.get("height") or 0)
    if width > 1920 or height > 1080:
        return "uhd", hdr
    return ("main10" if is10 else "main"), hdr


def _viewer_supports_hevc(caps: dict, info: ProbeInfo, profile: str) -> bool:
    if not isinstance(caps, dict):
        return False
    if profile == "main":
        return caps.get("main") is True
    if profile == "main10":
        return caps.get("main10") is True
    if profile == "uhd":
        pix_fmt = str(info.video.get("pix_fmt") or "")
        kind = str(info.video.get("profile") or "").strip().lower()
        is10 = (pix_fmt in HEVC_10BIT_PIX_FMTS) or (kind in ("main 10", "main10"))
        return caps.get("uhd") is True and (caps.get("main10") is True if is10 else caps.get("main") is True)
    return False


def _bitrate_reason(info: ProbeInfo, cfg: Settings, remote: int) -> Optional[str]:
    if cfg.max_copy_kbps > 0 and info.bitrate_kbps > cfg.max_copy_kbps:
        return f"{info.bitrate_kbps} kbps is above MAX_COPY_KBPS={cfg.max_copy_kbps}"
    if cfg.funnel_budget_kbps > 0 and remote > 0 and info.bitrate_kbps * remote > cfg.funnel_budget_kbps:
        return (f"{remote} × {info.bitrate_kbps} kbps is above "
                f"FUNNEL_BUDGET_KBPS={cfg.funnel_budget_kbps}")
    return None


def _hevc_base_gate(info: ProbeInfo, cfg: Settings, remote: int) -> tuple[str, Optional[str]]:
    """Checks an HEVC file before asking the joined browsers: returns `(profile, transcode_reason)`."""
    profile, hdr = hevc_need(info) or ("unsupported", None)
    if hdr is not None:
        return profile, f"HDR HEVC ({hdr}) is converted"
    height = int(info.video.get("height") or 0)
    if cfg.max_height > 0 and height > cfg.max_height:
        return profile, f"HEVC {height}p is above MAX_HEIGHT={cfg.max_height}"
    if profile == "unsupported":
        label = info.video.get("profile") or info.video.get("pix_fmt") or "?"
        return profile, f"HEVC format {label} does not copy"
    return profile, _bitrate_reason(info, cfg, remote)


def _hevc_blocker_names(info: ProbeInfo, profile: str, viewers: list[dict]) -> list[str]:
    return list(dict.fromkeys(
        str(v.get("name") or "").strip()
        for v in viewers
        if not _viewer_supports_hevc(v, info, profile)
        and str(v.get("name") or "").strip() not in ("", "?")
    ))


def decide_mode(info: ProbeInfo, cfg: Settings, remote: int = 0,
                viewers: Optional[Iterable[dict]] = None) -> tuple[str, str]:
    """Copy or convert, and why (the film card shows the reason). `remote`: the viewers coming
    over Funnel, who share its relay (`funnel_share`). `viewers`: the joined viewers' HEVC maps."""
    codec = info.video_codec
    if codec == "hevc":
        profile, reason = _hevc_base_gate(info, cfg, remote)
        if reason is not None:
            return "transcode", reason
        viewer_list = list(viewers or ())
        if not viewer_list:
            return "transcode", "no viewers joined yet to check HEVC support"
        if any(not _viewer_supports_hevc(v, info, profile) for v in viewer_list):
            names = _hevc_blocker_names(info, profile, viewer_list)
            who = ", ".join(names) if names else "a viewer"
            return "transcode", f"{who} cannot play HEVC"
        return "copy", "HEVC, everyone can play it, sent without re-encoding"
    if codec != "h264":
        return "transcode", f"video codec {codec or '?'} is not H.264"
    pix_fmt = info.video.get("pix_fmt")
    if pix_fmt and pix_fmt not in BROWSER_PIX_FMTS:
        return "transcode", f"pixel format {pix_fmt} does not play in browsers"
    limit = _bitrate_reason(info, cfg, remote)
    if limit is not None:
        return "transcode", limit
    return "copy", "H.264 source, sent without re-encoding"


TRANSCODE_FLOOR_KBPS = 1500  # the least a converted stream gets when the source is small
_BPS_TAG = re.compile(r"^BPS(-\w+)?$", re.IGNORECASE)  # MKV statistics tags: BPS, BPS-eng


def _stream_kbps(stream: dict) -> int:
    """A stream's bitrate: ffprobe's bit_rate, else the BPS tag MKV muxers write; 0 if unknown."""
    rate = _float(stream.get("bit_rate"))
    if not rate:
        rate = next((_float(v) for k, v in (stream.get("tags") or {}).items() if _BPS_TAG.match(str(k)) and _float(v)),
                    None)
    return int((rate or 0) / 1000)


def source_video_kbps(info: ProbeInfo) -> int:
    """The source's video bitrate: the video stream's own, else the whole file's minus its
    sound tracks; 0 if neither is known."""
    own = _stream_kbps(info.video)
    if own > 0:
        return own
    if info.bitrate_kbps <= 0:
        return 0
    return max(0, info.bitrate_kbps - sum(_stream_kbps(a) for a in info.audio))


def target_kbps(cfg: Settings, info: Optional[ProbeInfo], remote: int = 0) -> int:
    """A converted stream's video bitrate: TRANSCODE_KBPS, but no more than twice the source
    (at least TRANSCODE_FLOOR_KBPS), so a light x265 episode is not inflated past the uplink;
    with Funnel, no more than its share of the relay either (`funnel_share`)."""
    kbps = max(500, cfg.transcode_kbps)
    source = source_video_kbps(info) if info is not None else 0
    if source > 0:
        kbps = min(kbps, max(TRANSCODE_FLOOR_KBPS, source * 2))
    share = funnel_share(cfg, remote)
    return min(kbps, share) if share else kbps


# ---- Funnel's relay, shared by the viewers coming through it
# Funnel carried about 7-8 Mbps in all in our measurement, however many friends were watching:
# each of them pulls their own copy of the stream. Below that budget, split by the number of
# friends coming over it, nobody waits for the relay. The host (on this computer) does not count,
# nor does anyone without Funnel (Serve and plain links go straight to this computer).
def funnel_share(cfg: Settings, remote: int) -> int:
    """One stream's share of FUNNEL_BUDGET_KBPS for `remote` viewers (at least
    TRANSCODE_FLOOR_KBPS); 0 = no limit (no Funnel, no budget, or nobody remote)."""
    if cfg.funnel_budget_kbps <= 0 or remote <= 0:
        return 0
    return max(TRANSCODE_FLOOR_KBPS, cfg.funnel_budget_kbps // remote)


def _video_args(cfg: Settings, mode: str, encoder: str = SOFTWARE_ENCODER, info: Optional[ProbeInfo] = None,
                tonemap: Optional[str] = None, kbps: Optional[int] = None) -> list[str]:
    if mode == "copy":
        if info is not None and info.video_codec == "hevc":
            return ["-c:v", "copy", "-tag:v", "hvc1"]
        return ["-c:v", "copy"]
    extra, pix_fmt = ENCODER_PRESETS.get(encoder, ([], "yuv420p"))
    kbps = kbps or target_kbps(cfg, info)
    vf = (_tonemap_filter(tonemap, info is not None and hdr_kind(info) == "hlg", cfg.max_height, pix_fmt) if tonemap
          else f"scale=-2:'min({cfg.max_height},ih)',format={pix_fmt}")
    return [
        "-c:v", encoder, *extra,
        "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.25)}k", "-bufsize", f"{kbps * 2}k",
        "-vf", vf,
        # A keyframe at least every segment; -copyts means t does not start at 0.
        "-force_key_frames", f"expr:if(isnan(prev_forced_t),1,gte(t,prev_forced_t+{cfg.hls_time}))",
    ]


# Preserve the center (dialogue) channel when downmixing 5.1 / 7.1 surround to stereo.
# Using '<' normalises present input channel weights to <= 1.0 to avoid clipping across
# 5.1 (back), 5.1(side), 7.1 and 3.0 layouts.
SURROUND_DOWNMIX = "pan=stereo|FL<0.5*FC+0.707*FL+0.5*BL+0.5*SL|FR<0.5*FC+0.707*FR+0.5*BR+0.5*SR"


def _audio_args(cfg: Settings, audio: Optional[dict] = None) -> list[str]:
    args = ["-c:a", "aac", "-b:a", f"{cfg.audio_kbps}k", "-ac", "2"]
    channels = int((audio or {}).get("channels") or 0)
    downmix = SURROUND_DOWNMIX if channels > 2 else "aformat=channel_layouts=stereo"
    if cfg.audio_filter:
        # Downmix to stereo first, then normalise the final mix.
        args += ["-af", f"{downmix},{cfg.audio_filter}"]
    elif channels > 2:
        args += ["-af", downmix]
    return args


def _ffmpeg_out(path: PurePath) -> str:
    """Output path for ffmpeg, always with '/'. The HLS muxer puts init.mp4 next to the
    playlist by looking for the last '/' in the playlist path; with Windows backslashes it
    finds none and writes init.mp4 to the current directory instead."""
    return path.as_posix()


def build_command(
    cfg: Settings, source: str, out_dir: PurePath, start: float, mode: str,
    info: ProbeInfo, audio: Optional[dict], encoder: str = SOFTWARE_ENCODER,
    hwaccel: Optional[str] = None, tonemap: Optional[str] = None, kbps: Optional[int] = None,
) -> list[str]:
    cmd = [cfg.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning", "-y"]
    if mode == "transcode":
        cmd += _tonemap_device(tonemap)
        if hwaccel and info.video_codec in HW_DECODE_CODECS:
            cmd += ["-hwaccel", hwaccel]
    if source.startswith(("http://", "https://")):
        cmd += ["-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "10"]
    if start > 0.001:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", source, "-map", f"0:{info.video['index']}"]
    if audio is not None:
        cmd += ["-map", f"0:{audio['index']}"]
    cmd += ["-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1"]
    cmd += _video_args(cfg, mode, encoder, info, tonemap if mode == "transcode" else None, kbps)
    if audio is not None:
        cmd += _audio_args(cfg, audio)
    cmd += [
        "-copyts",
        "-max_muxing_queue_size", "4096",
        "-f", "hls",
        "-hls_time", str(cfg.hls_time),
        "-hls_list_size", "0",
        "-hls_playlist_type", "event",
        "-hls_segment_type", "fmp4",
        "-hls_fmp4_init_filename", "init.mp4",
        # The film time goes into the segments themselves (tfdt). Without this ffmpeg 8+ starts
        # them at 0 and puts the time into init.mp4 as an empty edit; Chrome 159 applies that
        # edit (156 ignored it), so after a seek the picture sat at e.g. 600 s while hls.js and
        # the player waited at 0: a black screen for everyone on Chrome.
        "-hls_segment_options", "movflags=+frag_discont",
        "-hls_segment_filename", _ffmpeg_out(out_dir / "seg_%05d.m4s"),
        "-hls_flags", "independent_segments+temp_file",
        _ffmpeg_out(out_dir / "index.m3u8"),
    ]
    return cmd


def _iter_mp4_boxes(data: bytes, start: int = 0, end: Optional[int] = None):
    """Yield (box_type, payload_start, payload_end) for top-level MP4/fMP4 boxes in a slice."""
    limit = len(data) if end is None else min(end, len(data))
    pos = start
    while pos + 8 <= limit:
        size, box_type = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1:
            if pos + 16 > limit:
                break
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size == 0:
            size = limit - pos
        if size < header or pos + size > limit:
            break
        yield box_type, pos + header, pos + size
        pos += size


def _read_fmp4_start_time(init_bytes: bytes, seg_bytes: bytes) -> Optional[float]:
    """Read the earliest presentation timestamp (seconds) of the first fMP4 segment directly
    in Python without spawning ffprobe.

    Parses `moov` (`mvhd` + `edts/elst` + `mdhd`) combined with `moof/traf` (`tfhd` + `tfdt`
    + `trun` composition time offset) first so `sidx` boxes written in track media time
    without `elst` offsets (e.g. FFmpeg 6.x) are handled accurately, and keeps `sidx` as a
    fallback if `moof` yields no timestamps. Returns None if the boxes cannot be parsed so
    callers can fall back to ffprobe."""
    movie_ts: Optional[int] = None
    tracks: dict[int, tuple[int, float, int]] = {}  # track_id -> (timescale, elst_empty_s, elst_media_time)
    for btype, s0, e0 in _iter_mp4_boxes(init_bytes):
        if btype != b"moov":
            continue
        for ttype, s1, e1 in _iter_mp4_boxes(init_bytes, s0, e0):
            if ttype == b"mvhd" and e1 - s1 >= 16:
                ver = init_bytes[s1]
                off = s1 + (20 if ver == 1 else 12)
                if off + 4 <= e1:
                    movie_ts = struct.unpack_from(">I", init_bytes, off)[0] or None
        for ttype, s1, e1 in _iter_mp4_boxes(init_bytes, s0, e0):
            if ttype != b"trak":
                continue
            track_id: Optional[int] = None
            timescale: Optional[int] = None
            elst_empty_s = 0.0
            elst_media_time = 0
            for ctype, s2, e2 in _iter_mp4_boxes(init_bytes, s1, e1):
                if ctype == b"tkhd" and e2 - s2 >= 16:
                    ver = init_bytes[s2]
                    off = s2 + (20 if ver == 1 else 12)
                    if off + 4 <= e2:
                        track_id = struct.unpack_from(">I", init_bytes, off)[0]
                elif ctype == b"edts" and movie_ts:
                    for etype, s3, e3 in _iter_mp4_boxes(init_bytes, s2, e2):
                        if etype == b"elst" and e3 - s3 >= 8:
                            ver = init_bytes[s3]
                            count = struct.unpack_from(">I", init_bytes, s3 + 4)[0]
                            entry_fmt = ">Qq" if ver == 1 else ">Ii"
                            entry_size = 20 if ver == 1 else 12
                            min_entry = 16 if ver == 1 else 8
                            p = s3 + 8
                            elst_empty_s = 0.0
                            elst_media_time = 0
                            for _ in range(count):
                                if p + min_entry > e3:
                                    break
                                seg_dur, media_time = struct.unpack_from(entry_fmt, init_bytes, p)
                                if media_time == -1:
                                    elst_empty_s += seg_dur / movie_ts
                                elif media_time >= 0:
                                    elst_media_time = media_time
                                    break
                                else:
                                    break
                                p += entry_size
                elif ctype == b"mdia":
                    for mtype, s3, e3 in _iter_mp4_boxes(init_bytes, s2, e2):
                        if mtype == b"mdhd" and e3 - s3 >= 16:
                            ver = init_bytes[s3]
                            off = s3 + (20 if ver == 1 else 12)
                            if off + 4 <= e3:
                                timescale = struct.unpack_from(">I", init_bytes, off)[0]
            if track_id is not None and timescale and timescale > 0:
                tracks[track_id] = (timescale, elst_empty_s, elst_media_time)

    if tracks:
        starts: list[float] = []
        for btype, s0, e0 in _iter_mp4_boxes(seg_bytes):
            if btype != b"moof":
                continue
            for ttype, s1, e1 in _iter_mp4_boxes(seg_bytes, s0, e0):
                if ttype != b"traf":
                    continue
                track_id = None
                decode_time: Optional[int] = None
                default_dur = 0
                trun_box: Optional[tuple[int, int]] = None
                for ctype, s2, e2 in _iter_mp4_boxes(seg_bytes, s1, e1):
                    if ctype == b"tfhd" and e2 - s2 >= 8:
                        flags = (seg_bytes[s2 + 1] << 16) | (seg_bytes[s2 + 2] << 8) | seg_bytes[s2 + 3]
                        track_id = struct.unpack_from(">I", seg_bytes, s2 + 4)[0]
                        p = s2 + 8
                        if flags & 0x000001:
                            p += 8
                        if flags & 0x000002:
                            p += 4
                        if (flags & 0x000008) and p + 4 <= e2:
                            default_dur = struct.unpack_from(">I", seg_bytes, p)[0]
                    elif ctype == b"tfdt" and e2 - s2 >= 8:
                        ver = seg_bytes[s2]
                        if ver == 1 and e2 - s2 >= 12:
                            decode_time = struct.unpack_from(">Q", seg_bytes, s2 + 4)[0]
                        elif ver == 0:
                            decode_time = struct.unpack_from(">I", seg_bytes, s2 + 4)[0]
                    elif ctype == b"trun" and trun_box is None and e2 - s2 >= 8:
                        trun_box = (s2, e2)
                if track_id not in tracks or decode_time is None:
                    continue
                ts, elst_empty_s, elst_media_time = tracks[track_id]
                min_pts = decode_time
                if trun_box is not None:
                    ts0, te0 = trun_box
                    ver = seg_bytes[ts0]
                    flags = (seg_bytes[ts0 + 1] << 16) | (seg_bytes[ts0 + 2] << 8) | seg_bytes[ts0 + 3]
                    sample_count = struct.unpack_from(">I", seg_bytes, ts0 + 4)[0]
                    p = ts0 + 8
                    if flags & 0x000001:
                        p += 4
                    if flags & 0x000004:
                        p += 4
                    if sample_count > 0 and (flags & 0x000800):
                        cur_dts = decode_time
                        best: Optional[int] = None
                        for _ in range(min(sample_count, 8)):
                            dur = default_dur
                            if flags & 0x000100:
                                if p + 4 > te0:
                                    break
                                dur = struct.unpack_from(">I", seg_bytes, p)[0]
                                p += 4
                            if flags & 0x000200:
                                p += 4
                            if flags & 0x000400:
                                p += 4
                            if p + 4 > te0:
                                break
                            cto = struct.unpack_from(">i" if ver == 1 else ">I", seg_bytes, p)[0]
                            p += 4
                            pts = cur_dts + cto
                            if best is None or pts < best:
                                best = pts
                            cur_dts += dur
                        if best is not None:
                            min_pts = best
                starts.append(elst_empty_s + (min_pts - elst_media_time) / ts)
            if starts:
                return min(starts)

    sidx_starts: list[float] = []
    for btype, s0, e0 in _iter_mp4_boxes(seg_bytes):
        if btype == b"sidx" and e0 - s0 >= 16:
            ver = seg_bytes[s0]
            ref_id, ts = struct.unpack_from(">II", seg_bytes, s0 + 4)
            if ts > 0:
                ept: Optional[int] = None
                if ver == 1 and e0 - s0 >= 20:
                    ept = struct.unpack_from(">Q", seg_bytes, s0 + 12)[0]
                elif ver == 0:
                    ept = struct.unpack_from(">I", seg_bytes, s0 + 12)[0]
                if ept is not None:
                    start_s = ept / ts
                    if ref_id in tracks:
                        _track_ts, elst_empty_s, _elst_media_time = tracks[ref_id]
                        if elst_empty_s > 0 and start_s < elst_empty_s:
                            start_s += elst_empty_s
                    sidx_starts.append(start_s)
        elif btype == b"moof" and sidx_starts:
            break
    return min(sidx_starts) if sidx_starts else None


class HlsStream:
    """One ffmpeg run that writes an EVENT playlist starting at `start` seconds."""

    def __init__(self, cfg: Settings, source: str, out_dir: Path, start: float, mode: str,
                 info: ProbeInfo, audio: Optional[dict], encoder: str = SOFTWARE_ENCODER,
                 hwaccel: Optional[str] = None, tonemap: Optional[str] = None, kbps: Optional[int] = None):
        self.cfg = cfg
        # converting: the video bitrate it is made with (None: copied, or target_kbps's own)
        self.kbps = kbps if mode == "transcode" else None
        self.encoder = encoder
        self.hwaccel = hwaccel
        self.tonemap = tonemap
        self.source = source
        self.out_dir = out_dir
        self.id = out_dir.name
        self.start = start
        self.mode = mode
        self.info = info
        self.audio = audio
        self.proc: Optional[subprocess.Popen] = None
        self.first_pts: Optional[float] = None
        self._log_file = None

    @property
    def playlist_path(self) -> Path:
        return self.out_dir / "index.m3u8"

    def start_process(self) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        cmd = build_command(self.cfg, self.source, self.out_dir, self.start, self.mode, self.info, self.audio,
                            self.encoder, self.hwaccel, self.tonemap, self.kbps)
        how = ", ".join(x for x in (self.hwaccel and f"decode {self.hwaccel}", self.encoder,
                                     self.tonemap and f"HDR {self.tonemap}") if x)
        log.info("ffmpeg start=%.1f mode=%s%s -> %s", self.start, self.mode,
                 f" ({how})" if self.mode == "transcode" else "", self.out_dir.name)
        self._log_file = open(self.out_dir / "ffmpeg.log", "w", encoding="utf-8", errors="replace")
        self._log_file.write(" ".join(cmd) + "\n\n")
        self._log_file.flush()
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            self.proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self._log_file,
                creationflags=flags,
            )
        except FileNotFoundError as exc:
            self._log_file.close()
            self._log_file = None
            raise MediaError(f"ffmpeg not found: {self.cfg.ffmpeg}") from exc
        except OSError:
            self._log_file.close()
            self._log_file = None
            raise

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def returncode(self) -> Optional[int]:
        return self.proc.poll() if self.proc else None

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self._log_file:
            self._log_file.close()
            self._log_file = None

    def _finish_playlist_swap(self) -> None:
        """ffmpeg writes index.m3u8.tmp, then renames it over index.m3u8. On Windows that
        rename fails if we are reading the old file at that moment. For the last playlist
        ffmpeg then exits with the finished version (and its ENDLIST) still in the .tmp
        file, so finish the swap ourselves once it has exited cleanly."""
        if self.proc is None or self.proc.poll() != 0:
            return
        tmp = self.playlist_path.with_name(self.playlist_path.name + ".tmp")
        if tmp.exists():
            try:
                os.replace(tmp, self.playlist_path)
            except OSError:
                pass  # the old file is still open somewhere; the next read tries again

    def read_playlist(self) -> tuple[list[tuple[str, float]], bool]:
        self._finish_playlist_swap()
        text = None
        for _ in range(3):
            try:
                text = self.playlist_path.read_text(encoding="utf-8", errors="replace")
                break
            except FileNotFoundError:
                return [], False
            except PermissionError:  # Windows: ffmpeg is swapping the file in right now
                time.sleep(0.02)
        if text is None:
            return [], False
        segments: list[tuple[str, float]] = []
        duration: Optional[float] = None
        for raw in text.splitlines():
            line = raw.strip()
            if line.startswith("#EXTINF:"):
                duration = _float(line[8:].split(",")[0])
            elif line and not line.startswith("#") and duration is not None:
                segments.append((line, duration))
                duration = None
        return segments, "#EXT-X-ENDLIST" in text

    def produced(self) -> float:
        segments, _ = self.read_playlist()
        return sum(d for _, d in segments)

    def ended(self) -> bool:
        return self.read_playlist()[1]

    def log_tail(self, lines: int = 12) -> str:
        try:
            text = (self.out_dir / "ffmpeg.log").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ""
        return "\n".join(text.strip().splitlines()[-lines:])

    async def wait_ready(self, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            segments, _ = self.read_playlist()
            if segments:
                return segments[0][0]
            if self.proc is not None and self.proc.poll() is not None:
                segments, _ = self.read_playlist()
                if segments:
                    return segments[0][0]
                raise MediaError("ffmpeg stopped: " + (self.log_tail(6) or f"exit code {self.proc.poll()}"))
            await asyncio.sleep(0.05)
        raise MediaError("timed out waiting for the first video segment")

    async def measure_first_pts(self, first_segment: Optional[str] = None) -> float:
        """Start time of the first segment in source timestamps (thanks to -copyts).
        Reads fMP4 boxes in Python first (zero subprocess overhead) and falls back to ffprobe."""
        seg_name = first_segment
        if not seg_name:
            segments, _ = self.read_playlist()
            if not segments:
                raise MediaError("no segment to measure")
            seg_name = segments[0][0]
        init = self.out_dir / "init.mp4"
        first = self.out_dir / seg_name
        init_bytes = await asyncio.to_thread(init.read_bytes)
        first_bytes = await asyncio.to_thread(first.read_bytes)
        value = _read_fmp4_start_time(init_bytes, first_bytes)
        if value is None:
            sample = self.out_dir / "probe-start.mp4"
            await asyncio.to_thread(sample.write_bytes, init_bytes + first_bytes)
            try:
                cmd = [self.cfg.ffprobe, "-v", "error", "-show_entries", "format=start_time",
                       "-of", "default=nw=1:nk=1", str(sample)]
                proc = await asyncio.to_thread(_run, cmd, 30)
            finally:
                sample.unlink(missing_ok=True)
            value = _float((proc.stdout or "").strip())
        if value is None:
            raise MediaError("could not read the stream start time")
        self.first_pts = value
        return value


@dataclass
class MediaSource:
    kind: str  # "torrent" | "file" | "url" (a stream address from an add-on)
    url: str  # what ffmpeg reads
    title: str
    size: int
    media_key: str
    moviehash: Optional[str] = None
    info_hash: Optional[str] = None
    file_index: Optional[int] = None
    # Opened from an add-on: which film or episode it is (Stremio type and id, e.g.
    # "series", "tt0903747:1:2"), for finding its subtitles by id.
    content_type: Optional[str] = None
    content_id: Optional[str] = None


class MediaSession:
    """The open film: its probe info and the HLS stream currently being produced."""

    def __init__(self, cfg: Settings, source: MediaSource, info: ProbeInfo, audio_index: Optional[int] = None,
                 remote: int = 0, viewers_hevc: Optional[Iterable[dict]] = None):
        self.cfg = cfg
        self.source = source
        self.info = info
        # The viewers over Funnel the next stream is made for (set_remote); the stream running
        # keeps the mode and bitrate it was started with until it is restarted.
        self.remote = max(0, remote)
        self.viewers_hevc: list[dict] = [dict(v) for v in viewers_hevc] if viewers_hevc else []
        self.mode, self.mode_reason = decide_mode(info, cfg, self.remote, self.viewers_hevc)
        self.notified_remote = self.remote  # the host was asked about this many (main.Controller.check_remote)
        self.audio = choose_audio(info, audio_index)
        self.stream: Optional[HlsStream] = None
        self.stream_start = 0.0
        self.lock = asyncio.Lock()
        self.auto_restarts = 0
        self.encoder: Optional[str] = None  # converting: the encoder in use, picked at the first start
        self.hwaccel: Optional[str] = None  # converting: the graphics card decoder, None = the CPU
        self.tonemap: Optional[str] = None  # converting an HDR film: the filter making it SDR

    @property
    def duration(self) -> float:
        return self.info.duration

    def _fallback_candidates(self, zscale_ok: bool) -> list[tuple[str, Optional[str], Optional[str]]]:
        """Fallback (encoder, hwaccel, tonemap) profiles to try if the initial transcode run fails.
        Tries dropping hwaccel or switching libplacebo -> zscale first, then switching to CPU
        encoding WHILE PRESERVING working HDR tonemap, and only drops tonemap as a last resort."""
        enc = self.encoder or SOFTWARE_ENCODER
        hw = self.hwaccel
        tm = self.tonemap
        alt_tm = tonemap_for(self.info, "zscale") if tm == "libplacebo" and zscale_ok else None
        raw: list[tuple[str, Optional[str], Optional[str]]] = []
        if hw:
            raw.append((enc, None, tm))
        if alt_tm:
            raw.append((enc, hw, alt_tm))
            if hw:
                raw.append((enc, None, alt_tm))
        if enc != SOFTWARE_ENCODER:
            raw.append((SOFTWARE_ENCODER, None, tm))
            if alt_tm:
                raw.append((SOFTWARE_ENCODER, None, alt_tm))
        if tm:
            raw.append((SOFTWARE_ENCODER, None, None))
        initial = (enc, hw, tm)
        seen: set[tuple[str, Optional[str], Optional[str]]] = {initial}
        out: list[tuple[str, Optional[str], Optional[str]]] = []
        for cand in raw:
            if cand not in seen:
                seen.add(cand)
                out.append(cand)
        return out

    async def start_at(self, target: float) -> None:
        """Start a new ffmpeg run at `target` seconds and switch to it once it has a segment."""
        target = max(0.0, min(target, max(0.0, self.duration - 1.0)))
        if self.stream is not None:
            # Stop reading the old position right away: for a torrent, both ffmpeg runs
            # would otherwise compete for the same download bandwidth.
            self.stream.stop()
        if self.mode == "transcode" and self.encoder is None:
            self.encoder = await asyncio.to_thread(pick_encoder, self.cfg)
            if self.info.video_codec in HW_DECODE_CODECS:
                self.hwaccel = await asyncio.to_thread(pick_hwaccel, self.cfg, self.encoder)
            if hdr_kind(self.info):
                self.tonemap = tonemap_for(self.info, await asyncio.to_thread(pick_tonemap, self.cfg))
        initial = (self.encoder or SOFTWARE_ENCODER, self.hwaccel, self.tonemap)
        fallbacks: Optional[list[tuple[str, Optional[str], Optional[str]]]] = None
        cand_idx = 0
        enc, hw, tm = initial
        while True:
            out_dir = self.cfg.hls_dir / uuid.uuid4().hex[:12]
            stream = HlsStream(self.cfg, self.source.url, out_dir, target, self.mode, self.info, self.audio,
                               enc, hw, tm, self.target_kbps)
            try:
                stream.start_process()
                first_seg = await stream.wait_ready(timeout=240)
                first_pts = await stream.measure_first_pts(first_seg)
                break
            except BaseException as exc:  # a cancelled open too: no ffmpeg may be left running
                still_running = stream.running
                stream.stop()
                tail = stream.log_tail(3)
                shutil.rmtree(out_dir, ignore_errors=True)
                if not isinstance(exc, Exception):
                    raise
                # A live ffmpeg that timed out waiting for bytes (slow torrent / network) is not a
                # GPU failure: do not retry other GPU combinations or poison global GPU caches.
                if self.mode != "transcode" or still_running:
                    raise
                if fallbacks is None:
                    zscale_ok = False
                    if initial[2] == "libplacebo" and tonemap_for(self.info, "zscale"):
                        zscale_ok = await asyncio.to_thread(tonemap_works, self.cfg.ffmpeg, "zscale")
                    fallbacks = self._fallback_candidates(zscale_ok)
                if cand_idx >= len(fallbacks):
                    raise
                nxt = fallbacks[cand_idx]
                cand_idx += 1
                log.warning("transcode (%s, hw=%s, hdr=%s) failed, trying (%s, hw=%s, hdr=%s): %s",
                            enc, hw or "cpu", tm or "none", nxt[0], nxt[1] or "cpu", nxt[2] or "none", tail)
                enc, hw, tm = nxt
        # Only update global GPU caches after a fallback actually succeeded, and only for the
        # component(s) that had to be dropped — never poison working caches on a broken source.
        if self.mode == "transcode" and (enc, hw, tm) != initial:
            init_enc, init_hw, init_tm = initial
            if enc != init_enc and init_enc != SOFTWARE_ENCODER:
                give_up_on(self.cfg, init_enc)
            elif init_hw and not hw:
                give_up_on_hwaccel(self.cfg, init_enc)
            if init_tm and tm != init_tm:
                await asyncio.to_thread(give_up_on_tonemap, self.cfg, init_tm)
                if tm is None and init_tm == "libplacebo":
                    await asyncio.to_thread(give_up_on_tonemap, self.cfg, "zscale")
            self.encoder, self.hwaccel, self.tonemap = enc, hw, tm
        old = self.stream
        self.stream = stream
        self.stream_start = max(0.0, first_pts - self.info.start_time)
        if old is not None:
            old.stop()
            _remove_later(old.out_dir)

    def stop(self) -> None:
        if self.stream is not None:
            self.stream.stop()
            _remove_later(self.stream.out_dir, delay=5)
            self.stream = None

    def produced_end(self) -> float:
        if self.stream is None:
            return 0.0
        return self.stream_start + self.stream.produced()

    def _stream_progress(self) -> tuple[float, bool]:
        stream = self.stream
        if stream is None:
            return 0.0, False
        if hasattr(stream, "read_playlist"):
            segments, ended = stream.read_playlist()
            return self.stream_start + sum(d for _, d in segments), ended
        return self.stream_start + stream.produced(), stream.ended()

    def can_serve(self, target: float, slack: float = 10.0) -> bool:
        """True if seeking to `target` works without restarting ffmpeg. A target slightly
        past the produced part is fine (ffmpeg gets there soon); further away, restarting
        at the target is faster than waiting for everything in between."""
        if self.stream is None or target < self.stream_start - 0.5 or self.stream.audio is not self.audio:
            return False
        if not self.stream_fits():
            return False  # made for another number of viewers over Funnel (set_remote)
        end, ended = self._stream_progress()
        if target <= end:
            return True
        return self.stream.running and not ended and target <= end + slack

    @property
    def target_kbps(self) -> Optional[int]:
        """The video bitrate the next stream is converted at; None when it is copied."""
        return target_kbps(self.cfg, self.info, self.remote) if self.mode == "transcode" else None

    def plan_for(self, remote: int) -> tuple[str, Optional[int]]:
        """The mode and bitrate a stream for `remote` viewers over Funnel would have."""
        mode, _ = decide_mode(self.info, self.cfg, remote, self.viewers_hevc)
        return mode, target_kbps(self.cfg, self.info, remote) if mode == "transcode" else None

    def stream_fits(self) -> bool:
        """The stream running has the mode and bitrate the session wants now."""
        return self.stream is None or (self.stream.mode, getattr(self.stream, "kbps", None)) == (
            self.mode, self.target_kbps
        )

    def set_remote(self, remote: int) -> bool:
        """The next stream is made for `remote` viewers over Funnel. True if that differs from
        the stream running (a restart at the current position gives everyone the new one)."""
        self.remote = max(0, remote)
        self.notified_remote = max(self.notified_remote, self.remote)
        self.mode, self.mode_reason = decide_mode(self.info, self.cfg, self.remote, self.viewers_hevc)
        return not self.stream_fits()

    def set_viewers_hevc(self, viewers: Iterable[dict]) -> bool:
        """The next stream sees these joined viewers' HEVC maps. True if the running stream
        no longer matches what the session wants now."""
        self.viewers_hevc = [dict(v) for v in viewers]
        self.mode, self.mode_reason = decide_mode(self.info, self.cfg, self.remote, self.viewers_hevc)
        return not self.stream_fits()

    @property
    def hevc_blocker(self) -> Optional[str]:
        if self.mode != "transcode" or self.info.video_codec != "hevc" or not self.viewers_hevc:
            return None
        profile, reason = _hevc_base_gate(self.info, self.cfg, self.remote)
        if reason is not None:
            return None
        return ", ".join(_hevc_blocker_names(self.info, profile, self.viewers_hevc)) or None

    @property
    def audio_index(self) -> Optional[int]:
        return next((i for i, a in enumerate(self.info.audio) if a is self.audio), None)

    def set_audio(self, index: int) -> bool:
        """Another sound track of the file (dubbed / original): the next stream carries it."""
        if not 0 <= index < len(self.info.audio):
            return False
        self.audio = self.info.audio[index]
        return True

    def public(self) -> dict:
        audio = self.audio or {}
        stream = self.stream
        # What plays now: when someone who can play HEVC joins, the session may already want the
        # next stream to be a copy, while this one is still converted.
        mode = stream.mode if stream else self.mode
        converting = mode == "transcode"
        return {
            "streamId": stream.id if stream else None,
            "url": f"/hls/{stream.id}/index.m3u8" if stream else None,
            "streamStart": round(self.stream_start, 3),
            "duration": round(self.duration, 3),
            "title": self.source.title,
            "source": self.source.kind,
            "mediaKey": self.source.media_key,
            "content": {"type": self.source.content_type, "id": self.source.content_id}
            if self.source.content_id else None,
            "mode": mode,
            "modeReason": self.mode_reason if mode == self.mode else None,
            "hevcBlocker": self.hevc_blocker,
            # The number of viewers over Funnel when it lowered the bitrate or made it convert, else None.
            "funnelViewers": self.remote if self.remote and self.plan_for(self.remote) != self.plan_for(0) else None,
            "encoder": self.encoder if converting else None,
            "decoder": self.hwaccel if converting else None,
            "toneMap": self.tonemap if converting else None,
            "hdr": hdr_kind(self.info),
            "videoCodec": self.info.video_codec,
            "width": self.info.video.get("width"),
            "height": self.info.video.get("height"),
            "bitrateKbps": self.info.bitrate_kbps,
            "targetKbps": self.target_kbps,
            "audio": {
                "codec": audio.get("codec_name"),
                "channels": audio.get("channels"),
                "language": (audio.get("tags") or {}).get("language"),
            } if audio else None,
            "audioIndex": self.audio_index,
            "audioTracks": [{
                "lang": subtitle_lang((a.get("tags") or {}).get("language")),
                "title": str((a.get("tags") or {}).get("title") or "")[:60],
                "codec": a.get("codec_name"),
                "channels": a.get("channels"),
            } for a in self.info.audio],
        }

    def progress(self) -> dict:
        stream = self.stream
        if stream is None:
            return {"streamId": None, "producedEnd": 0.0, "ended": False}
        end, ended = self._stream_progress()
        return {
            "streamId": stream.id,
            "producedEnd": round(end, 2),
            "ended": ended,
        }


def _remove_later(path: Path, delay: float = 60.0) -> None:
    """Delete an old stream folder after clients have had time to switch."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        shutil.rmtree(path, ignore_errors=True)
        return
    loop.call_later(delay, lambda: shutil.rmtree(path, ignore_errors=True))


def clear_hls_dir(cfg: Settings) -> None:
    if cfg.hls_dir.exists():
        shutil.rmtree(cfg.hls_dir, ignore_errors=True)
    cfg.hls_dir.mkdir(parents=True, exist_ok=True)


_TITLE_CUT = re.compile(
    r"\b(2160p|1080p|720p|480p|x264|x265|h\.?264|h\.?265|hevc|web[- .]?dl|webrip|bluray|brrip|"
    r"hdrip|dvdrip|hdtv|remux|proper|repack|10bit|dts|ac3|aac|ddp?5\.1)\b",
    re.IGNORECASE,
)


def clean_title(filename: str) -> str:
    """'The.Matrix.1999.1080p.BluRay.x264-GRP.mkv' -> 'The Matrix 1999'."""
    stem = Path(filename).stem
    text = re.sub(r"[._]+", " ", stem)
    year = re.search(r"\b(19\d{2}|20\d{2})\b", text)
    if year:
        text = text[: year.end()]
    else:
        cut = _TITLE_CUT.search(text)
        if cut:
            text = text[: cut.start()]
    text = re.sub(r"[\[\(].*?[\]\)]", " ", text)
    return re.sub(r"\s+", " ", text).strip(" -") or stem
