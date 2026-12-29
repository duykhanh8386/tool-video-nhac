from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass
from pathlib import Path

from audio.duration import main_audio_duration
from models.loop_project import LoopProject
from models.settings_model import AppSettings
from models.visual_project import VisualProject
from render.ffprobe import probe_media
from render.nvenc import resolve_encoder
from utils.media import existing_file
from utils.paths import CACHE_DIR, ensure_app_dirs, unique_output
from utils.process import hidden_process_kwargs
from visual.compositor import build_visual_graph


@dataclass
class RenderJob:
    command: list[str]
    output: Path
    duration: float
    label: str


_STRIP_METADATA_ARGS: list[str] = ["-map_metadata", "-1", "-map_chapters", "-1"]


def _filter_script(value: str) -> str:
    """Keep large per-character animation graphs off the Windows command line."""
    ensure_app_dirs()
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    path = CACHE_DIR / f"filter_{digest}.txt"
    if not path.exists():
        path.write_text(value, encoding="utf-8")
    return str(path)


def _resolve_source_video_bitrate_bps(video_info) -> int:
    """Resolve input video bitrate in bps, falling back cleanly if stream metadata omits bit_rate."""
    v_bps = int(getattr(video_info, "video_bitrate", 0) or 0)
    if v_bps <= 0:
        total_bps = int(getattr(video_info, "bitrate", 0) or 0)
        a_bps = int(getattr(video_info, "audio_bitrate", 0) or 0)
        if total_bps > 0:
            if a_bps <= 0 and getattr(video_info, "has_audio", False):
                a_bps = min(192_000, total_bps // 5)
            v_bps = max(0, total_bps - min(a_bps, total_bps // 3)) or total_bps
        elif getattr(video_info, "file_size", 0) > 65536 and getattr(video_info, "duration", 0) > 0:
            est_total = int(round((float(video_info.file_size) * 8.0) / float(video_info.duration)))
            if a_bps <= 0 and getattr(video_info, "has_audio", False):
                a_bps = 192_000
            v_bps = max(0, est_total - min(a_bps, est_total // 4)) or est_total
        else:
            w = int(getattr(video_info, "width", 0) or 0)
            h = int(getattr(video_info, "height", 0) or 0)
            max_dim, min_dim = max(w, h), min(w, h)
            if max_dim >= 3840 or min_dim >= 2160:
                v_bps = 10_000_000
            elif max_dim >= 2560 or min_dim >= 1440:
                v_bps = 6_500_000
            elif max_dim >= 1920 or min_dim >= 1080:
                v_bps = 4_500_000
            else:
                v_bps = 2_500_000
    return max(400_000, int(v_bps))


def _loop_video_encoding(encoder: str, target_bitrate_bps: int) -> list[str]:
    """Encode re-encoded loop videos at the same bounded VBR bitrate as the input video."""
    target_kbps = max(400, int(round(target_bitrate_bps / 1000.0)))
    maxrate_kbps = max(target_kbps, int(round(target_kbps * 1.08)))
    bufsize_kbps = max(target_kbps * 2, 1000)
    rate_flags = ["-b:v", f"{target_kbps}k", "-maxrate", f"{maxrate_kbps}k", "-bufsize", f"{bufsize_kbps}k"]
    if encoder == "copy":
        return ["-c:v", "copy"]
    if encoder == "libx264":
        return ["-c:v", "libx264", "-preset", "veryfast", *rate_flags, "-threads", "0"]
    if encoder == "hevc_nvenc":
        return ["-c:v", "hevc_nvenc", "-preset", "p4", "-rc", "vbr", *rate_flags, "-tag:v", "hvc1"]
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", *rate_flags]
    if encoder == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "veryfast", *rate_flags]
    if encoder == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "speed", *rate_flags]
    if encoder == "h264_mf":
        return ["-c:v", "h264_mf", "-b:v", f"{target_kbps}k"]
    return ["-c:v", encoder, *rate_flags]


def _video_encoding(encoder: str) -> list[str]:
    if encoder == "copy":
        return ["-c:v", "copy"]
    if encoder == "libx264":
        return ["-c:v", encoder, "-preset", "ultrafast", "-crf", "23", "-threads", "0"]
    if encoder == "hevc_nvenc":
        return ["-c:v", encoder, "-preset", "p1", "-cq", "25", "-tag:v", "hvc1"]
    if encoder == "h264_nvenc":
        return ["-c:v", encoder, "-preset", "p1", "-cq", "24"]
    if encoder == "h264_qsv":
        return ["-c:v", encoder, "-preset", "veryfast", "-global_quality", "24"]
    if encoder == "h264_amf":
        return ["-c:v", encoder, "-quality", "speed", "-rc", "cqp", "-qp_p", "24", "-qp_i", "24"]
    if encoder == "h264_mf":
        return ["-c:v", encoder, "-b:v", "8M"]
    return ["-c:v", encoder, "-preset", "p1", "-cq", "24"]


def build_visual_job(project: VisualProject, settings: AppSettings) -> RenderJob:
    project.background = existing_file(project.background, "background")
    for attr, label in (("font_file", "font"), ("artwork", "artwork"), ("logo", "logo"), ("platform_icons", "platform icons"), ("audio", "audio"), ("waveform_media", "file sóng"), ("effect_overlay", "overlay toàn cảnh"), ("lut", "LUT")):
        value = getattr(project, attr)
        if value:
            setattr(project, attr, existing_file(value, label))
    background_info = probe_media(project.background, settings.ffprobe_path)
    if not background_info.has_video:
        raise ValueError("Background không có video/image stream hợp lệ.")
    if project.audio:
        clean_visual_audio = prepare_clean_audio(project.audio, settings.ffmpeg_path)
        if not probe_media(clean_visual_audio, settings.ffprobe_path).has_audio:
            raise ValueError("Reactive audio không có audio stream.")
        project.audio = clean_visual_audio
    if not project.output_folder:
        raise ValueError("Chưa chọn thư mục output.")
    try:
        width, height = (int(value) for value in project.resolution.split("x", 1))
    except (ValueError, AttributeError):
        width, height = 1920, 1080
    encoder = resolve_encoder(project.encoder, settings.ffmpeg_path)
    graph = build_visual_graph(project, width, height)
    output = unique_output(project.output_folder, project.output_name, "visual", ".mp4")
    command = [
        settings.ffmpeg_path, "-hide_banner", "-y", *graph.inputs,
        "-filter_complex_script", _filter_script(graph.filter_complex), "-map", graph.video_map,
    ]
    if graph.audio_map:
        command += ["-map", graph.audio_map, "-c:a", "aac", "-b:a", "320k"]
    command += [*_STRIP_METADATA_ARGS, *_video_encoding(encoder), "-r", str(project.fps), "-t", "60.000", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(output)]
    return RenderJob(command, output, 60.0, "Visual 60 giây")


def prepare_seamless_video(
    video_path: str,
    duration: float,
    ffmpeg: str,
    *,
    target_bitrate_bps: int | None = None,
) -> str:
    """Creates a seamless crossfade loop clip so that each loop cycle transitions smoothly without hard cuts."""
    if duration < 2.0:
        return video_path
    ensure_app_dirs()
    trans = min(1.0, duration / 4.0)
    stem = Path(video_path).stem
    try:
        mtime = int(Path(video_path).stat().st_mtime)
    except Exception:
        mtime = 0

    if target_bitrate_bps is not None and target_bitrate_bps > 0:
        for legacy_cache in CACHE_DIR.glob("seamless_v_*.mp4"):
            try:
                legacy_cache.unlink(missing_ok=True)
            except OSError:
                pass
        target_kbps = max(400, int(round(target_bitrate_bps / 1000.0)))
        maxrate_kbps = max(target_kbps, int(round(target_kbps * 1.08)))
        bufsize_kbps = max(target_kbps * 2, 1000)
        cache_file = CACHE_DIR / f"seamless_v2_{stem}_{mtime}_{int(trans * 1000)}_{target_kbps}k.mp4"
    else:
        cache_file = CACHE_DIR / f"seamless_v_{stem}_{mtime}_{int(trans * 1000)}.mp4"

    if cache_file.exists() and cache_file.stat().st_size > 0:
        return str(cache_file)

    body_end = duration - trans
    filter_expr = (
        f"[0:v]split=3[v_body][v_head][v_tail]; "
        f"[v_body]trim=start={trans:.3f}:end={body_end:.3f},setpts=PTS-STARTPTS[body]; "
        f"[v_head]trim=start={body_end:.3f}:end={duration:.3f},setpts=PTS-STARTPTS[head]; "
        f"[v_tail]trim=start=0:end={trans:.3f},setpts=PTS-STARTPTS[tail]; "
        f"[head][tail]xfade=transition=fade:duration={trans:.3f}:offset=0[trans]; "
        f"[body][trans]concat=n=2:v=1:a=0[vout]"
    )
    if target_bitrate_bps is not None and target_bitrate_bps > 0:
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-threads", "0", "-i", video_path,
            "-filter_complex", filter_expr, "-map", "[vout]",
            *_STRIP_METADATA_ARGS,
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{target_kbps}k",
            "-maxrate", f"{maxrate_kbps}k",
            "-bufsize", f"{bufsize_kbps}k",
            "-pix_fmt", "yuv420p",
            str(cache_file),
        ]
        timeout_sec = 300
    else:
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", video_path,
            "-filter_complex", filter_expr, "-map", "[vout]",
            *_STRIP_METADATA_ARGS,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            str(cache_file),
        ]
        timeout_sec = 60
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=timeout_sec, check=False, **hidden_process_kwargs())
        if res.returncode == 0 and cache_file.exists() and cache_file.stat().st_size > 0:
            return str(cache_file)
    except Exception:
        pass
    return video_path


def prepare_clean_audio(audio_path: str, ffmpeg: str) -> str:
    """
    Strip ID3v1/ID3v2/APEv2 tags, AI generator metadata/comments, chapters, and embedded
    attached_pic cover art into a cached copy under CACHE_DIR without modifying the source file.
    """
    src = Path(audio_path)
    if not src.is_file():
        return audio_path
    try:
        st = src.stat()
    except OSError:
        return audio_path
    if st.st_size < 1024:
        return audio_path

    ensure_app_dirs()
    digest = hashlib.sha256(
        f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8")
    ).hexdigest()[:16]
    suffix = src.suffix.lower() or ".mp3"
    cache_file = CACHE_DIR / f"clean_a_{digest}{suffix}"
    if cache_file.is_file() and cache_file.stat().st_size > 0:
        return str(cache_file)

    extra_tag_flags = ["-write_id3v1", "0", "-id3v2_version", "0"] if suffix == ".mp3" else []
    cmd_copy = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-vn", "-sn", "-dn", "-i", str(src),
        "-map", "0:a:0", *_STRIP_METADATA_ARGS,
        "-c:a", "copy", *extra_tag_flags,
        str(cache_file),
    ]
    try:
        res = subprocess.run(cmd_copy, capture_output=True, timeout=60, check=False, **hidden_process_kwargs())
        if res.returncode == 0 and cache_file.is_file() and cache_file.stat().st_size > 0:
            return str(cache_file)
    except Exception:
        pass
    try:
        cache_file.unlink(missing_ok=True)
    except OSError:
        pass

    wav_cache = CACHE_DIR / f"clean_a_{digest}.wav"
    if wav_cache.is_file() and wav_cache.stat().st_size > 0:
        return str(wav_cache)
    cmd_wav = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-vn", "-sn", "-dn", "-i", str(src),
        "-map", "0:a:0", *_STRIP_METADATA_ARGS,
        "-c:a", "pcm_s16le",
        str(wav_cache),
    ]
    try:
        res_wav = subprocess.run(cmd_wav, capture_output=True, timeout=120, check=False, **hidden_process_kwargs())
        if res_wav.returncode == 0 and wav_cache.is_file() and wav_cache.stat().st_size > 0:
            return str(wav_cache)
    except Exception:
        pass
    try:
        wav_cache.unlink(missing_ok=True)
    except OSError:
        pass
    return audio_path


def prepare_seamless_audio(audio_path: str, duration: float, ffmpeg: str) -> str:
    """Creates a seamless crossfade loop clip so that each audio cycle transitions smoothly without hard cuts."""
    if duration < 4.0:
        return audio_path
    ensure_app_dirs()
    trans = min(1.5, duration / 8.0)
    stem = Path(audio_path).stem
    try:
        mtime = int(Path(audio_path).stat().st_mtime)
    except Exception:
        mtime = 0
    cache_file = CACHE_DIR / f"seamless_a_{stem}_{mtime}_{int(trans * 1000)}.wav"
    if cache_file.exists() and cache_file.stat().st_size > 0:
        return str(cache_file)

    body_end = duration - trans
    filter_expr = (
        f"[0:a]asplit=3[a_body][a_head][a_tail]; "
        f"[a_body]atrim=start={trans:.3f}:end={body_end:.3f},asetpts=PTS-STARTPTS[body]; "
        f"[a_head]atrim=start={body_end:.3f}:end={duration:.3f},asetpts=PTS-STARTPTS[head]; "
        f"[a_tail]atrim=start=0:end={trans:.3f},asetpts=PTS-STARTPTS[tail]; "
        f"[head][tail]acrossfade=d={trans:.3f}:c1=tri:c2=tri[trans]; "
        f"[body][trans]concat=n=2:v=0:a=1[aout]"
    )
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-vn", "-i", audio_path,
        "-filter_complex", filter_expr, "-map", "[aout]", *_STRIP_METADATA_ARGS,
        str(cache_file),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=60, check=False, **hidden_process_kwargs())
        if res.returncode == 0 and cache_file.exists() and cache_file.stat().st_size > 0:
            return str(cache_file)
    except Exception:
        pass
    return audio_path


def build_loop_job(project: LoopProject, settings: AppSettings) -> RenderJob:
    project.video = existing_file(project.video, "video")
    project.main_audio = existing_file(project.main_audio, "main music")
    if project.background_audio:
        project.background_audio = existing_file(project.background_audio, "background music")
    if not project.output_folder:
        raise ValueError("Chưa chọn thư mục output.")
    video_info = probe_media(project.video, settings.ffprobe_path)
    if not video_info.has_video:
        raise ValueError("File video không có video stream.")
    raw_audio_duration = main_audio_duration(project.main_audio, settings.ffprobe_path)
    trim_start = max(0.0, float(getattr(project, "main_trim_start", 0.0) or 0.0))
    trim_end = max(0.0, float(getattr(project, "main_trim_end", 0.0) or 0.0))
    if trim_start + trim_end >= raw_audio_duration:
        trim_start = 0.0
        trim_end = 0.0
    effective_audio_duration = max(1.0, raw_audio_duration - trim_start - trim_end)

    if project.duration_mode == "custom" and project.custom_duration > 0:
        duration = float(project.custom_duration)
    else:
        duration = effective_audio_duration
    if project.background_audio and not probe_media(project.background_audio, settings.ffprobe_path).has_audio:
        raise ValueError("Background music không có audio stream.")
    output = unique_output(project.output_folder, project.output_name, "final", ".mp4")

    source_video_bps = (
        _resolve_source_video_bitrate_bps(video_info)
        if getattr(project, "match_source_bitrate", False)
        else None
    )

    video_input = project.video
    is_seamless_prepared = False
    if project.seamless_video and video_info.duration and duration > video_info.duration and video_info.duration >= 2.0:
        if source_video_bps is not None:
            prepared = prepare_seamless_video(
                project.video,
                video_info.duration,
                settings.ffmpeg_path,
                target_bitrate_bps=source_video_bps,
            )
        else:
            prepared = prepare_seamless_video(project.video, video_info.duration, settings.ffmpeg_path)
        if prepared != project.video:
            video_input = prepared
            is_seamless_prepared = True

    clean_main_audio = prepare_clean_audio(project.main_audio, settings.ffmpeg_path)
    clean_bg_audio = (
        prepare_clean_audio(project.background_audio, settings.ffmpeg_path)
        if project.background_audio
        else ""
    )

    audio_input = clean_main_audio
    if trim_start == 0.0 and trim_end == 0.0:
        if project.seamless_video and raw_audio_duration and duration > raw_audio_duration and raw_audio_duration >= 4.0:
            audio_input = prepare_seamless_audio(clean_main_audio, raw_audio_duration, settings.ffmpeg_path)

    # Check whether Direct Stream Copy (VideoMusicLooper fast path) is possible
    enc_raw = str(project.encoder or "").strip().lower()
    is_auto = enc_raw in {"auto", ""} or enc_raw.startswith("auto ") or enc_raw.startswith("auto(")
    is_copy_requested = (not is_auto) and ("copy" in enc_raw)
    keep_dimensions = (
        (project.resolution == "Keep source" or not project.resolution)
        and (project.fps == "Keep source" or not project.fps)
    )
    codec_name = str(getattr(video_info, "video_codec", "") or "").lower()
    codec_copyable = is_seamless_prepared or (codec_name in {"h264", "hevc", "h265", "mpeg4"})

    use_stream_copy = (is_copy_requested and keep_dimensions) or (is_auto and keep_dimensions and codec_copyable)

    command = [
        settings.ffmpeg_path, "-hide_banner", "-y",
        "-threads", "0", "-fflags", "+genpts",
        "-stream_loop", "-1", "-i", video_input,
    ]
    if project.duration_mode == "custom" and duration > effective_audio_duration and (trim_start == 0.0 and trim_end == 0.0):
        command += ["-stream_loop", "-1"]
    command += ["-vn", "-i", audio_input]
    if clean_bg_audio:
        if project.loop_background:
            command += ["-stream_loop", "-1"]
        command += ["-vn", "-i", clean_bg_audio]

    # Volume filter strings
    if hasattr(project, "main_volume_db") and project.main_volume_db != 0.0:
        main_vol_str = f"volume={project.main_volume_db:.1f}dB"
    elif project.main_volume != 1.0:
        main_vol_str = f"volume={project.main_volume:.4f}"
    else:
        main_vol_str = f"volume={getattr(project, 'main_volume_db', 0.0):.1f}dB"

    if hasattr(project, "background_volume_db") and project.background_volume_db != -18.0:
        bg_vol_str = f"volume={project.background_volume_db:.1f}dB"
    elif project.background_volume != 0.15:
        bg_vol_str = f"volume={project.background_volume:.4f}"
    else:
        bg_vol_str = f"volume={getattr(project, 'background_volume_db', -18.0):.1f}dB"

    if trim_start > 0.0 or trim_end > 0.0:
        trim_end_pt = raw_audio_duration - trim_end
        main_chain = f"[1:a]atrim=start={trim_start:.3f}:end={trim_end_pt:.3f},asetpts=PTS-STARTPTS"
        if duration > effective_audio_duration:
            main_chain += ",aloop=loop=-1:size=2147483647"
        main_chain += f",{main_vol_str}[main]"
    else:
        main_chain = f"[1:a]{main_vol_str}[main]"

    audio_filters = [main_chain]
    audio_map = "[main]"
    if project.background_audio:
        bg_chain = f"[2:a]{bg_vol_str}"
        if project.background_crossfade and project.crossfade_ms:
            fade = project.crossfade_ms / 1000
            # Softens the initial boundary; stream_loop keeps memory use constant for long outputs.
            bg_chain += f",afade=t=in:st=0:d={fade:.3f}"
        bg_chain += f",atrim=duration={duration:.6f}[bg]"
        audio_filters.append(bg_chain)
        mix = "[main][bg]amix=inputs=2:duration=first:dropout_transition=2"
        if project.normalize:
            mix += ",loudnorm=I=-14:LRA=11:TP=-1.5"
        if duration >= 4.0:
            fade_st = max(0.0, duration - 1.5)
            mix += f",afade=t=out:st={fade_st:.3f}:d=1.5"
        audio_filters.append(mix + "[mix]")
        audio_map = "[mix]"
    elif project.normalize:
        audio_filters.append(f"[main]loudnorm=I=-14:LRA=11:TP=-1.5" + (f",afade=t=out:st={max(0.0, duration - 1.5):.3f}:d=1.5" if duration >= 4.0 else "") + "[mix]")
        audio_map = "[mix]"
    elif duration >= 4.0:
        fade_st = max(0.0, duration - 1.5)
        audio_filters.append(f"[main]afade=t=out:st={fade_st:.3f}:d=1.5[mix]")
        audio_map = "[mix]"

    if use_stream_copy:
        # Fast Direct Stream Copy path (same as VideoMusicLooper)
        command += ["-filter_complex", ";".join(audio_filters), "-map", "0:v:0", "-map", audio_map, *_STRIP_METADATA_ARGS]
        command += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-t", f"{duration:.6f}", "-progress", "pipe:1", "-nostats", str(output)]
        return RenderJob(command, output, duration, "Loop Video + Music (Stream Copy)")

    encoder = resolve_encoder(project.encoder, settings.ffmpeg_path)
    video_filters: list[str] = []
    if project.resolution != "Keep source":
        width, height = project.resolution.split("x", 1)
        video_filters += [f"scale={width}:{height}:force_original_aspect_ratio=decrease", f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black"]
    if project.fps != "Keep source":
        video_filters.append(f"fps={project.fps}")
    video_filters += ["setpts=PTS-STARTPTS", "format=yuv420p"]
    if duration >= 4.0:
        fade_st = max(0.0, duration - 1.5)
        video_filters.append(f"fade=t=out:st={fade_st:.3f}:d=1.5")

    filter_complex = f"[0:v]{','.join(video_filters)}[vout];" + ";".join(audio_filters)
    command += ["-filter_complex", filter_complex, "-map", "[vout]", "-map", audio_map, *_STRIP_METADATA_ARGS]
    enc_args = _loop_video_encoding(encoder, source_video_bps) if source_video_bps else _video_encoding(encoder)
    command += [*enc_args, "-c:a", "aac", "-b:a", "192k", "-t", f"{duration:.6f}", "-pix_fmt", "yuv420p", "-progress", "pipe:1", "-nostats", str(output)]
    return RenderJob(command, output, duration, "Loop Video + Music")


def build_audio_job(inputs: list[str], volumes: list[float], output_folder: str, output_name: str, normalize: bool, settings: AppSettings) -> RenderJob:
    if not inputs:
        raise ValueError("Chưa chọn main audio.")
    inputs = [existing_file(path, "audio") for path in inputs]
    if len(inputs) != len(volumes):
        raise ValueError("Số volume không khớp số track audio.")
    for path in inputs:
        if not probe_media(path, settings.ffprobe_path).has_audio:
            raise ValueError(f"File không có audio stream: {path}")
    duration = main_audio_duration(inputs[0], settings.ffprobe_path)
    clean_inputs = [prepare_clean_audio(path, settings.ffmpeg_path) for path in inputs]
    if not output_folder:
        raise ValueError("Chưa chọn thư mục output.")
    suffix = Path(output_name).suffix.lower() or ".mp3"
    if suffix not in {".wav", ".flac", ".mp3", ".aac", ".m4a"}:
        suffix = ".mp3"
    base_name = Path(output_name).stem if output_name else "audio_mix"
    output = unique_output(output_folder, base_name + suffix, "audio_mix")
    command = [settings.ffmpeg_path, "-hide_banner", "-y", "-vn", "-i", clean_inputs[0]]
    for path in clean_inputs[1:]:
        command += ["-stream_loop", "-1", "-vn", "-i", path]
    chains = [f"[{index}:a]volume={max(0, volumes[index]):.4f},atrim=duration={duration:.6f}[a{index}]" for index in range(len(clean_inputs))]
    labels = "".join(f"[a{index}]" for index in range(len(clean_inputs)))
    mix = f"{labels}amix=inputs={len(clean_inputs)}:duration=first:dropout_transition=2"
    if normalize:
        mix += ",loudnorm=I=-14:LRA=11:TP=-1.5"
    chains.append(mix + "[aout]")
    codecs = {".wav": ["-c:a", "pcm_s24le"], ".flac": ["-c:a", "flac"], ".mp3": ["-c:a", "libmp3lame", "-b:a", "320k"], ".aac": ["-c:a", "aac", "-b:a", "320k"], ".m4a": ["-c:a", "aac", "-b:a", "320k"]}
    extra_tag_flags = ["-write_id3v1", "0", "-id3v2_version", "0"] if suffix == ".mp3" else []
    command += ["-filter_complex", ";".join(chains), "-map", "[aout]", *_STRIP_METADATA_ARGS, *codecs[suffix], *extra_tag_flags, "-t", f"{duration:.6f}", "-progress", "pipe:1", "-nostats", str(output)]
    return RenderJob(command, output, duration, "Audio Mixer")
