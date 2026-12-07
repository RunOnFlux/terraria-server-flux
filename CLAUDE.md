# CLAUDE.md

A **Docker image repo**: `runonflux/terraria-server-flux`. One Python supervisor
(`scripts/fluxterraria.py`) as PID 1 around either vanilla Terraria or TShock.

## Commands

```bash
python3 -m unittest discover -s tests
docker build -t terraria-server-flux:local .
./tests/test-image.sh      # boots both editions for real (needs the network); CI gates the publish on it
docker run --rm -v "$PWD:/mnt" -w /mnt koalaman/shellcheck:stable -x tests/*.sh .github/ci/*.sh
```

A push to `main` publishes `:latest`, which restarts every server running it. Use `[skip ci]` for
changes that can wait. A change to what the image does bumps `VERSION` and gets a line in the README.

## Things that will bite you

- **Vanilla below 1.4.6 dies on a bare TCP probe**, which FluxOS sends. Do not lower `VANILLA_FLOOR`.
- **`FORMATS`** maps a Terraria release to the world format it writes. Add each new release: without
  it an older build could be allowed to open a newer world.
- **The hub's panel depends on the vanilla status API** (`/v2/server/status`, `/v3/server/rawcmd`)
  looking like TShock's, and sends TShock's command words (`translate()`).
- **`config.json` is the password store on both editions.** The panel edits it line by line.
- **The `playing` output** (roster) was written from Terraria's format and has not been checked with
  a real client connected.
- **terraria.org's version endpoint is undocumented.** A failed lookup keeps the installed build.
