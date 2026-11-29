# Speaker identification service (experimental)

A small service the `comelit_vip` integration can ask who is speaking. It is a
reference, not a product. It was not tested with the sound of a real intercom
by the authors. Expect to tune `THRESHOLD`: the entrance sends telephone sound
at 8 kHz, which is harder to tell voices apart on than a good microphone.

It uses [Resemblyzer](https://github.com/resemble-ai/Resemblyzer) (Apache-2.0)
for the voice embeddings. Everything runs on your machine. Nothing is sent
anywhere.

## Run it

```bash
docker build -t comelit-speaker-id .
docker run -d --name comelit-speaker-id -p 8099:8099 -v comelit-voices:/data comelit-speaker-id
```

Then set **Speaker identification service** in the integration's options to
`http://<that host>:8099`. The integration refuses an address that is not on
the local network.

## What it stores

One averaged embedding per enrolled name, in `/data/voices.json`. A voice that
is only compared is never stored. `DELETE /voices` removes everything.

## Before you enroll anybody

A voice print is biometric data (GDPR Art. 9). Enroll only people who agreed:
household members, regular visitors who said yes. At a shared building
entrance you are responsible for that consent and for telling visitors that
their voice is processed. Do not enroll a neighbour, a courier or anybody else
without asking.
