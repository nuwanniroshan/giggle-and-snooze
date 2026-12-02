@echo off
rem Start the episode studio at http://127.0.0.1:7001 (pass --port N or --books-dir PATH).
setlocal
pushd "%~dp0" || exit /b 1
uv --directory apps/studio run python -m video_pipeline.studio %*
set "studio_exit_code=%errorlevel%"
popd
exit /b %studio_exit_code%
