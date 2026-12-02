"""MCP server for the Facebook teaser post text (spec 031, FR-2/FR-3): one save tool.

Run: uv run python -m video_pipeline.facebook_mcp --book-json PATH --out PATH
[--youtube-url URL] [--root PATH]
The book, YouTube URL (for length checking) and output path come from the command line, never
from the model.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from video_pipeline.contract import load_disallowed_terms
from video_pipeline.episode_tools import write_atomic
from video_pipeline.facebook import (
    PLACEHOLDER_YOUTUBE_URL,
    FacebookSettings,
    load_settings,
    normalize_hashtag,
    text_problems,
)
from video_pipeline.library import PROJECT_ROOT

SERVER_NAME = "kiddo"
MAX_SAVES = 3


@dataclass
class FacebookTools:
    """The one save tool. Book, YouTube URL and output path are fixed by the server's command
    line; the model sends message, hashtags and story page numbers."""

    book: dict
    youtube_url: str
    settings: FacebookSettings
    terms: list[str]
    out: Path
    saves: int = 0

    def save_facebook_text(self, message: str, hashtags: list[str], pages: list[int]) -> dict:
        self.saves += 1
        if self.saves > MAX_SAVES:
            return {"saved": False, "errors": [f"save limit reached ({MAX_SAVES} saves); stop"]}
        cleaned_tags = [
            normalize_hashtag(t) if isinstance(t, str) else t
            for t in (hashtags if isinstance(hashtags, list) else [])
        ]
        text = {
            "message": message,
            "hashtags": cleaned_tags,
            "pages": pages,
            "written_by": "codex",
            "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        errors = text_problems(text, self.book, self.settings, self.terms, self.youtube_url)
        if errors:
            return {"saved": False, "errors": errors}
        write_atomic(self.out, text)
        return {"saved": True, "errors": []}


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m video_pipeline.facebook_mcp")
    parser.add_argument("--book-json", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--youtube-url", default=PLACEHOLDER_YOUTUBE_URL)
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    return parser.parse_args(argv)


def build_tools(args: argparse.Namespace) -> FacebookTools:
    config = Path(args.root) / "config"
    settings = load_settings(config)
    book = json.loads(Path(args.book_json).read_text(encoding="utf-8"))
    return FacebookTools(
        book=book,
        youtube_url=str(args.youtube_url),
        settings=settings,
        terms=load_disallowed_terms(config / "disallowed_terms.txt"),
        out=args.out,
    )


def create_server(tools: FacebookTools) -> MCPServer:
    server = MCPServer(SERVER_NAME)

    @server.tool()
    def save_facebook_text(message: str, hashtags: list[str], pages: list[int]) -> dict:
        """Save the Facebook teaser message (no links: the pipeline adds the YouTube and site
        links), hashtags, and story page numbers for this book. Returns {saved, errors}; fix
        every error and save again. At most 3 saves."""
        return tools.save_facebook_text(message, hashtags, pages)

    return server


def main(argv: list[str] | None = None) -> int:
    create_server(build_tools(parse_args(argv))).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
