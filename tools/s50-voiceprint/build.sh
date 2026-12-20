#!/usr/bin/env bash
# Build only the test adapter. Android, the app classes and AISF SDK stay on S50.
set -eu
cd "$(dirname "$0")"
: "${ANDROID_JAR:?Set ANDROID_JAR to an Android platform android.jar}"
: "${AISF_LIBS:?Set AISF_LIBS to voice_assistant_tv/dependencies/aisf-sdk/libs}"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
unzip -p "$AISF_LIBS/aisf-base-audio.aar" classes.jar > "$tmp/audio.jar"
cp="$ANDROID_JAR:$tmp/audio.jar:$AISF_LIBS/aisf-base-sdk.jar:$AISF_LIBS/aisf-base-communication.jar"
javac --release 11 -proc:none -cp "$cp" -d "$tmp" S50Voiceprint*.java compile-only/*.java
d8 --min-api 31 --output "$tmp" "$tmp"/com/huawei/aisf/voiceassistant/login/S50Voiceprint*.class
cp "$tmp/classes.dex" ../../src/echo_eval/runner/s50_voiceprint.dex
