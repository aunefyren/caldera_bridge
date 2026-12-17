# Conventions

How we develop Caldera Bridge. For running the tests, see Development in the
[README](../README.md#development).

## Two modules, one repository

| Module | What it is |
|---|---|
| `custom_components/caldera_bridge/snapjack/` | The library: an emulator of Caldera nodes that works without Home Assistant |
| The rest of `custom_components/caldera_bridge/` | The integration: connects the library to Home Assistant |

The integration imports the library, never the other way round.

**Where code goes.** If it would be needed without Home Assistant, it belongs in the library:
the mesh protocol, Plex, queues, streaming. Setup, config entries, service calls, and
coping with how Home Assistant reports state belong in the integration.

**Rules for the library**

- Only the standard library, plus an ffmpeg binary for playback. A test in
  `tests/test_snapjack.py` fails on any other import.
- Python 3.12 or later, even though Home Assistant uses a newer one.
- It reaches the application only through interfaces such as `Speaker` and `Listener`.
- What every application would have to set up the same way is set up in the library, as
  `Playback` does. The integration and the `dev/` scripts share it.
- Its [README](../custom_components/caldera_bridge/snapjack/README.md) has an example. Update
  it when the interface changes.

**Why the library is inside the integration.** HACS installs only the integration's folder.
Moving the library out would mean publishing it as a package, with its own releases. We do
that once something else uses it, not before.

## All speakers, not one brand

Build for every Home Assistant speaker, using the conventions they share. A brand's quirks are
handled in that brand's integration.

## Protocol findings

Caldera's protocol is undocumented. Write what you learn in [FINDINGS.md](../FINDINGS.md), with
the versions you saw it on. Say whether it was seen in traffic, read from the program or inferred.
[CALDERA-FEATURES.md](CALDERA-FEATURES.md) lists Caldera's features and which ones we want.

- Never log or commit Plex tokens.
- Looking inside the program is for learning how to *work with* it: messages, fields, values and
  timing. Describe those in your own words, and write our own code from that.
- Never copy code, and never commit the program, decompiled output or raw captures.
- Don't recreate Caldera's own algorithms, such as SweetFades. Use public methods and Plex's data.
- Don't get around any protection or licence check.

## Tests

- Run the full tests and `ruff check .` in Docker before pushing. The image has ffmpeg; without
  it, the playback tests are skipped.
- Test library behaviour without Home Assistant objects, and the integration with them.
- The scripts in `dev/` are for trying things on a real network.

## Branches and releases

- Work on a branch and merge with a pull request.
- The version in `manifest.json` must match the release's tag.
- Try changes to playback on real speakers before merging them, with a pre-release from the
  branch, installed through HACS.
