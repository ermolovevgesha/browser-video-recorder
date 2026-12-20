from __future__ import annotations

import math
import mimetypes
from pathlib import Path
from urllib.parse import urlparse

from flask import Blueprint, jsonify, render_template, request

from storage.companies import get_watch_target_by_token, record_video_opened

MIN_WATCH_SECONDS = 5
MAX_WATCH_SECONDS = 86400
DEMO_SHOP_URL = "https://demo.magento.qaddress.com"

VIDEO_MIME_TYPES = {
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
}

watch_bp = Blueprint("watch", __name__)


def _guess_mime_type(video_url: str) -> str:
    path = urlparse(video_url).path
    ext = Path(path).suffix.lower()
    if ext in VIDEO_MIME_TYPES:
        return VIDEO_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "video/mp4"


@watch_bp.route("/watch", methods=["GET"])
def watch_video():
    token = request.args.get("id", "").strip()
    if not token:
        return jsonify({"error": "Missing 'id' parameter"}), 400

    target = get_watch_target_by_token(token)
    if not target:
        return jsonify({"error": "link invalid or unknown"}), 404

    video_url = target["video_url"]
    return (
        render_template(
            "watch.html",
            company_name=target["company_name"],
            video_url=video_url,
            mime_type=_guess_mime_type(video_url),
            token=token,
            demo_shop_url=DEMO_SHOP_URL,
        ),
        200,
    )


@watch_bp.route("/watch_progress", methods=["POST"])
def watch_progress():
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    token = payload.get("token")
    if not isinstance(token, str) or not token.strip():
        return jsonify({"error": "Missing 'token'"}), 400
    token = token.strip()

    raw_seconds = payload.get("seconds")
    if isinstance(raw_seconds, bool) or not isinstance(raw_seconds, (int, float)):
        return jsonify({"error": "Invalid 'seconds'"}), 400

    seconds = float(raw_seconds)
    if not math.isfinite(seconds) or seconds < 0:
        return jsonify({"error": "Invalid 'seconds'"}), 400

    seconds = min(seconds, float(MAX_WATCH_SECONDS))
    if seconds <= MIN_WATCH_SECONDS:
        return jsonify({"recorded": False}), 200

    stored_seconds = max(MIN_WATCH_SECONDS + 1, round(seconds))
    updated = record_video_opened(token, stored_seconds)
    if not updated:
        return jsonify({"error": "link invalid or unknown"}), 404

    return jsonify({"recorded": True, "seconds": stored_seconds}), 200
