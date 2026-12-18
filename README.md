# Klassik Radio Plus for Music Assistant

A community provider for [Music Assistant](https://music-assistant.io) that plays
[Klassik Radio Plus](https://klassikradioplus.de): the live stations and free channels, and with a
premium account the premium channels, which play as an endless feed of songs with title, composer,
album and cover.

> **Unofficial.** This project is not affiliated with, endorsed by or supported by Klassik Radio.
> "Klassik Radio" and "Klassik Radio Plus" belong to their owners. The provider talks to the same
> API as the Klassik Radio Plus web player, with your own account, and gives you what that player
> gives you: no more. Premium channels need your own premium subscription.

## Install

Open Settings > Providers in Music Assistant, look for **Klassik Radio Plus** among the community
providers, install it and add it with the email address and password of your Klassik Radio Plus
account.

## What it does

- **Browse** the categories of the catalogue, including sub categories such as Moods.
- **Play** live stations and free channels as streams.
- **Premium channels** (premium accounts only) play as a feed of songs. Free accounts see them as
  unavailable. Crossfades from the channel's mix timings are not used yet.
- **Search** finds stations by name among those you have browsed.

### Limits

- The service has no lookup of a station by id and the provider never walks its catalogue for one
  action. It therefore knows the stations of the categories you opened under Browse (kept for 90
  days). Open a category once before you search for a station in it or add it to your library.
- A song of a premium channel can only be looked up while it is among the last 500 the provider
  served.
- Whether the account is premium is read when the provider logs in, so after a change of
  subscription reload the provider.
- The provider logs in with your password again when its token expires.

## Develop

You need [uv](https://docs.astral.sh/uv/) and ffmpeg 8 or newer, or the dev container of this
repository.

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run codespell
```

`scripts/run.sh` starts a server with the provider; see the
[template](https://github.com/music-assistant/community-provider-template) this repository started
from for the dev container and the rest of the workflow. The tests run on real answers of the API in
`tests/fixtures/` (signatures and personal data stripped; the texts and pictures belong to Klassik
Radio) and boot a real server, so no account is needed.

## Releases

Commits on `main` follow [Conventional Commits](https://www.conventionalcommits.org) (`feat:`,
`fix:`, `feat!:` for a breaking change). [release-please](https://github.com/googleapis/release-please)
keeps a "release PR" open that bumps the version and the changelog; merging it creates the tag and
the GitHub release, which the [community catalog](https://github.com/music-assistant/community-catalog)
picks up. `v0.1.0` was tagged by hand as the first release. The repository setting Settings >
Actions > General > "Allow GitHub Actions to create and approve pull requests" must be on.

## Licence

Apache-2.0, see [LICENSE](LICENSE).
