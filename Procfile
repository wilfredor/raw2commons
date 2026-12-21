converter: sh -c 'cd "$TOOL_DATA_DIR" && HOME="$TOOL_DATA_DIR" exec python -u converter.py'
check: sh -c 'ffmpeg -hide_banner -version | head -1; ffmpeg -hide_banner -encoders | grep -E "libsvtav1|libvpx-vp9|libaom-av1|libopus"; python -c "import rawpy, pyexiv2, tifffile, imagecodecs; print(\"python ok\", rawpy.__version__)"'
