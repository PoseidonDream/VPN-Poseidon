"""The map's data at the end of FreeVPN.pyw: the shapes, a dot for each country and the
flags can all be read, and the map can be drawn. No window needed.
Usage: python -I tests/test_map.py FreeVPN.pyw"""
import csv, importlib.machinery, os, struct, sys, tempfile, zlib
HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["HOME"] = os.environ["APPDATA"] = tempfile.mkdtemp()
mod = importlib.machinery.SourceFileLoader("freevpn", sys.argv[1]).load_module()
results = []
def check(name, cond, extra=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name, extra, flush=True)

layers = mod.read_shapes(mod.stored_bytes(mod.WORLD_SHAPES))
check("the shapes have their four layers", len(layers) == 4 and all(layers), [len(l) for l in layers])

spots, flags = mod.country_spots(), mod.read_flags()
check("every country has a dot and a flag", len(spots) > 200 and set(spots) <= set(flags),
      sorted(set(spots) - set(flags)))
# Longitude 0 is at x = 592 and one degree is 3.09 wide; the equator is at y = 381.
def near(code, x, y):
    return abs(spots[code][0] - x) < 25 and abs(spots[code][1] - y) < 25
check("dots are where the countries are",
      near("GB", 584, 214) and near("JP", 1018, 284) and near("AU", 1008, 463) and near("BR", 428, 425),
      {c: spots[c] for c in ("GB", "JP", "AU", "BR")})
with open(os.path.join(HERE, "fixtures", "servers.csv"), encoding="utf-8") as f:
    codes = {row[6] for row in csv.reader(f) if len(row) > 10 and len(row[6]) == 2}
check("countries in the server list are known", codes and codes <= set(spots), sorted(codes))
check("a flag has 8 colors and a color for each pixel",
      all(len(c) == mod.FLAG_COLORS and len(p) == mod.FLAG_W * mod.FLAG_H and max(p) < mod.FLAG_COLORS
          for c, p in flags.values()))
rgba = mod.flag_rgba(flags["JP"], 26, 20, 2)
middle = (10 * 26 + 13) * 4
check("Japan's flag: a red disc on white, rounded corners",
      len(rgba) == 26 * 20 * 4 and rgba[middle] > 150 > rgba[middle + 1]
      and min(rgba[4 * 40:4 * 40 + 3]) > 200 and rgba[3] < 128, tuple(rgba[middle:middle + 4]))

def pixels(png, width, height):
    """The colors in a PNG picture made by png_encode (3 bytes a pixel, no filters)."""
    data, at = b"", 8
    while at < len(png):
        size, kind = struct.unpack(">I4s", png[at:at + 8])
        if kind == b"IDAT":
            data += png[at + 8:at + 8 + size]
        at += size + 12
    raw = zlib.decompress(data)
    return [raw[y * (width * 3 + 1) + 1:(y + 1) * (width * 3 + 1)] for y in range(height)]
for name, c in mod.THEMES.items():
    W, H = mod.MAP_W, mod.MAP_H
    _, left, top = mod.map_view(W, H)          # drawn at its own size: only shifted
    rows = pixels(mod.draw_world(W, H, c), W, H)
    def color(x, y):
        x, y = round(x + left), round(y + top)
        return "#%02x%02x%02x" % tuple(rows[y][x * 3:x * 3 + 3])
    land = [color(*spots[code]) for code in ("AU", "BR", "DZ", "RU")]
    check(f"the {name} map: land is land and sea is sea",
          land.count(c["land"]) >= 3 and color(480, 330) == c["sea"], (land, color(480, 330)))
print("\n%d/%d passed" % (sum(results), len(results))); sys.exit(0 if all(results) else 1)
