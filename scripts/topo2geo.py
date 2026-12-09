"""Decode us-atlas TopoJSON -> GeoJSON (lower 48 + DC), stdlib only."""
import json, sys
src, dst = sys.argv[1], sys.argv[2]
t = json.load(open(src))
sx, sy = t["transform"]["scale"]; tx, ty = t["transform"]["translate"]
arcs = []
for a in t["arcs"]:
    x = y = 0; pts = []
    for dx, dy in a:
        x += dx; y += dy
        pts.append([round(x * sx + tx, 4), round(y * sy + ty, 4)])
    arcs.append(pts)
def ring(idx):
    out = []
    for i in idx:
        seg = arcs[i] if i >= 0 else arcs[~i][::-1]
        out.extend(seg if not out else seg[1:])
    return out
EXCL = {"02", "15", "60", "66", "69", "72", "78"}  # AK, HI, territories
feats = []
for g in t["objects"]["states"]["geometries"]:
    if g["id"] in EXCL: continue
    polys = g["arcs"] if g["type"] == "MultiPolygon" else [g["arcs"]]
    coords = [[ring(r) for r in p] for p in polys]
    feats.append({"type": "Feature", "properties": {"fips": g["id"], "name": g["properties"]["name"]},
                  "geometry": {"type": "MultiPolygon", "coordinates": coords}})
json.dump({"type": "FeatureCollection", "features": feats}, open(dst, "w"), separators=(",", ":"))
print(len(feats), "states")
