from __future__ import annotations

import hmac
import os
import subprocess
import time
import uuid
from pathlib import Path

import modal

APP_NAME = "vikara-longlive"
MODEL_VOLUME = modal.Volume.from_name("longlive-model-cache", create_if_missing=True, version=2)
RUNTIME_SECRET = modal.Secret.from_name("longlive-runtime")
API_SECRET = modal.Secret.from_name("longlive-api-auth")
LONG_LIVE_COMMIT = "f17d764fa477d70f1f2b36ac3716110112541254"
LONG_LIVE_ROOT = Path("/opt/LongLive/LongLive1.0")
MODEL_ROOT = Path("/models")
WAN_ROOT = MODEL_ROOT / "wan" / "Wan2.1-T2V-1.3B"
LONG_LIVE_WEIGHTS = MODEL_ROOT / "longlive"

app = modal.App(APP_NAME)

download_image = modal.Image.debian_slim(python_version="3.10").pip_install("huggingface_hub>=0.28.0")

base = (
    modal.Image.from_registry(
        "nvidia/cuda:12.8.1-cudnn-devel-ubuntu22.04",
        add_python="3.10",
    )
    .apt_install(
        "git", "ffmpeg", "build-essential", "ninja-build",
        "libgl1", "libglib2.0-0", "libsm6", "libxext6", "libxrender1",
    )
    .pip_install(
        "torch==2.8.0", "torchvision==0.23.0",
        extra_index_url="https://download.pytorch.org/whl/cu128",
    )
    .pip_install(
        "diffusers==0.31.0", "transformers>=4.49.0", "tokenizers>=0.20.3",
        "accelerate>=1.1.1", "tqdm", "imageio", "easydict", "ftfy",
        "imageio-ffmpeg", "omegaconf", "einops", "av==13.1.0",
        "sentencepiece", "pydantic==2.10.6", "peft",
        "huggingface_hub>=0.28.0", "boto3", "fastapi>=0.115", "numpy<2",
    )
    .pip_install("flash-attn==2.7.4.post1", extra_options="--no-build-isolation")
    .run_commands(
        "git clone https://github.com/NVlabs/LongLive.git /opt/LongLive",
        f"cd /opt/LongLive && git checkout {LONG_LIVE_COMMIT}",
    )
    .env({"PYTHONUNBUFFERED": "1", "HF_HOME": "/models/hf-cache"})
)

@app.function(
    image=download_image,
    cpu=4,
    memory=16384,
    timeout=7200,
    volumes={"/models": MODEL_VOLUME},
)
def download_models() -> dict:
    """Download public upstream checkpoints once into a persistent Modal Volume."""
    from huggingface_hub import snapshot_download

    wan_required = [
        WAN_ROOT / "models_t5_umt5-xxl-enc-bf16.pth",
        WAN_ROOT / "Wan2.1_VAE.pth",
        WAN_ROOT / "diffusion_pytorch_model.safetensors",
        WAN_ROOT / "google" / "umt5-xxl",
    ]
    longlive_required = [
        LONG_LIVE_WEIGHTS / "models" / "longlive_base.pt",
        LONG_LIVE_WEIGHTS / "models" / "lora.pt",
    ]

    if not all(path.exists() for path in wan_required):
        snapshot_download(
            repo_id="Wan-AI/Wan2.1-T2V-1.3B",
            local_dir=str(WAN_ROOT),
            allow_patterns=[
                "config.json", "diffusion_pytorch_model.safetensors",
                "Wan2.1_VAE.pth", "models_t5_umt5-xxl-enc-bf16.pth",
                "google/**",
            ],
        )
    if not all(path.exists() for path in longlive_required):
        snapshot_download(
            repo_id="Efficient-Large-Model/LongLive-1.3B",
            local_dir=str(LONG_LIVE_WEIGHTS),
            allow_patterns=["models/longlive_base.pt", "models/lora.pt"],
        )
    MODEL_VOLUME.commit()
    return {"status": "ready", "volume": "longlive-model-cache", "model_bytes_estimate": 26_000_000_000}


@app.cls(
    image=base,
    gpu="H100",
    cpu=16,
    memory=65536,
    timeout=3600,
    scaledown_window=120,
    max_containers=1,
    volumes={"/models": MODEL_VOLUME},
    secrets=[RUNTIME_SECRET],
)
class LongLiveService:
    @modal.enter()
    def load_pipeline(self):
        load_started = time.perf_counter()
        import sys

        if not LONG_LIVE_ROOT.is_dir():
            raise RuntimeError(f"LongLive source directory is missing: {LONG_LIVE_ROOT}")
        if not (WAN_ROOT / "models_t5_umt5-xxl-enc-bf16.pth").exists():
            raise RuntimeError("Model weights are missing. Run download_models before deploying the API.")

        # LongLive imports its pipeline and utils as top-level packages. Set the
        # project working directory and Python path before importing either.
        os.chdir(LONG_LIVE_ROOT)
        sys.path.insert(0, str(LONG_LIVE_ROOT))

        import torch
        import peft
        from omegaconf import OmegaConf
        from pipeline.interactive_causal_inference import InteractiveCausalInferencePipeline
        from utils.lora_utils import configure_lora_for_model
        from utils.memory import DynamicSwapInstaller
        (LONG_LIVE_ROOT / "wan_models").symlink_to(MODEL_ROOT / "wan", target_is_directory=True)
        (LONG_LIVE_ROOT / "longlive_models").symlink_to(LONG_LIVE_WEIGHTS, target_is_directory=True)

        self.device = torch.device("cuda")
        torch.set_grad_enabled(False)
        torch.backends.cuda.matmul.allow_tf32 = True
        self.config = OmegaConf.load("configs/longlive_interactive_inference.yaml")
        self.config.generator_ckpt = str(LONG_LIVE_WEIGHTS / "models" / "longlive_base.pt")
        self.config.lora_ckpt = str(LONG_LIVE_WEIGHTS / "models" / "lora.pt")
        self.config.model_kwargs.use_infinite_attention = True

        self.pipeline = InteractiveCausalInferencePipeline(self.config, device=self.device)
        checkpoint = torch.load(self.config.generator_ckpt, map_location="cpu", weights_only=False)
        state_key = "generator_ema" if self.config.use_ema else "generator"
        self.pipeline.generator.load_state_dict(checkpoint[state_key])

        self.pipeline.is_lora_enabled = False
        if self.config.adapter and configure_lora_for_model is not None:
            self.pipeline.generator.model = configure_lora_for_model(
                self.pipeline.generator.model,
                model_name="generator",
                lora_config=self.config.adapter,
                is_main_process=True,
            )
            lora_checkpoint = torch.load(self.config.lora_ckpt, map_location="cpu", weights_only=False)
            lora_state = lora_checkpoint["generator_lora"] if isinstance(lora_checkpoint, dict) and "generator_lora" in lora_checkpoint else lora_checkpoint
            peft.set_peft_model_state_dict(self.pipeline.generator.model, lora_state)
            self.pipeline.is_lora_enabled = True

        self.pipeline = self.pipeline.to(dtype=torch.bfloat16)
        self.pipeline.generator.to(device=self.device)
        self.pipeline.vae.to(device=self.device)
        self.low_memory = True
        DynamicSwapInstaller.install_model(self.pipeline.text_encoder, device=self.device)
        self.model_load_seconds = round(time.perf_counter() - load_started, 2)

    @modal.method()
    def generate(self, data: dict) -> dict:
        import boto3
        import torch
        from einops import rearrange
        from torchvision.io import write_video

        prompts = data.get("prompts")
        duration = data.get("duration_seconds", 60)
        seed = data.get("seed", 42)
        if not isinstance(prompts, list) or not 1 <= len(prompts) <= 24:
            raise ValueError("prompts must contain 1–24 scene prompts")
        if not isinstance(duration, int) or not 10 <= duration <= 180:
            raise ValueError("duration_seconds must be an integer between 10 and 180")
        if not isinstance(seed, int):
            raise ValueError("seed must be an integer")
        if any(not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 2000 for prompt in prompts):
            raise ValueError("each prompt must contain 1–2000 characters")

        request_id = data.get("request_id") or str(uuid.uuid4())
        uuid.UUID(request_id)
        account_id = os.environ["R2_ACCOUNT_ID"]
        bucket = os.environ["R2_BUCKET_NAME"]
        s3 = boto3.client(
            "s3",
            endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
            region_name="auto",
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        )
        object_key = f"generated/{request_id}.mp4"

        try:
            s3.head_object(Bucket=bucket, Key=object_key)
            return self._result_url(s3, bucket, object_key, request_id, duration, True, model_load_seconds=self.model_load_seconds)
        except Exception as exc:
            status = getattr(exc, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status not in (403, 404):
                raise

        started = time.perf_counter()
        frames = ((duration * 16 + 2) // 3) * 3
        switches = [
            round((frames * i / len(prompts)) / 3) * 3
            for i in range(1, len(prompts))
        ]
        torch.manual_seed(seed)
        noise = torch.randn([1, frames, 16, 60, 104], device=self.device, dtype=torch.bfloat16)
        inference_started = time.perf_counter()
        video = self.pipeline.inference(
            noise=noise,
            text_prompts_list=[prompts],
            switch_frame_indices=switches,
            return_latents=False,
            low_memory=self.low_memory,
        )
        torch.cuda.synchronize()
        inference_seconds = round(time.perf_counter() - inference_started, 2)
        video_frames = rearrange(video, "b t c h w -> b t h w c")[0] * 255.0
        raw_path = Path("/tmp") / f"{request_id}-raw.mp4"
        final_path = Path("/tmp") / f"{request_id}.mp4"
        write_video(
            str(raw_path), video_frames.to(torch.uint8).cpu(), fps=16,
            video_codec="libx264", options={"crf": "20", "preset": "medium"},
        )
        del video, video_frames, noise
        torch.cuda.empty_cache()

        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(raw_path),
                "-vf", "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(final_path),
            ],
            check=True, capture_output=True, text=True,
        )
        s3.upload_file(
            str(final_path), bucket, object_key,
            ExtraArgs={
                "ContentType": "video/mp4",
                "Metadata": {"model": "LongLive-1.3B", "duration-seconds": str(duration), "fps": "16"},
            },
        )
        return self._result_url(
            s3, bucket, object_key, request_id, duration, False,
            round(time.perf_counter() - started, 2),
            model_load_seconds=self.model_load_seconds,
            inference_seconds=inference_seconds,
        )

    @staticmethod
    def _result_url(s3, bucket, key, request_id, duration, reused, elapsed=None, model_load_seconds=None, inference_seconds=None):
        public_base = os.environ.get("R2_PUBLIC_BASE_URL", "").rstrip("/")
        url = f"{public_base}/{key}" if public_base else s3.generate_presigned_url(
            "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=86400
        )
        return {
            "status": "completed",
            "request_id": request_id,
            "model": "LongLive-1.3B",
            "duration_seconds": duration,
            "actual_duration_seconds": round(((duration * 16 + 2) // 3) * 3 / 16, 3),
            "fps": 16,
            "native_resolution": "832x480",
            "output_resolution": "1280x720",
            "object_key": key,
            "video_url": url,
            "generation_and_upload_seconds": elapsed,
            "model_load_seconds": model_load_seconds,
            "inference_seconds": inference_seconds,
            "reused": reused,
        }


@app.function(
    image=base,
    cpu=2,
    memory=4096,
    timeout=3600,
    secrets=[API_SECRET],
)
@modal.asgi_app()
def api():
    from fastapi import FastAPI, Header, HTTPException

    web = FastAPI(title="Vikara LongLive Video Engine", version="1.0.0")

    def authenticate(key: str | None):
        expected = os.environ.get("LONGLIVE_API_KEY", "")
        if not expected or not key or not hmac.compare_digest(key, expected):
            raise HTTPException(status_code=401, detail="Invalid API key")

    @web.get("/health")
    def health():
        return {"status": "online", "model": "LongLive-1.3B", "gpu": "H100", "model_load": "on-demand", "mode": "async"}

    @web.post("/v1/generate", status_code=202)
    def submit(payload: dict, x_api_key: str | None = Header(default=None)):
        authenticate(x_api_key)
        duration = payload.get("duration_seconds", 60)
        prompts = payload.get("prompts")
        seed = payload.get("seed", 42)
        if not isinstance(duration, int) or not 10 <= duration <= 180:
            raise HTTPException(status_code=422, detail="duration_seconds must be an integer between 10 and 180.")
        if not isinstance(prompts, list) or not 1 <= len(prompts) <= 24:
            raise HTTPException(status_code=422, detail="Provide 1–24 scene prompts.")
        if any(not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 2000 for prompt in prompts):
            raise HTTPException(status_code=422, detail="Each prompt must contain 1–2000 characters.")
        if not isinstance(seed, int) or not -(2**63) <= seed < 2**64:
            raise HTTPException(status_code=422, detail="seed must be a signed 64-bit or unsigned 64-bit integer.")
        request_id = payload.get("request_id") or str(uuid.uuid4())
        if not isinstance(request_id, str):
            raise HTTPException(status_code=422, detail="request_id must be a UUID string.")
        try:
            uuid.UUID(request_id)
        except ValueError:
            raise HTTPException(status_code=422, detail="request_id must be a UUID.")
        payload["request_id"] = request_id
        call = LongLiveService().generate.spawn(payload)
        return {
            "status": "queued",
            "request_id": request_id,
            "job_id": call.object_id,
            "status_url": f"/v1/jobs/{call.object_id}",
        }

    @web.get("/v1/jobs/{job_id}")
    def get_job(job_id: str, x_api_key: str | None = Header(default=None)):
        authenticate(x_api_key)
        try:
            call = modal.FunctionCall.from_id(job_id)
            result = call.get(timeout=0)
            return {"status": "completed", "job_id": job_id, "result": result}
        except TimeoutError:
            return {"status": "running", "job_id": job_id}
        except Exception as exc:
            return {"status": "failed", "job_id": job_id, "error": str(exc)[:500]}

    return web
