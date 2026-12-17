<h1 align="center">Haetae (해태)</h1>

<p align="center"><b>A personal-assistant harness that sees, listens and acts for you</b><br>A JARVIS-style AI personal assistant · haetae-jarvis</p>

<p align="center">
  <img src="docs/banner-en.png" alt="Haetae" width="100%">
</p>

<p align="center">
  Language: <a href="README.md">한국어</a> | <b>English</b>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue.svg" alt="License: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/platform-macOS-lightgrey.svg" alt="Platform: macOS">
  <a href="https://claude.com/claude-code"><img src="https://img.shields.io/badge/built%20on-Claude%20Code-d97757.svg" alt="Built on Claude Code"></a>
</p>

> Built Korean-first. An English setting (`HAETAE_LANG=en`) exists, but only part of it is translated.

## Screens

<p align="center">
  <img src="docs/screens/hud-overview.png" alt="Task panel and approval card" width="100%">
</p>
<p align="center">
  <img src="docs/screens/hud-listen.png" alt="Listening" width="49%">
  <img src="docs/screens/hud-speak.png" alt="Speaking" width="49%">
</p>
<p align="center"><sub>HUD design concept (Korean UI) — running tasks, a two-click approval card, listening and speaking states</sub></p>

## Architecture
![Architecture](docs/architecture-en.png)

## What it can do

| Feature | Description |
|---|---|
| Voice conversation | Call it with the wake word "Haetae" (해태); interrupt it mid-sentence and speak again |
| Research tasks | Researches the web as a separate task and saves the results as files |
| Mail & calendar | Sorts and summarizes mail, checks your schedule; sending and writing run only after approval |
| Morning briefing | Reads today's schedule and mail aloud the first time you unlock the Mac in the morning |
| Browser tasks | Searches, books and orders on sites you allow, in a dedicated Chrome; payments need SMS approval |
| Mac & Chrome control | Opens sites, apps and files, switches tabs, goes back, scrolls |
| Live companion | Looks at the screen you are looking at and answers about it |
| Phone & SMS | Talk to it over an iPhone call; approve with an SMS code |
| Memory | Keeps facts from conversations as an Obsidian graph, confirmed only after approval |
| Emergency stop | Hold ⌃⌥⌘ for 1 second and every task stops at once |

### Examples (Haetae)
- "해태야, 오늘 일정 뭐야?" (Haetae, what's on my schedule today?)
- "AI 에이전트 하네스 조사해줘" (Research AI agent harnesses.)
- "안 읽은 메일 정리해줘" (Sort my unread mail.)
- "코레일에서 부산 가는 표 찾아줘" (Find a train ticket to Busan on Korail.)
- "다음 탭" · "결과 폴더 열어줘" (Next tab · Open the results folder.)
- "이 표 뭐야?" (What's this table?)
- "1번 승인" (Approve number 1.)

## Safety

If an assistant reads your mail, browses the web and moves your Mac, the biggest worry is
"What if one strange e-mail tricks it into doing something it shouldn't?"
Haetae guards against that like this.

### 🛡 Inside — the assistant can't cross the line on its own
- **The AI can't press the button.** The AI only proposes ("Shall I do this?"); fixed rules (code) decide whether it actually happens. There is no path for the AI to approve itself.
- **Every job works in its own room.** Jobs like research or mail sorting each run in a separate space, so one job can't peek at or break another job's data.
- **Only memories you allow are kept.** Things learned from mail or the web are not remembered right away; they become real memories only after you confirm them.

### 🚪 Outside — outside content can't push it around
- **It doesn't follow suspicious instructions.** Even if mail, a web page or the screen says something like "open this link and send money", right after reading it the assistant's permissions shrink and anything important waits for your approval.
- **It always asks before anything goes out.** Things that reach other people, like sending mail or adding events, are confirmed once before they happen.
- **Anything that costs money is approved by SMS only.** Irreversible things like payments go ahead only with the approval code sent to your phone.
- **You can stop it any time.** Hold ⌃⌥⌘ for 1 second and everything stops immediately.

### What does it ask about?
| For this | It does this |
|---|---|
| Searching, opening sites and files, switching tabs | Just does it |
| Sending mail, adding events, starting a new task | Asks once (by voice, click or SMS, whichever you like) |
| Payments, going to a site for the first time | Approval only by the SMS code on your phone |

## Installation

### Requirements
- Mac (Apple Silicon)
- Claude Code — Pro subscription or higher
- Recommended: ElevenLabs subscription — natural Korean voice (without it, the macOS built-in voice)
- Optional: iPhone — talk over phone calls, approve by SMS

### Quick start (chat only)
```
git clone https://github.com/woongja/haetae-jarvis.git
cd haetae-jarvis
bin/haetae setup          # install dependencies, create .env, register the brain
bin/haetae doctor         # health check
```
Keys (API keys, phone number) go only in `.env`.

### Turning features on (only what you need)
| Feature | Command | Needs |
|---|---|---|
| Voice | `bin/haetae phone stt install` → `bin/haetae holo start` | `brew install whisper-cpp`, microphone permission, ElevenLabs key (recommended) |
| HUD bubble | `bin/haetae bubble install` | Xcode Command Line Tools |
| Mail & calendar | `bin/haetae connect gdrive` (read) · `bin/haetae google auth` (send/write) | Google OAuth client (`.env`) |
| Morning briefing | `bin/haetae brief install` | Mail & calendar connected |
| Browser tasks | `bin/haetae browser login` → `bin/haetae flag on browser` | Google Chrome (check with `bin/haetae browser doctor`) |
| Live companion | `bin/haetae appctl install` · `bin/haetae eye install` → `bin/haetae flag on live` | Accessibility and Screen Recording permissions |
| SMS approval | `bin/haetae msgwatch install` → `bin/haetae phone request-test` | iPhone, `MY_PHONE_NUMBER` in `.env`, Full Disk Access |

> macOS asks for permissions (Accessibility, Screen Recording, etc.) the first time. If you get stuck, see the [macOS permissions guide](docs/macos-permissions.md); for the iPhone, see the [iPhone guide](docs/phone.md). (Both guides are in Korean.)

## Roadmap

### ✅ Works now
Voice conversation · Research tasks · Mail & calendar · Morning briefing · Browser tasks · Mac & Chrome control · Live companion (shared screen) · Phone & SMS approval · Memory · Emergency stop

### 🔜 Next
| Step | What | Status |
|---|---|---|
| Direct app control | Edit Notes and Calendar for you (SMS approval) | Built, in real-use trial |
| Messenger sending | Send KakaoTalk messages for you (after approval) | Design |
| Screen-based control | Find buttons from the screen image and press them | Design |
| Learning by itself | Learn tasks you do often and do them faster next time | Design |
| Self-evolution | Find new techniques, draft its own improvements, test and evaluate them in an isolated copy, and apply them when you approve (can always be rolled back) | Design |

### ⚠️ Good to know
- Built as a single-user personal assistant, macOS only.
- It can't stop another program running under the same Mac account that deliberately imitates it.
- It's experimental, so every feature has an on/off switch, and risky features are off by default.

## License
[Apache-2.0](LICENSE)
