# Pony Express Holiness Church: service recordings

Downloadable recordings of services at Pony Express Holiness Church in Berea, Kentucky.

Each month is a [release](../../releases), with one MP3 per service, named by service date.
Files are 64 kbps mono, which works well for speech.

You can also listen to recent services on the church website.

## How archiving works

A GitHub Action (`.github/workflows/archive.yml`) runs `scripts/archive.py` after each
service (Sunday, Monday and Thursday evenings, Eastern) and once a day as a catch-all.
Mixlr only keeps recordings for a short time, so the Action saves each new one:

- The original file goes to the private repo `Alta01/pony-express-audio-originals`.
  Originals are never committed to this repo.
- A 64 kbps mono copy goes to this repo's monthly release.
- `audio.json` is rebuilt from the release listing on every run and committed if it changed.
  The church website reads it to show Download links.

## Maintenance

- The `ORIGINALS_TOKEN` secret is a fine-grained personal access token (owner Alta01, only
  the `pony-express-audio-originals` repo, Contents read/write). It expires within a year.
  To renew it, create a new token, then run:
  `gh secret set ORIGINALS_TOKEN -R Alta01/pony-express-audio`
- To run the Action by hand:
  `gh workflow run archive.yml -R Alta01/pony-express-audio`
- A failed run emails the repo owner.
