# mac-bridge (LinkBridge)

Local, offline continuity bridge between **MacBook Air M5 (macOS 27)** and **Samsung Galaxy A14 5G** (`RZCX21KVW5D`).

## Setup & Run (Mac)

```zsh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 main.py
```

## Android Companion

Open `android/` in Android Studio (JDK 17) to build and install `com.macbridge.companion` on your Galaxy A14 5G.
