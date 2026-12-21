"""Load captured Moda Watch Club posts into the US Moda database.

  python3 tools/moda/load.py --cutoff   # epoch seconds to scroll back to
  python3 tools/moda/load.py            # load every capture not loaded yet

Each capture in exports/usmoda/fb_raw/moda_*.json becomes
exports/usmoda/fb_<name>_export.txt and goes through src/refresh.py.
Posts captured twice are dropped by the database's unique key.
"""
import datetime, json, pathlib, sqlite3, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
RAW = ROOT / "exports" / "usmoda" / "fb_raw"
EXPORTS = ROOT / "exports" / "usmoda"
DB = ROOT / "data" / "watches_usmoda.db"
OVERLAP_H = 2  # scroll a little past the newest post we already have


def cutoff() -> int:
    newest = sqlite3.connect(DB).execute("select max(posted_at) from listings").fetchone()[0]
    if not newest:
        return int(datetime.datetime.now().timestamp()) - 86400
    return int(datetime.datetime.fromisoformat(newest).timestamp()) - OVERLAP_H * 3600


def to_export(raw: pathlib.Path) -> pathlib.Path:
    out = EXPORTS / f"fb_{raw.stem.removeprefix('moda_')}_export.txt"
    posts = json.loads(raw.read_text())
    with out.open("w") as f:
        for _pid, t, author, text in posts:
            dt = datetime.datetime.fromtimestamp(t)
            body = "\n".join((" " + l if l.startswith("[") else l) for l in text.replace("\r", "").split("\n"))
            f.write(f"[{dt:%d/%m/%Y %H:%M:%S}] {author.replace(':', ' ')}: {body}\n")
    return out


def main() -> None:
    if "--cutoff" in sys.argv:
        c = cutoff()
        print(c, datetime.datetime.fromtimestamp(c).isoformat())
        return
    before = sqlite3.connect(DB).execute("select count(*) from listings").fetchone()[0]
    new = [r for r in sorted(RAW.glob("moda_*.json"))
           if not (EXPORTS / f"fb_{r.stem.removeprefix('moda_')}_export.txt").exists()]
    if not new:
        print("nothing new to load"); return
    files = [str(to_export(r)) for r in new]
    subprocess.run([sys.executable, str(ROOT / "src" / "refresh.py"), "--market", "usmoda", *files],
                   cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
    con = sqlite3.connect(DB)
    after, newest = con.execute("select count(*), max(posted_at) from listings").fetchone()
    print(f"loaded {len(files)} capture(s): {after - before} new listings, {after} in total, newest {newest}")


main()
