# atlas

Search from https://lolroms.com

Live at https://carthageadev.github.io/atlas

## How it works
Program runs monthly (GitHub Actions cron, 1st of the month 03:00 UTC) and builds `data/roms.json.gz` + `data/meta.json`. Frontend loads the archive and searches in the browser. Download links are built from each rom's source path.

## Platforms indexed
Popular Nintendo, SEGA and Sony systems only, nothing newer than
Wii / PSP / PS2 / GameCube:

- Nintendo: Game & Watch, NES (Nintendo Entertainment System), SNES (Super Famicom), Virtual Boy, Game Boy, Game Boy Color, Game Boy Advance, Nintendo 64, GameCube, DS, Wii
- SEGA: SG-1000, Master System, Genesis (Mega Drive), Game Gear, Saturn, Dreamcast
- Sony: PlayStation, PlayStation 2, PlayStation Portable

The allowlist lives in `PLATFORMS` in `scraper/scraper.py`; the same names
and labels are mirrored in `site/src/lib/systems.ts`.

## Run locally
```powershell
pip install -r scraper/requirements.txt
python scraper/scraper.py            # rebuild data/ (add --dry-run to only check)
bun install
bun run dev                          # http://localhost:5173/atlas/
```

## Layout
```
scraper/  crawler (sometimes called scraper)
data/     roms.json.gz + meta.json
site/     frontend
```
