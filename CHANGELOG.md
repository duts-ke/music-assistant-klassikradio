# Changelog

Semantic versioning; a release is a GitHub release whose tag is the version.

## 0.1.3

- Keep the stations you browsed when the server clears its cache and after 90 days, so stations in
  your library keep playing.
- Show the current stations under Recently Played instead of an old list.
- Stop and ask you to sign in again when the service refuses your login, instead of trying again on
  every action.

## 0.1.2

- Show the Klassik Radio logo on category folders you have not opened yet, instead of no image.

## 0.1.1

- Fix Recently Played, which failed to open with the error `slug`.

## 0.1.0

First public release, ported from a private repository.

- Log in with a Klassik Radio Plus account.
- Browse the catalogue by category, including sub categories such as Moods.
- Search the stations you have browsed by name.
- Play the live stations and free channels; premium channels play as a feed of songs for premium
  accounts.
- Calls to the service go through a throttler, honour its requests to wait and never walk the
  catalogue for one action.
