# AGENTS.md

Guide for AI coding agents working on PyLy. Terse by design. Human docs: `README.md`.

## What PyLy is

Offline-first Python CLI for a music library. Writes `.lrc` lyrics (downloaded synced lyrics first, Whisper transcription as fallback), fixes audio tags from `album.nfo`, fills `album.nfo` from MusicBrainz, embeds cover art.

## Repo map

| Path | Role |
|---|---|
| `pyly/options.py` | Contract: `FLAGS` (every flag: name, letter, value, default, help), `RunOptions`, `ACTION_ORDER`. Single source for CLI, settings file, docs. |
| `pyly/cli.py` | Build argparse from `FLAGS`, merge settings, dispatch actions. |
| `pyly/settings.py` | Settings file (`~/.pyly/pyly.ini` / `$PYLY_CONFIG`), `build_options()`, `get_key()`. |
| `pyly/run_lyrics.py` | `run_lyrics(opts)`: make / get / refresh / upgrade lyrics. |
| `pyly/run_tags.py` | `run_get_info`, `run_fix_tags`, `run_cover`, `run_check_tags`. |
| `pyly/pipeline.py` | Per-file pipeline: fetch, Whisper, align, write `.lrc`. |
| `pyly/lyrics_fetch.py` | Lyric sources, MusicBrainz client (rate limit + 503 retry), Musixmatch. |
| `pyly/cover_art.py` | Cover sources, `ArtResolver(prefer="local"/"online")`, ffmpeg embedding. |
| `pyly/file_metadata.py` | Tag and `.nfo` read/write, comparison, fuzzy matching. |
| `pyly/template_tokens.py` | Path/layout guessing (`Artist/Album/Track` default). |
| `pyly/acoustid.py` | `--fingerprints`: `fpcalc` fingerprint, AcoustID lookup (POST, key in body, 3 req/s), per-file cache, sound flags. |
| `pyly/inputs.py` | Collect audio / `.lrc` files from paths. |
| `pyly/whisper_offline.py` | Whisper subprocess (`.srt`, or word timings for `--align`); `--whisper-python` selects interpreter; `--limit-cpu`/`--limit-gpu`. |
| `pyly/align.py` | `--align`: parse/format `.lrc`, word matching, re-timing. |
| `tests/` | stdlib `unittest` suite. |
| `pyly.bat`, `pyly.sh` | Launchers; put repo first on `PYTHONPATH`. |
| `ff/` | Bundled ffmpeg/ffprobe. |

## Rules

- Standard library only (`dependencies = []`). Python 3.10+. 3-space indent.
- Plain-English comments in every file: module docstring, function/class docstrings, why-comments. Reader may know little Python.
- New or changed flags only via `options.FLAGS`; `RunOptions` field = flag name with underscores.
- Flag naming:
  - action flags = future-tense verbs ("this run will ..."); setting flags = nouns (`--model`, `--layout`);
  - 3 words max, plain English, dash-separated;
  - `get-` = online, `use-` = local; one verb per domain.
- Letters: most used first, then most important, then alphabetical. Taken letter -> next letter of name. Direct opposite -> partner's letter uppercase. `-l` = `--language` (exception). `-h` reserved. Rare flags: no letter.
- `album.nfo` is the truth for tags; then folder layout; then filename.
- README examples: only `R:\Local\Queen\A Night at the Opera`, tracks `03 I'm in Love With My Car.mp3` (3:05), `11 Bohemian Rhapsody.mp3` (5:55).
- Never put keys on the command line, in `.lrc` files, caches or logs.
- No backward-compatibility shims: single user; update `R:\.etc\fetch-lyrics.ps1` (owned by Task Master) when flags change.

## Commands

```bash
PYTHONPATH=. python -m pyly "R:\Local\Queen\A Night at the Opera" --check-tags
python -m unittest discover -s tests -t .
```

- Windows console: set `PYTHONIOENCODING=utf-8` for tests.
- Tests never touch real `~/.pyly`: patch `pathlib.Path.home` to a temp folder.
- Tests and experiments never write under `R:\Local`: copy albums to a temp folder first.

## Behavior quick reference

- Shape: `pyly <path> [<path> ...] [flags]`; paths before or after flags. No action = `--make-lyrics`. Prefix shortening off.
- Run order (fixed): `--get-info`, `--fix-tags`, `--get-cover`/`--use-cover`, `--check-tags`, lyrics.
- Exit: 0 fine; 1 file failed or `--check-tags` mismatch; 2 run could not start.
- Lyrics:
  - `--make-lyrics` (-m): download synced first, Whisper for the rest.
  - `--get-lyrics [SOURCES]` (-g): download only, never Whisper; comma list in order; optional `:query`; default `musicbrainz`. With `--make-lyrics`: picks sources.
  - `--use-lyrics FILE` (-u), `--keep-both` (-k), `--trust-lyrics` (-t), `--drop-extras` (-x): each turns on `--make-lyrics`.
  - `--refresh-lyrics` (-y): re-download from `[PyLy:<url>]` header; saves unless `--preview`.
  - `--upgrade-lyrics`: Whisper-made `.lrc` only; replace when synced found; never Whisper.
  - `--align` (no letter; runs after other lyrics actions): downloaded `.lrc` only (has `[PyLy:<url>]`). `whisper_words` (word timestamps, JSON in temp dir) -> `align.align_lrc`: weighted LCS of words, 2nd pass banded ±20 s around the 1st-pass median shift (repeated choruses), anchors kept in order + steady vs neighbours (±2.5 s), unanchored lines interpolated by old spacing, nothing past the song's length (ffprobe). <30% words heard -> NOT THIS SONG, untouched, exit 1. Moves <0.4 s -> In time. Writes `[pyly_aligned:<heard>]`, `.lrc.bak` unless `--skip-backup` (an existing `.bak` is kept, so it stays the original); text never changes.
  - Whisper hears no words -> marker `.lrc` (`[00:00.00] (Instrumental)` + `[pyly_no_vocals:true]`), status OK, so nightly runs don't redo it. `[pyly_no_vocals:confirmed]` (set by hand) -> `--upgrade-lyrics` skips it too.
  - Titles: ` - feat. X` / `(feat. X)` stripped before searching (`strip_featuring`).
  - `--get-info`: MBID 404 -> "stale MusicBrainz id" error + `search_mb_release` best match (artist id from album.nfo/artist.nfo, else name; album; track count; never fewer tracks, prefers official) printed, never written; no match -> search link. Still FAIL.
  - `lyricradar`, `genius`, `musixmatch` need `--allow-scraping` (`--apsss`); `musixmatch` also needs `[keys] musixmatch`.
- Tags/cover:
  - `--get-info` (-e): fill `album.nfo` from MusicBrainz; `--replace` overwrites; never creates one.
  - Edition pick (`rank_releases`): local "NN Title" fit > home country (`--country-code`, default `settings.detect_country()`, else US) > XW (read all `release-events`, not `country`) > official > not one-country elsewhere (e.g. JP) > current id > most countries > earliest. Multi-disc: "NN Title (CD DD)" = disc DD (`split_disc_suffix`); fit is per (disc, track) via `disc_sizes`; group listing pages by `offset` (MB caps pages with many tracks). nfo `<track><disc>` written for multi-disc editions; `track_for` filters by disc and rejects a position match whose title disagrees (`_titles_agree`), so a disc-2 song never takes a disc-1 title. Credit in non-Latin script with Latin artist name -> artist name (`_mb_join_credit`). Others -> `<relatedrelease>` blocks after tracks. Id switches only with `--replace`. Year = release group's first-release-date. Album-level nfo reads skip `<track>`/`<relatedrelease>` (`_album_level`).
  - `--fix-tags` (-f), `--check-tags [strict|loose]` (-c, default strict). Fix compares loose, or in the `--check-tags` mode when both given.
  - `--fingerprints` (switch, no letter): `fpcalc` (PATH, else `ff/fpcalc.exe`) + AcoustID (`[keys] acoustid`). `--check-tags` prints `[AcoustID]` SOUND lines (exact by nfo `<musicbrainztrackid>`, else title compare); never changes exit code. `--fix-tags` takes a >=0.9 match's title only for files album.nfo doesn't list (`nfo_track_for` None). Cache `~/.pyly/acoustid-cache.json` keyed by path+size+mtime; never stores the key. No key/fpcalc -> one warning, cache-only. Replaced FAFO's `--mismatch-file`.
  - `--use-cover` (-s): folder image only. `--get-cover [SOURCE[=KEY]]` (-v): download (default `musicbrainz`), fall back to folder image.
  - Embedded art skipped unless `--replace`. Audio writes keep `.bak` unless `--skip-backup` (-b).
- Run control: `--include-subfolders` (-i), `--replace` (-r), `--preview` (-p), `--clean-up` (-n), `--write-log` (-w), `--skip-header`, `--fingerprints`, `--list-sources`.
- Settings: `--profile`, `--language` (-l), `--layout` (-a), `--model` (-o, default `medium`), `--device` (-d), `--whisper-python`, `--limit-cpu [PCT]` (-C, bare 50: `--threads`, OMP/MKL threads, below-normal priority), `--limit-gpu [PCT]` (-G, bare 50: `torch.cuda.set_per_process_memory_fraction` via `python -c` launcher; 0 = `--device cpu`), `--color`, `--country-code`. Tuning (no letters): `--match-score`, `--match-window`, `--merge-limit`, `--rescue-score`, `--skip-rescue`.
- Settings file: priority CLI > `[profile]` > `[defaults]` > built-in. Keys = flag names (`get-lyrics = musicbrainz,musixmatch`). Switches: yes/no/true/false/on/off/1/0. Value-or-switch: `yes` = default value, `no` = off. Key lookup: `[keys]` entry > `PYLY_<SOURCE>_KEY` > `~/.pyly/<source>-key`.

## Git

- Commit directly on `master`; no feature branch unless asked.
- Stage only paths the task touched; working tree may hold unrelated changes (line-ending churn).
- Commit messages in normal prose: summary line, blank line, body explaining why.
- Push with `git push origin master`.
