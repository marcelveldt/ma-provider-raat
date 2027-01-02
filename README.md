# RAAT for Music Assistant

> **Experimental.** This provider is based on reverse engineering of the RAAT protocol. It is not
> made, supported or endorsed by Roon. A firmware update of your device that adds extra security
> can stop it from working at any time. You may choose not to update the device, and to keep it
> off the internet, so it keeps working; that is your own choice and at your own risk.

A [Music Assistant](https://music-assistant.io) player provider for devices that take audio over
RAAT, such as many network streamers and active speakers.

## What it does

- Finds RAAT devices on your network by itself, and adds RAAT as an output of a player Music
  Assistant already knows for the same device.
- Plays to a device on its own: each track in its own sample rate where the device supports it,
  gapless between tracks in the same format, with pause, seek, volume and mute.
- Shows the title, artist, album and cover on a device with a display, and the play, pause, next
  and previous buttons of the device control Music Assistant.
- Plays in sync with other speakers through Sendspin, in one group with speakers of other brands.

## Install

Install it from the Marketplace of your Music Assistant server (Settings > Providers). It has no
settings: devices show up on their own once the provider runs. The server and the device must be
on the same network.

## Known limits

- Sound goes out as PCM, in the formats the device lists; DSD is not supported.
- A device that was off or out of reach is found again within a minute after it comes back.
- Some devices take a few seconds to switch to their network input when playback starts.

## Devices

RAAT cannot work on a device whose firmware only runs scripts signed by Roon. Music Assistant then
logs that the device only runs signed scripts, and leaves RAAT off for it.

- Known to work: JBL MA9100HP, WiiM Pro, WiiM Amp, NAD T758.
- Only run signed scripts: Cambridge Audio Evo 150, Devialet Phantom Ultimate 108 dB (firmware
  3.2.9), Naim Uniti Nova, WiiM Bar (firmware 5.2.833833).

## Development

`uv sync`, then `uv run pytest`, `uv run ruff check .`, `uv run ruff format .`, `uv run mypy` and
`uv run codespell`. `scripts/run.sh` starts a Music Assistant server with this provider. The tests
run against a fake endpoint on the local machine and need no device.

## Licence

Apache-2.0.
