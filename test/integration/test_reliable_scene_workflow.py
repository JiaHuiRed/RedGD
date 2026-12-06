"""Strict stdio, scene persistence and optional rendered play workflow (Godot 4.7)."""
import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time


ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "addons/godot_mcp"
SCENE = '''[gd_scene format=3]

[node name="Workflow" type="Node2D"]

[node name="Actor" type="Node2D" parent="."]

[node name="Spawn" type="Marker2D" parent="."]
position = Vector2(120, 80)
'''
SCRIPT = '''extends Node2D
func _physics_process(_delta: float) -> void:
	if Input.is_action_pressed("ui_right"):
		$Actor.position.x += 1
	queue_redraw()

func _draw() -> void:
	draw_circle($Actor.position, 12.0, Color.CORAL)
'''


class Client:
    def __init__(self, project, godot, rendered, stderr):
        argv = [
            sys.executable, str(PLUGIN / "redgd_stdio.py"),
            "--godot", godot, "--path", str(project),
        ] + (["--rendered", "--renderer", "gl_compatibility"] if rendered else [])
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)
        self.messages = queue.Queue()
        self.next_id = 1
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.proc.stdout:
            try:
                payload = json.loads(line)
                assert isinstance(payload, dict) and payload.get("jsonrpc") == "2.0", line[:200]
                self.messages.put(payload)
            except (ValueError, AssertionError) as exc:
                self.messages.put(RuntimeError(f"Non-protocol stdout: {line[:200]!r}: {exc}"))

    def send(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def packet(self, method, params=None):
        rid = self.next_id
        self.next_id += 1
        data = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        return rid, (json.dumps(data, ensure_ascii=False) + "\n").encode()

    def receive(self, rid, timeout=25):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                value = self.messages.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                break
            if isinstance(value, Exception):
                raise value
            if value.get("id") == rid and "id" in value:
                return value
        raise TimeoutError(f"No response for request {rid}, exit={self.proc.poll()}")

    def rpc(self, method, params=None):
        rid, packet = self.packet(method, params)
        self.send(packet)
        response = self.receive(rid)
        assert "result" in response, response
        return response["result"]

    def tool(self, name, args=None, success=True):
        res = self.rpc("tools/call", {"name": name, "arguments": args or {}})
        raw = res.get("structuredContent") or json.loads(res["content"][0]["text"])
        if success:
            assert not res.get("isError") and not raw.get("error"), (name, raw)
        return raw

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=5)
            raise AssertionError("Relay did not stop when its client closed stdin")
        finally:
            self.reader.join(timeout=2)
            self.proc.stdout.close()


def create(name, parent="/root", kind="Node3D"):
    return dict(type="create", parent_path=parent, node_type=kind, node_name=name)


def run(project, godot, rendered):
    (project / "Workflow.tscn").write_text(SCENE, encoding="utf-8")
    (project / "workflow.gd").write_text(SCRIPT, encoding="utf-8")
    (project / "project.godot").write_text(
        '[application]\nconfig/name="RedGD Workflow Test"\nrun/main_scene="res://Workflow.tscn"\n'
        '[display]\nwindow/size/viewport_width=640\nwindow/size/viewport_height=360\n'
        '[editor_plugins]\nenabled=PackedStringArray("res://addons/godot_mcp/plugin.cfg")\n'
        '[rendering]\nrenderer/rendering_method="gl_compatibility"\n', encoding="utf-8",
    )
    shutil.copytree(PLUGIN, project / "addons/godot_mcp")
    with (project / "godot.stderr").open("wb") as stderr:
        c = Client(project, godot, rendered, stderr)
        try:
            c.rpc("initialize", dict(protocolVersion="2025-03-26", capabilities={}, clientInfo={"name":"redgd-integration","version":"1"}))
            c.send(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            assert c.rpc("tools/list")["tools"]
            # Split an actual Chinese codepoint across reads; send the rest of a 24 KiB line with a second request.
            script_body = "extends Node\n# " + "葫" * 8200 + "\n"
            rid, line = c.packet("tools/call", {"name": "create_script", "arguments": {
                "script_path": "res://unicode_probe.gd", "content": script_body,
            }})
            second, tail = c.packet("tools/list")
            offset = line.index("葫".encode()) + 1
            c.send(line[:offset])
            time.sleep(.06)
            c.send(line[offset:] + tail)
            assert "result" in c.receive(rid)
            assert "result" in c.receive(second)
            assert (project / "unicode_probe.gd").read_text(encoding="utf-8") == script_body
            c.send(b"not JSON\r\n")
            assert c.receive(None)["error"]["code"] == -32700
            c.send(b"[]\n")
            assert c.receive(None)["error"]["code"] == -32600
            c.send(b"x" * (4 * 1024 * 1024 + 32) + b"\n")
            assert c.receive(None)["error"]["code"] == -32600
            assert c.rpc("tools/list")["tools"]
            print("PASS strict stdout, 24 KiB split UTF-8, pipelining, malformed and oversize recovery", flush=True)
            c.tool("enable_tools", {"tools": ["batch_scene_node_edits", "close_scene_tab", "install_runtime_probe", "play_and_verify"]})
            c.tool("open_scene", {"scene_path": "res://Workflow.tscn", "allow_ui_focus": True})
            invalid = c.tool("batch_scene_node_edits", {"operations": [create("LeavesNoPartialEdit"), create("Bad", "/root/Missing")]}, success=False)
            assert invalid.get("error"), invalid
            ops = [
                create("Landmarks", kind="Node2D"),
                create("Gate", "/root/Workflow/Landmarks", "Marker2D"),
                {"type":"rename", "node_path":"Landmarks/Gate", "new_name":"WestGate"},
                create("Harbor", kind="Node2D"),
                {"type":"move", "node_path":"Landmarks/WestGate", "new_parent_path":"Harbor"},
            ]
            out = c.tool("batch_scene_node_edits", {"operations": ops})
            assert out["operation_count"] == 5 and out["operations"][-1]["node_path"].endswith("Harbor/WestGate"), out
            def step_history(action):
                assert action in ("undo", "redo")
                report = c.tool("execute_editor_script", {"code":
                    "var manager = EditorInterface.get_editor_undo_redo()\n"
                    "var history = manager.get_history_undo_redo(manager.get_object_history_id(edited_scene))\n"
                    f"_custom_print(history.{action}())"
                })
                assert report.get("success"), report

            step_history("undo")
            absent = c.tool("list_nodes", {"limit": 40})["nodes"]
            assert not any(path.endswith(("/Landmarks", "/Harbor", "/WestGate")) for path in absent), absent
            step_history("redo")
            assert any(path.endswith("/Harbor/WestGate") for path in c.tool("list_nodes", {"limit": 40})["nodes"])
            c.tool("batch_scene_node_edits", {"operations": [{"type": "delete", "node_path": "Harbor"}]})
            step_history("undo")
            attach = c.tool("attach_script", {"node_path": "/root", "script_path": "res://workflow.gd"})
            assert attach["status"] == "success", attach
            incompatible = c.tool("attach_script", {"node_path": "/root/NoSuchNode", "script_path": "res://workflow.gd"}, success=False)
            assert incompatible.get("error"), incompatible
            c.tool("save_scene")
            scene = (project / "Workflow.tscn").read_text(encoding="utf-8")
            assert "LeavesNoPartialEdit" not in scene and 'name="WestGate" type="Marker2D" parent="Harbor"' in scene, scene
            assert 'path="res://workflow.gd"' in scene and "script = ExtResource(" in scene, scene
            c.tool("close_scene_tab", {"allow_ui_focus": True})
            c.tool("open_scene", {"scene_path": "res://Workflow.tscn", "allow_ui_focus": True})
            reopened = c.tool("list_nodes", {"limit": 40})
            assert any(path.endswith("Harbor/WestGate") for path in reopened["nodes"]), reopened
            print("PASS ordered atomic scene edits, one-step undo/redo, delete undo, root script attachment, save and reopen", flush=True)
            if rendered:
                c.tool("install_runtime_probe")
                result = c.tool("play_and_verify", {
                    "launch": {"scene_path": "res://Workflow.tscn", "allow_window": True},
                    "spawn": {"actor_path": "/root/Workflow/Actor", "marker_path": "/root/Workflow/Spawn"},
                    "deterministic": True,
                    "steps": [{"action":"ui_right","pressed":True,"wait_frames":12},
                              {"action":"ui_right","pressed":False,"screenshot":True,"wait_frames":2}],
                    "assertions": [
                        {"expression":"7", "expected":"7.0"},
                        {"node_path":"/root/Workflow/Actor","expression":"position.x","expected":"120","operator":"gt"},
                    ],
                    "screenshot_dir": "res://evidence", "screenshot_format": "png",
                }, success=False)
                assert result.get("passed") and result["assertions_passed"] == 2, result
                assert result["launch"]["probe_ready"] and result["stop"]["status"] == "success", result
                shot = project / result["screenshots"][0]["save_path"].removeprefix("res://")
                assert shot.read_bytes().startswith(b"\x89PNG\r\n\x1a\n") and shot.stat().st_size > 100, shot
                failed = c.tool("play_and_verify", {
                    "launch": {"scene_path": "res://Workflow.tscn", "allow_window": True},
                    "spawn": {"actor_path": "/root/Workflow/Actor", "marker_path": "/root/Workflow/DoesNotExist"},
                    "timeout_ms": 900,
                }, success=False)
                assert not failed.get("passed") and failed.get("phase") == "spawn", failed
                assert failed["stop"]["status"] == "success", failed
                print("PASS standalone launch, marker spawn, movement, numeric assertion, PNG, and cleanup on success/error", flush=True)
                if os.environ.get("REDGD_TEST_SCREENSHOT"):
                    shutil.copyfile(shot, os.environ["REDGD_TEST_SCREENSHOT"])
        finally:
            c.close()
    errors = (project / "godot.stderr").read_text(encoding="utf-8", errors="replace")
    assert "SCRIPT ERROR:" not in errors, errors[-6000:]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--godot", default="godot")
    parser.add_argument("--rendered", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="redgd-flow-") as temp:
        project = Path(temp)
        try:
            run(project, args.godot, args.rendered)
        except Exception:
            log = project / "godot.stderr"
            if log.exists():
                print(log.read_text(encoding="utf-8", errors="replace")[-8000:], file=sys.stderr)
            raise


if __name__ == "__main__":
    main()
