#!/usr/bin/env python3
"""Run the Godot editor with a clean JSON-RPC stdout stream."""
import argparse
import os
import subprocess
import sys
import threading


PREFIX = b"@REDGD_RPC@ "
PIPE_BLOCK = 16 * 1024  # Must match the Godot stdio reader.


def _forward_input(child):
    try:
        while data := sys.stdin.buffer.readline(PIPE_BLOCK):
            # Godot's Unix binary read waits for a full block. Pad only after
            # an actual newline; never write a separator mid-request.
            if data.endswith(b"\n"):
                data = data.ljust(PIPE_BLOCK, b"\n")
            elif len(data) < PIPE_BLOCK:
                break  # EOF in an incomplete client request
            child.stdin.write(data)
            child.stdin.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        try:
            child.stdin.close()
            if child.poll() is None:
                child.terminate()
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--godot", default="godot", help="Godot executable")
    parser.add_argument("--path", required=True, help="Godot project directory")
    parser.add_argument("--rendered", action="store_true", help="keep a display for game screenshots")
    parser.add_argument("--renderer", choices=("gl_compatibility", "mobile", "forward_plus"))
    args = parser.parse_args()
    command = [args.godot, "--editor", "--path", args.path, "--single-window"]
    if not args.rendered:
        command.append("--headless")
    if args.renderer:
        command += ["--rendering-method", args.renderer]
    command += ["--", "--mcp-server", "--mcp-transport=stdio"]
    try:
        child = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env={**os.environ, "REDGD_STDIO_RELAY": "1"},
        )
    except OSError as exc:
        print(f"RedGD: {exc}", file=sys.stderr)
        return 1
    threading.Thread(target=_forward_input, args=(child,), daemon=True).start()
    try:
        for line in child.stdout:
            if line.startswith(PREFIX):
                sys.stdout.buffer.write(line[len(PREFIX):])
                sys.stdout.buffer.flush()
            else:
                sys.stderr.buffer.write(line)
                sys.stderr.buffer.flush()
        return child.wait()
    except (BrokenPipeError, KeyboardInterrupt):
        return 1
    finally:
        child.stdout.close()
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    raise SystemExit(main())
