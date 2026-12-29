# QSO One Headless

QSO One Headless is a self-hosted project for running a QSO One digital voice station on Linux and controlling it through an API.

**Status** - Early development. No runnable release is available yet.

## How it will work

Headless will run the QSO One Android app in a virtual device using Cuttlefish. It will automate the app’s interface so a client can select a talkgroup, listen and use push-to-talk (PTT) without displaying the Android screen.

Clients that need the full interface will also be able to stream the screen and send touch and keyboard input.

## HAMNET Relay integration

[HAMNET Relay](https://github.com/lgpintomkt/hamnet-relay) will be the first client. Headless will manage the Android device, QSO One sessions and audio. Relay will handle operator access and the browser interface.

Other clients, including custom radio terminals, will be able to use the Headless API directly.

QSO One is proprietary and distributed separately.
