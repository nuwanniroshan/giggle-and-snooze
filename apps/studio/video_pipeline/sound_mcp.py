"""MCP server for per-book sound direction (spec 034): one validating `save_sound_direction` tool.

Run:
    uv run python -m video_pipeline.sound_mcp --script PATH --builtin-library DIR --out PATH
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from video_pipeline.contract import load_disallowed_terms
from video_pipeline.sound_direction import SoundDirectionTools, load_sound_direction_config
from video_pipeline.sound_library import load_combined_library

SERVER_NAME = "kiddo"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m video_pipeline.sound_mcp")
    parser.add_argument("--script", type=Path, required=True)
    parser.add_argument("--builtin-library", type=Path, required=True)
    parser.add_argument("--user-library", type=Path, default=None)
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    return parser.parse_args(argv)


def build_tools(args: argparse.Namespace) -> SoundDirectionTools:
    script = json.loads(args.script.read_text(encoding="utf-8"))
    library = load_combined_library(args.builtin_library, args.user_library)
    cfg = load_sound_direction_config(args.config_dir)
    terms_path = args.config_dir / "disallowed_terms.txt"
    terms = load_disallowed_terms(terms_path) if terms_path.is_file() else []
    return SoundDirectionTools(script, library, args.out, cfg, terms)


def create_server(tools: SoundDirectionTools) -> MCPServer:
    server = MCPServer(SERVER_NAME)

    @server.tool()
    def save_sound_direction(plan: dict) -> dict:
        """Save the episode's sound direction plan:
        {version: 1, rationale: str, intro: {music, ambience, sfx_cues},
         pages: {"1": {music, ambience, sfx_cues}, ...}, outro: {music, ambience, sfx_cues},
         generate_sounds: [{name, kind, title, prompt, moods, tags, energy, seconds}]}.
        Reuse existing library sounds first; only list genuinely missing sounds in generate_sounds.
        Returns {saved, errors}; fix every error and save again (max 3 saves)."""
        return tools.save_sound_direction(plan)

    return server


def main(argv: list[str] | None = None) -> int:
    create_server(build_tools(parse_args(argv))).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
