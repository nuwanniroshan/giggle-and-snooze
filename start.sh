#!/usr/bin/env bash
# Start the episode studio at http://127.0.0.1:7001 (pass --port N or --books-dir PATH).
set -euo pipefail
cd "$(dirname "$0")"
exec uv --directory apps/studio run python -m video_pipeline.studio "$@"
