# terraria-server-flux

The Terraria dedicated server for [Flux](https://runonflux.com), `runonflux/terraria-server-flux`.
One image, two editions:

| | `vanilla` (default) | `tshock` |
|---|---|---|
| Source | terraria.org | github.com/Pryaxis/TShock releases |
| New Terraria versions | as soon as Re-Logic publishes them | when TShock releases support |
| Plugins, accounts, groups, regions, server-side characters | no | yes |

Neither server is baked into the image: the supervisor downloads the one asked for onto the data
volume, and follows new releases (with a warning in chat, a save and a restart) while
`TERRARIA_VERSION=latest`.

## Volumes and ports

- `/tshock`: worlds, `config.json`, bans, backups, and the downloaded servers (`flux/`).
- `/plugins`: TShock plugins.
- `7777` TCP and UDP: the game. `7878` TCP: the status and console API (TShock's own on that
  edition; the same shape, answered by the supervisor, on vanilla).

Flux: `containerData` is `g:/tshock|m:ServerPlugins:/plugins`, the same as a server on the official
TShock image, so moving one is a change of image.

## Settings

| Variable | |
|---|---|
| `TERRARIA_EDITION` | `vanilla` (default) or `tshock` |
| `TERRARIA_VERSION` | `latest` (default), a Terraria version for vanilla (`1.4.6.2`, 1.4.6.1 or newer), or a TShock version (`6.2.1` or newer) |
| `WORLD_FILENAME` | `FluxWorld.wld` |
| `WORLD_SIZE` | `Small`, `Medium`, `Large`. Unset: small under 1.5 GB of memory (whatever `-autocreate` says), otherwise `-autocreate`, else medium. Vanilla under 1.5 GB creates medium when `large` is asked. New worlds only |
| `WORLD_DIFFICULTY` | `Classic`, `Expert`, `Master`, `Journey`. New worlds only |
| `WORLD_EVIL` | `Corruption`, `Crimson` (TShock only; vanilla picks at random) |
| `WORLD_SEED`, `WORLD_NAME` | new worlds only |
| `MAX_PLAYERS` | `255` |
| `MOTD` | vanilla only (TShock uses `motd.txt`) |
| `UPDATE_CHECK_MINUTES` / `UPDATE_WARN_SECONDS` | `60` / `300` |

The launch arguments a TShock spec carries (`-world`, `-autocreate`, `-maxplayers`...) are still
read; the variables win over them.

**The join password** is `Settings.ServerPassword` in `config.json`, on both editions, never an
environment variable (an app's spec is public). If `config.json` cannot be parsed the server does
not start, rather than come up without a password.

## Backups

A copy of the world every hour, kept three days (`/tshock/backups/flux-*-hourly-*`), on both
editions. TShock also keeps its own, as configured in `config.json`.

## Changing edition or version

The world is copied to `/tshock/backups/` before a different build opens it. A world saved by a newer
Terraria cannot be opened by an older one: the server then stays stopped and says why
(`flux-terraria status`, and the status API) instead of creating a new world.

Going from TShock to vanilla keeps the world and the password. TShock accounts, bans and
server-side characters stay in `tshock.sqlite` and are not used by vanilla.

## Commands

```bash
flux-terraria status              # JSON
flux-terraria command 'say hi'    # a console command
flux-terraria restart             # save, apply config.json, start again
```

`docker stop` saves the world.

## When something goes wrong

- A release that cannot be downloaded: the installed build keeps running.
- Server files damaged or half synced from another node: downloaded again.
- A world that does not load: the server stays stopped and says so; nothing is overwritten.
- Five early exits in a row: state `failed`, retried every five minutes.

## Versions

- 1.0.0: first release.
