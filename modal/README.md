# LongLive on Modal

LongLive 1.3B served as an on-demand, authenticated video-generation API. n8n submits scene prompts and receives a 720p MP4 URL stored in Cloudflare R2.

## Architecture

- Modal H100 container; one container maximum, scaled down after 120 seconds idle.
- Modal Volume v2 caches the Wan2.1 1.3B and LongLive 1.3B checkpoints.
- LongLive interactive inference accepts sequential scene prompts.
- Native generation is 832×480 at 16 FPS. FFmpeg crops/upscales the final MP4 to 1280×720.
- R2 stores the MP4. The API returns a 24-hour signed URL unless R2_PUBLIC_BASE_URL is configured.
- request_id is the idempotency key. Repeating a completed request reuses the same R2 object.
- The API is synchronous. Set the n8n HTTP Request timeout to 3600 seconds.

## One-time Modal setup

Create a Modal Secret named **longlive-runtime** with these variables:

| Key | Value |
|---|---|
| R2_ACCOUNT_ID | Cloudflare account ID |
| R2_BUCKET_NAME | stickman-video-assets (existing bucket) |
| R2_ACCESS_KEY_ID | R2 S3 access key ID |
| R2_SECRET_ACCESS_KEY | R2 S3 secret access key |
| R2_PUBLIC_BASE_URL | Optional public/custom R2 domain; leave unset to use signed URLs |

Create an R2 S3 API token scoped to Object Read & Write for the stickman-video-assets bucket only. Do not grant account-wide admin permissions. Do not commit these values to GitHub.

## Deploy

The GitHub Actions workflow deploys this app using Modal's supported CLI. Add repository Actions secrets MODAL_TOKEN_ID and MODAL_TOKEN_SECRET.

Create two separate Modal Secrets: longlive-runtime contains only R2_ACCOUNT_ID, R2_BUCKET_NAME, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, and optional R2_PUBLIC_BASE_URL; longlive-api-auth contains only LONGLIVE_API_KEY (a random 32+ character API key). The API container receives only longlive-api-auth, while the GPU worker receives only longlive-runtime. Create a Modal API token at https://modal.com/settings/tokens, then add its Token ID and Token Secret as GitHub repository Actions secrets named MODAL_TOKEN_ID and MODAL_TOKEN_SECRET at https://github.com/victorikaraoha23/stickman-video-director/settings/secrets/actions.

The workflow first runs the model-download function on CPU to cache approximately 26 GB of weights in the persistent Volume, then deploys the GPU API.

For a local deployment:

    python -m pip install modal
    modal setup
    modal run modal/longlive_app.py::download_models
    modal deploy modal/longlive_app.py

The first model download is large and can take several minutes. It runs on CPU, not H100.

## API

POST /v1/generate

Headers: Content-Type: application/json and X-API-Key: your LONGLIVE_API_KEY.

Example JSON body:

    {
      "request_id": "9f9f86c2-96e5-4d67-83c0-2b0e1e49b45a",
      "duration_seconds": 60,
      "seed": 42,
      "prompts": [
        "A consistent hand-drawn line-art character in a warm beige studio, standing beside a chalkboard...",
        "The same character points at a simple diagram while the camera remains in the same visual language..."
      ]
    }

Constraints:
- Duration: 10–180 seconds. The service rounds frame count up to the nearest 3-frame model block and returns the actual duration.
- 1–24 sequential prompts; one prompt creates a continuous take.
- 16 FPS; scene switches are evenly spaced when multiple prompts are supplied.
- Output: H.264 MP4, 1280×720, yuv420p, fast-start enabled.
- LongLive does not generate audio. Add voiceover, music and captions downstream in n8n.

Response includes request_id, object_key, video_url, resolution and generation/upload duration.

GET /health returns readiness.

## Budget controls

The deployed class is H100, max one container, 120-second idle scale-down. No schedule keeps a GPU alive. The API is serial. The $1/day goal remains a measured target, not a guarantee: track full Modal billed duration (including cold model loading) and R2 storage/egress after the first 10-, 60- and 180-second tests. Do not switch to A100 until the H100 baseline is measured.

## Model source and license

- LongLive 1.0 code: NVIDIA, Apache-2.0.
- LongLive 1.3B weights: Efficient-Large-Model/LongLive-1.3B.
- Base model: Wan-AI/Wan2.1-T2V-1.3B.

Check each model card and license before monetized distribution.


## n8n

The n8n workflow Vikara LongLive Video Generation has two webhook entry points:

- POST /webhook/longlive/generate accepts a JSON body with prompts, duration_seconds and seed, then returns a queued job ID.
- GET /webhook/longlive/status?job_id=JOB_ID returns running, completed (including result.video_url), or failed.

After deployment, replace the Modal URL placeholder in both HTTP Request nodes with the deployed Modal API URL. Create an n8n Header Auth credential with header name X-API-Key and value equal to LONGLIVE_API_KEY, then assign it to both HTTP Request nodes. Create a second Header Auth credential for the two webhook triggers (for example, header name X-Webhook-Key and a separate random secret) and configure your caller to send it. Both webhook routes require authentication to prevent unauthorized GPU spend. Then activate the workflow. The result URL is a 24-hour signed R2 URL by default.

The n8n workflow is intentionally just the generation API bridge. Voiceover, subtitles, music, review, and publication stay in downstream n8n stages.
