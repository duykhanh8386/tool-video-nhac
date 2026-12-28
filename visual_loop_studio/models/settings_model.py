from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass
class AppSettings:
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    last_input_folder: str = ""
    last_output_folder: str = ""
    encoder: str = "Auto"
    resolution: str = "1920x1080"
    fps: int = 30
    comfyui_url: str = "http://127.0.0.1:8188"
    comfyui_workflow: str = ""
    local_ai_root: str = ""
    local_ai_auto_start: bool = True
    # Legacy only. New values are stored in Windows Credential Manager and
    # this field is removed when settings.json is written.
    gemini_api_key: str = ""
    byteplus_las_base_url: str = "https://operator.las.ap-southeast-1.bytepluses.com/api/v1"
    ai_batch_concurrency: int = 2
    ai_retry_limit: int = 3
    ai_daily_budget: float = 0.0
    ai_batch_budget: float = 0.0
    ai_estimated_cloud_cost_per_second: float = 0.0
    google_oauth_client_json: str = ""
    muse_start_url: str = "https://muse.ai/"
    muse_connection_mode: str = "manual_browser"
    muse_task_mode: str = "video"
    muse_headless: bool = False
    muse_concurrency: int = 1
    muse_auto_refresh_minutes: int = 60
    muse_style_suffix: str = ""
    zsky_start_url: str = "https://zsky.ai/create"
    zsky_headless: bool = False
    zsky_concurrency: int = 1
    zsky_trim_seconds: float = 1.5
    zsky_last_output_folder: str = ""
    movoa_start_url: str = "https://movoa.ai/video/text-to-video"
    movoa_headless: bool = False
    movoa_concurrency: int = 1
    movoa_trim_seconds: float = 1.5
    movoa_aspect_ratio: str = "16:9"
    movoa_last_output_folder: str = ""
    veo_flow_start_url: str = "https://flow.google.com/"
    veo_flow_headless: bool = False
    veo_flow_concurrency: int = 1
    veo_flow_pipeline_size: int = 5
    veo_flow_model: str = "Veo 3.1 - Lite [Lower Priority]"
    veo_flow_mode: str = "ingredients"
    veo_flow_aspect_ratio: str = "16:9"
    veo_flow_duration: str = "8 giây"
    veo_flow_outputs_per_prompt: int = 1
    veo_flow_resolution: str = "1080p"
    veo_flow_ensure_1080p_ffmpeg: bool = True
    veo_flow_style_suffix: str = ""
    veo_flow_last_output_folder: str = ""
    veo_flow_last_image_folder: str = ""
    local_farm_comfyui_url: str = "http://127.0.0.1:8188"
    local_farm_model: str = "dmd4"
    local_farm_resolution: str = "832x480"
    local_farm_aspect_ratio: str = "16:9"
    local_farm_duration: int = 5
    local_farm_last_output_folder: str = ""
    playlist_last_mp3_folder: str = ""
    playlist_last_output_folder: str = ""
    playlist_provider: str = "wan"
    playlist_wan_variant: str = "dmd4"
    playlist_prompt_template: str = "{prompt}, mood theo bài hát \"{title}\", cinematic, smooth motion"
    playlist_use_template: bool = True
    playlist_mismatch_mode: str = "loop"
    playlist_duration: int = 5
    playlist_resolution: str = "1280x704"
    playlist_conflict_mode: str = "suffix"
    playlist_keep_thumbnail: bool = True
    playlist_muse_cookie: str = ""
    playlist_auto_youtube_thumb: bool = True
    playlist_master_prompt: str = ""
    playlist_flow_model: str = "Veo 3.1 - Lite [Lower Priority]"
    playlist_flow_account_id: str = ""
    playlist_flow_resolution: str = "1080p"
    playlist_flow_headless: bool = False
    playlist_flow_redesign_thumb: bool = True
    playlist_flow_image_model: str = "Nano Banana 3"
    playlist_flow_image_resolution: str = "2K"
    playlist_flow_image_thinking: str = "Cao"
    playlist_flow_image_prompt: str = (
        "giảm/tăng 5% màu nền và tăng 5% độ nét cho ảnh\n"
        "thay background và font chữ phù hợp tạo ảnh chuyên nghiệp hơn"
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "AppSettings":
        allowed = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in (value or {}).items() if k in allowed})
