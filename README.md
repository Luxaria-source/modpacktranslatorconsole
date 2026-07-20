# Modpack Translator

Translates Minecraft modpacks between **Modrinth** (`.mrpack`) and **CurseForge**
(`manifest.json`-based export zip) formats.

## Why this isn't (and can't be) 100% automatic

A mod that exists on Modrinth doesn't always exist on CurseForge, and vice versa,
and sometimes the same mod has different maintainers/ports (Fabric vs Forge builds,
"Sodium" vs a Forge-side fork, etc). So this tool:

1. Tries to match each mod by exact file hash first (most reliable — it's finding
   the literal same file, not just a similarly-named mod).
2. Falls back to a name search if no exact hash match exists, but flags that
   result as **uncertain** so you can double-check it's really the right
   mod/version/loader before using the pack.
3. If nothing is found at all, the mod is listed as **unmatched** so you can
   decide whether to find a manual replacement or drop it.

You'll always get a `*.report.md` file alongside the output listing all three
categories — nothing is silently guessed or dropped without telling you.

## Setup

```bash
pip install -r requirements.txt
```

You need a free CurseForge API key (used for both directions, since CurseForge
lookups happen either way): get one at https://console.curseforge.com/

## Usage

Modrinth -> CurseForge:
```bash
python modpack_translator.py MyPack.mrpack --to curseforge \
    --cf-api-key YOUR_KEY -o MyPack-curseforge.zip
```

CurseForge -> Modrinth:
```bash
python modpack_translator.py MyPack-curseforge-export.zip --to modrinth \
    --cf-api-key YOUR_KEY -o MyPack.mrpack
```

(You can also set `CURSEFORGE_API_KEY` as an environment variable instead of
passing `--cf-api-key` every time.)

Optionally set `--user-agent "yourname/modpack-translator (your@email.com)"` —
Modrinth's API asks that requests identify who's making them.

## Output

- `MyPack-curseforge.zip` (or `.mrpack`) — import this directly into the target launcher.
- `MyPack-curseforge.report.md` — read this before importing. Check the
  "Uncertain matches" section especially, since those are name-guesses, not
  confirmed-identical files.

## Limitations to know about

- CurseForge now requires an API key for essentially all programmatic access,
  including just reading file metadata — this is a CurseForge platform
  requirement, not something this tool can work around.
- Mods with server-side/client-side only logic, or datapacks bundled as
  "overrides" with pack-specific config, are copied over as-is; only the mod
  *files themselves* go through the matching/translation process.
- Rate limits: for very large packs (200+ mods) you may hit API rate limits;
  the script will retry a few times on failures but doesn't currently do
  fancy backoff — rerun if it stalls.
