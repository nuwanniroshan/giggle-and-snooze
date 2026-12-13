"""MCP server for dramatized multi-character script generation (spec 034)."""

from __future__ import annotations

import argparse
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from video_pipeline.contract import load_disallowed_terms, load_voice_actors
from video_pipeline.dramatize import DramatizeTools
from video_pipeline.emotions import load_emotions
from video_pipeline.episode import load_book

SERVER_NAME = "kiddo"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m video_pipeline.dramatize_mcp")
    parser.add_argument("--book-json", type=Path, required=True)
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    return parser.parse_args(argv)


def build_tools(args: argparse.Namespace) -> DramatizeTools:
    book = load_book(args.book_json)
    voice_actors = load_voice_actors(args.config_dir / "voice_actors.json")
    terms_path = args.config_dir / "disallowed_terms.txt"
    terms = load_disallowed_terms(terms_path) if terms_path.is_file() else []
    emotions = load_emotions(args.config_dir)
    return DramatizeTools(book, voice_actors, args.out, terms, emotions.names)


def create_server(tools: DramatizeTools) -> MCPServer:
    server = MCPServer(SERVER_NAME)

    @server.tool()
    def save_dramatized_script(pages: list[dict]) -> dict:
        """Save the dramatized multi-character script:
        pages: [{page_number: int, lines: [{speaker: str, role: 'narration'|'dialogue',
        text: str, emotion: str, pause_after: float}]}].
        Returns {saved, errors}; fix every error and save again (max 3 saves)."""
        return tools.save_dramatized_script({"pages": pages})

    return server


def main(argv: list[str] | None = None) -> int:
    create_server(build_tools(parse_args(argv))).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
