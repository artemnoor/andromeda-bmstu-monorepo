"""Generate the original schematic campus model as a small glTF binary."""
import json
import struct
from pathlib import Path

corners = [
    (-.5, -.5, -.5), (.5, -.5, -.5), (.5, .5, -.5), (-.5, .5, -.5),
    (-.5, -.5, .5), (.5, -.5, .5), (.5, .5, .5), (-.5, .5, .5),
]
faces = [
    ((0, 3, 2, 1), (0, 0, -1)), ((4, 5, 6, 7), (0, 0, 1)),
    ((0, 4, 7, 3), (-1, 0, 0)), ((1, 2, 6, 5), (1, 0, 0)),
    ((3, 7, 6, 2), (0, 1, 0)), ((0, 1, 5, 4), (0, -1, 0)),
]
positions = b''.join(struct.pack('<3f', *corners[index]) for face, _ in faces for index in face)
normals = b''.join(struct.pack('<3f', *normal) * 4 for _, normal in faces)
indices = struct.pack('<36H', *(start + i for start in range(0, 24, 4) for i in (0, 1, 2, 0, 2, 3)))
binary = positions + normals + indices
palette = [[.64, .43, .82, 1], [.78, .60, .95, 1], [.17, .11, .23, 1], [.22, .23, .26, 1]]
parts = [
    (3, [0, -.07, 0], [5.8, .14, 2.6]),
    (0, [-1.55, .60, 0], [2, 1.2, 1.55]),
    (0, [1.55, .60, 0], [2, 1.2, 1.55]),
    (1, [0, .87, 0], [1.65, 1.74, 1.85]),
    (1, [0, 1.80, 0], [1.80, .14, 1.95]),
    (2, [0, .4, .94], [.4, .8, .06]),
]
for x in (-2.12, -1.45, 1.45, 2.12):
    parts.append((2, [x, .75, .79], [.28, .37, .05]))
document = {
    'asset': {'version': '2.0', 'generator': 'Andromeda coursework'},
    'scene': 0,
    'scenes': [{'nodes': list(range(len(parts)))}],
    'nodes': [{'mesh': mesh, 'translation': xyz, 'scale': scale} for mesh, xyz, scale in parts],
    'meshes': [{'primitives': [{'attributes': {'POSITION': 0, 'NORMAL': 1}, 'indices': 2, 'material': i}]} for i in range(len(palette))],
    'materials': [{'pbrMetallicRoughness': {'baseColorFactor': color, 'metallicFactor': 0}} for color in palette],
    'buffers': [{'byteLength': len(binary)}],
    'bufferViews': [
        {'buffer': 0, 'byteOffset': 0, 'byteLength': len(positions), 'target': 34962},
        {'buffer': 0, 'byteOffset': len(positions), 'byteLength': len(normals), 'target': 34962},
        {'buffer': 0, 'byteOffset': len(positions) + len(normals), 'byteLength': len(indices), 'target': 34963},
    ],
    'accessors': [
        {'bufferView': 0, 'componentType': 5126, 'count': 24, 'type': 'VEC3', 'min': [-.5] * 3, 'max': [.5] * 3},
        {'bufferView': 1, 'componentType': 5126, 'count': 24, 'type': 'VEC3'},
        {'bufferView': 2, 'componentType': 5123, 'count': 36, 'type': 'SCALAR'},
    ],
}
metadata = json.dumps(document, separators=(',', ':')).encode()
metadata += b' ' * (-len(metadata) % 4)
glb = struct.pack('<4sII', b'glTF', 2, 28 + len(metadata) + len(binary))
glb += struct.pack('<I4s', len(metadata), b'JSON') + metadata
glb += struct.pack('<I4s', len(binary), b'BIN\0') + binary
Path(__file__).with_name('web').joinpath('campus.glb').write_bytes(glb)
