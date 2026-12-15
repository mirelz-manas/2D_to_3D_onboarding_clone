"""
Add M__OcclusionMarker and M__AttachPlaneMarker to a generated (Meshy) GLB.

    python add_markers.py rings|earrings INPUT.glb OUTPUT.glb

The marker geometry comes, unchanged, from generate_markers_rings.py and
generate_markers_earrings.py (their generate_markers() functions). Only the
writing differs: those scripts re-export the whole scene through trimesh, which
re-encodes the PBR texture maps (Meshy's ~1.5 MB JPEG maps came out at
~0.2 MB). Here the markers are appended to the input GLB instead, so its mesh,
materials and textures stay byte-for-byte as generated.

The output follows the scripts' hierarchy convention: one top-level node named
"ring" / "earring" holding the original geometry and both markers, each marker
with its pivot at its own surface centre of mass. For rings, the scripts'
standard-pose rotation (hole axis +Y, head toward +Z) is applied as that root
node's transform.

Prints a one-line JSON report on stdout; exits non-zero on failure.
"""
import json
import struct
import sys
from pathlib import Path

import numpy as np
import trimesh

import generate_markers_earrings as earrings_gen
import generate_markers_rings as rings_gen

ROOT_NAME = {"rings": "ring", "earrings": "earring"}
GLB_MAGIC, CHUNK_JSON, CHUNK_BIN = 0x46546C67, 0x4E4F534A, 0x004E4942


def compute(category: str, scene: trimesh.Scene):
    """(occlusion mesh, attach mesh, root 4x4 transform, report) in the input's world frame."""
    W = np.eye(4)
    if category == "rings":
        occ, attach, info = rings_gen.generate_markers(scene)
        R = info["orient"]
        if not np.allclose(R, np.eye(3), atol=1e-9):
            pivot = info["centroid"]
            W[:3, :3] = R
            W[:3, 3] = pivot - R @ pivot
        warnings = []
        if rings_gen.is_unreliable(info):
            warnings.append("doesn't look ring-shaped (no clear thin axis or no real hole); markers may be off")
        turn = float(np.degrees(np.arccos(np.clip((np.trace(R) - 1) / 2, -1.0, 1.0))))
        report = dict(front_feature=info["front_feature"], rotated_deg=round(turn, 1),
                      ring_confidence=round(float(info["ring_confidence"]), 3),
                      hole_size_ratio=round(float(info["hole_size_ratio"]), 3))
    elif category == "earrings":
        occ, attach, info = earrings_gen.generate_markers(scene)
        warnings = list(info.get("reasons") or [])
        if info.get("fallback"):
            warnings.insert(0, "no earring post found; used a conservative fallback box")
        report = dict(post_radius=float(info["r"]), fallback=bool(info.get("fallback")))
    else:
        raise ValueError(f"no marker generator for category {category!r}")
    report["warnings"] = warnings
    return occ, attach, W, report


def read_glb(path: Path):
    data = path.read_bytes()
    magic, version, _ = struct.unpack_from("<III", data, 0)
    if magic != GLB_MAGIC or version != 2:
        raise ValueError("not a glTF 2.0 binary")
    off, gltf, binary = 12, None, bytearray()
    while off < len(data):
        length, kind = struct.unpack_from("<II", data, off)
        chunk = data[off + 8: off + 8 + length]
        if kind == CHUNK_JSON:
            gltf = json.loads(chunk)
        elif kind == CHUNK_BIN:
            binary = bytearray(chunk)
        off += 8 + length
    if gltf is None:
        raise ValueError("GLB has no JSON chunk")
    return gltf, binary


def write_glb(path: Path, gltf: dict, binary: bytearray):
    js = json.dumps(gltf, separators=(",", ":")).encode()
    js += b" " * (-len(js) % 4)
    binary += b"\0" * (-len(binary) % 4)
    total = 12 + 8 + len(js) + 8 + len(binary)
    with open(path, "wb") as f:
        f.write(struct.pack("<III", GLB_MAGIC, 2, total))
        f.write(struct.pack("<II", len(js), CHUNK_JSON) + js)
        f.write(struct.pack("<II", len(binary), CHUNK_BIN) + bytes(binary))


def splice(src: Path, dst: Path, root_name: str, W: np.ndarray, markers):
    gltf, binary = read_glb(src)
    buffers = gltf.setdefault("buffers", [])
    if len(buffers) > 1 or (buffers and "uri" in buffers[0]):
        raise ValueError("expected a single embedded GLB buffer")
    if not buffers:
        buffers.append({"byteLength": 0})
    for key in ("bufferViews", "accessors", "meshes", "nodes"):
        gltf.setdefault(key, [])

    def view(raw: bytes, target: int) -> int:
        binary.extend(b"\0" * (-len(binary) % 4))
        gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(binary), "byteLength": len(raw), "target": target})
        binary.extend(raw)
        return len(gltf["bufferViews"]) - 1

    marker_nodes = []
    for name, mesh in markers:
        # pivot at the marker's own surface centre of mass, as in both scripts
        center = np.average(mesh.triangles_center, weights=mesh.area_faces, axis=0)
        pos = (np.asarray(mesh.vertices) - center).astype(np.float32)
        idx = np.asarray(mesh.faces, dtype=np.uint32).ravel()
        gltf["accessors"].append({"bufferView": view(pos.tobytes(), 34962), "componentType": 5126,
                                  "count": len(pos), "type": "VEC3",
                                  "min": pos.min(axis=0).tolist(), "max": pos.max(axis=0).tolist()})
        gltf["accessors"].append({"bufferView": view(idx.tobytes(), 34963), "componentType": 5125,
                                  "count": len(idx), "type": "SCALAR"})
        n = len(gltf["accessors"])
        gltf["meshes"].append({"name": name + "_geom",
                               "primitives": [{"attributes": {"POSITION": n - 2}, "indices": n - 1, "mode": 4}]})
        gltf["nodes"].append({"name": name, "mesh": len(gltf["meshes"]) - 1, "translation": center.tolist()})
        marker_nodes.append(len(gltf["nodes"]) - 1)

    scene_i = gltf.get("scene", 0)
    scene = gltf["scenes"][scene_i]
    root = {"name": root_name, "children": list(scene.get("nodes", [])) + marker_nodes}
    if not np.allclose(W, np.eye(4), atol=1e-12):
        root["matrix"] = W.T.ravel().tolist()  # glTF matrices are column-major
    gltf["nodes"].append(root)
    scene["nodes"] = [len(gltf["nodes"]) - 1]
    buffers[0]["byteLength"] = len(binary) + (-len(binary) % 4)
    write_glb(dst, gltf, binary)


def main():
    if len(sys.argv) != 4:
        print("usage: add_markers.py rings|earrings INPUT.glb OUTPUT.glb", file=sys.stderr)
        sys.exit(2)
    category, src, dst = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    if category not in ROOT_NAME:
        print(f"no marker generator for category {category!r}", file=sys.stderr)
        sys.exit(2)
    scene = trimesh.load(src, process=False, force="scene")
    occ, attach, W, report = compute(category, scene)
    splice(src, dst, ROOT_NAME[category], W,
           [("M__OcclusionMarker", occ), ("M__AttachPlaneMarker", attach)])
    print(json.dumps(report))


if __name__ == "__main__":
    main()
