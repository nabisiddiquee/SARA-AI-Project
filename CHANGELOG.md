# Changelog

All notable changes to SARA AI, grouped by date (newest first).
Each entry lists the commit so you can see the exact code with `git show <commit>`.

---

## 2026-12-04 · SARA Friend natural voice, pronunciation and automatic language switching

**Root causes**
- *Voice locked to the first language*: the browser fixed SARA's voice the first time it spoke (`convoVoice`), so a chat that began in Hinglish kept the Hindi voice for English replies, and vice versa.
- *Wrong pronunciation*: Hinglish / Roman Urdu replies reached the Hindi and Urdu neural voices in Latin letters, which they read with English letter-to-sound rules ("hai" -> "hay"). Roman Urdu was voiced by the Hindi voice.
- *Wrong reply language*: most Latin-script messages counted as English unless 2+ words of a short list matched; there was no per-turn language and no context for short replies ("ok", "haan").
- *Misheard words*: browser speech recognition hears one language at a time; the mic stayed on the dashboard's language whatever was being spoken.

**Fixes**
- New `friend_lang.py`: per-turn detection of English, Hindi, Hinglish, Urdu and Roman Urdu from script and large word lists; explicit requests ("Can we speak in English?", "Urdu mein baat karo"); short or ambiguous messages keep the previous turn's language; a manual setting always wins. No AI call.
- The server resolves each turn's language and voice, tells Gemini to answer in it, and reports it first in the stream (`{"t":"meta","turn":...}`).
- Speech text is separate from display text: `/tts` (Friend) removes markdown, links and emoji, and writes Roman Hindi in Devanagari for Swara and Roman Urdu in Urdu script for Gul. Names, numbers and English words are kept; ambiguous words ("main", "to", "hi") convert only between Hindi words.
- One voice per turn, chosen by language: Swara (Hindi/Hinglish), Neerja (English), Gul (Urdu/Roman Urdu); optional Neerja Expressive or Uzma. Browser voice remains the fallback.
- Mic language follows the conversation in Auto (en-IN / hi-IN / ur-PK) or the manual setting. Spoken Devanagari from the Hindi recognizer is answered in Hinglish.
- Prompt: understand meaning, not keywords; read misheard speech charitably and ask when unclear; accept corrections; everyday (not bookish) Hindi/Urdu; no repeated stock phrases; new examples.
- Settings: Language (Auto default, Hinglish, Hindi, English, Urdu, Roman Urdu), voice (Auto recommended + 5 voices), speed (Slow / Natural / Fast), current language and voice, Test voice per language, Reset to defaults. "✎ Edit" puts a misheard voice message into the text box.

**Tests**: `tests/test_friend_lang.py` (30 sentences in 5 languages, switching, overrides, speech text, server wiring), `tests/e2e/test_friend_lang_e2e.py` (voice per turn Hindi -> English -> Urdu -> Hinglish, manual override, settings, edit).

## 2026-12-04

### SARA Friend: low-latency voice, natural conversation and smart music playback (branch `feature/sara-friend-fast-voice-smart-music`)

- **Latency root causes (from the code path):** every Friend message built and closed a new Gemini
  client (a fresh DNS + TLS handshake per turn); the reply was requested in one piece, so nothing could
  be spoken until Gemini had written all of it; TTS started only after the whole reply arrived, and the
  "rest" of the reply was synthesized as one large clip; speech recognition waited for the recognizer's
  own `onend` after the final words; Gemini thinking models spent time "thinking" on casual chat.
- **Fixes:** one long-lived Gemini client per process (`friend._shared_client`, retried once if closed);
  `POST /friend/warm` opens the connection when Friend opens (free `models.get`, throttled, never
  generates); minimal thinking for chat (`thinking_level=minimal` / `thinking_budget=0`, dropped
  automatically if a model rejects it; `SARA_FRIEND_THINKING=default` restores the model default);
  new `POST /friend/chat/stream` streams the reply as NDJSON; the browser cuts it into sentences and
  fetches each sentence's voice while the previous one plays; the first clip uses `GET /tts?stream=1`
  (progressive MP3: sound at Edge's first chunk, measured 0.8-1.0 s instead of 1.2-2.6 s for the whole
  clip; Safari/iOS keep the fully fetched clip); final speech results are acted on at once (and words
  unchanged for 1.4 s count as final on slow phones); one spoken utterance can never trigger two replies.
  Prompt asks for a short first sentence so the voice can start early.
- **Natural friend:** new tone examples ("Aur SARA, kya chal raha hai?" -> "Bas badhiya! Tum batao..."),
  no repeated questions, honest about being an AI; mood-aware music offers ("Kuch halka sa music sunoge?").
- **Music (authorized, keyless, free):** `friend_music.py` searches **Apple's iTunes Search API**
  (official 30-second previews, album art, Apple Music link) and the **Audius open API** (full tracks
  the artists upload, for relaxing / instrumental / lo-fi). No scraping, no DRM workaround, no paid API.
  `GET /friend/music/search`. Previews are labelled as previews, in the card and once in speech.
- **Deterministic music commands (no Gemini call):** play by artist / song / mood (romantic, relaxing,
  old Hindi, motivational, sad, instrumental, happy, sufi), next, previous, "ye gana accha nahi hai",
  pause, resume ("wapas gana chalao"), stop, volume up/down, shuffle, repeat, "kaunsa gana hai" in
  Hinglish, English, Hindi, Urdu and Roman Urdu. Bare controls ("pause karo", "next") count only while
  music is loaded; "ek ghazal sunao" / "gaane sunna pasand hai" stay conversation. Accepting SARA's
  offer ("haan, chalao") plays the offered mood; music never starts on its own. Mood/artist preferences
  are remembered for the session.
- **Now playing card** inside Friend (only while a track is loaded): artwork, title, artist, source and
  link, progress/seek, previous / play-pause / next, expandable queue with volume, shuffle, repeat and
  stop; lock-screen controls through the Media Session API. Playback is claimed only after the audio
  element reports "playing"; failing tracks are skipped; autoplay blocks and missing results are told
  honestly.
- **Audio coordination:** the music pauses while the mic listens (lyrics are never heard as commands) and
  resumes after the reply; it ducks to ~18% under SARA's voice (iOS, which ignores element volume, pauses
  instead); a user's own pause or stop is never undone; hands-free doesn't re-open the mic over music;
  Friend music stops Radio / Quran / dashboard media and vice versa; it stops when Friend closes.
- **Rate limit:** `/tts` has its own per-IP limit (`SARA_TTS_RATE_LIMIT`, default 90/min in cloud)
  because Friend now speaks sentence by sentence; Gemini endpoints keep `SARA_HEAVY_RATE_LIMIT`.
- **Tests:** `tests/test_friend_fast_music.py` (routing, streaming, shared client, thinking fallback,
  providers, endpoints, streaming TTS) and `tests/e2e/test_friend_music_e2e.py` (real browser playback,
  controls, ducking, mic pause/resume, mood offer); existing Friend e2e stubs also cover the stream endpoint.

## 2026-12-02

### SARA Friend: audible verified voice, natural personality, minimal voice screen (branch `fix/sara-natural-voice-companion`)

- **Voice root cause (measured on production):** Friend spoke only through the browser's speech engine.
  The page can't verify that output: engines report start/end whether or not sound reaches the speaker,
  "Speaking" was shown before the engine even started, and the chosen voice depended on the device
  (a compact Hindi voice reading Latin-script Hinglish, another voice for English, none for Urdu).
  Production `/tts` was healthy (real MP3, 1.9-4.6 s, RMS 0.08-0.11).
  **Fix:** Friend now speaks with the free neural voice (`/tts`, Edge voices, no key) in one `<audio>` element.
  "Speaking" is shown only once the element is really playing, and an analyser measures the actual signal,
  which also drives the orb. Browser speech is the fallback; if both fail, a sanitized error (for example
  "SARA's online voice didn't answer (503)") and Replay are shown. The first sentence is fetched
  separately so the voice starts quickly; there is a short pause between parts. The pace is unhurried
  (`style=friend`: +0% instead of the assistant's +25%), and one voice is kept per conversation:
  **Swara (`hi-IN-SwaraNeural`) is the default for Hindi and Hinglish** (chosen after a listening review),
  Neerja (Indian English) for English, and Gul for Urdu script.
- **Fixed during testing:** with the neural voice down and no Urdu voice on the device, the browser
  fallback read Urdu script with a different-language voice; it now stays silent and shows the error instead.
- **Urdu voice fix:** `ur-PK-UzmaNeural` returns no audio when a volume boost is set (reproduced), so
  Urdu now uses `ur-IN-GulNeural`, and any voice that rejects the boost is retried at normal volume.
- **Personality:** a new Friend prompt (talks like a close friend, short spoken-style sentences, no
  markdown or emojis, matches language and mood, one follow-up question when useful, no repeated
  self-introduction or model name, honest about being an AI, no invented personal experiences).
  The Gemini client, model, keys and limits are unchanged.
- **Screen:** a minimal header (SARA plus a connection dot, one options menu, window buttons), a large fluid
  orb (breathing / listening / thinking / audio-reactive speaking), a short status line, optional live
  captions, and a dock with Camera, Keyboard (Text mode), a large Mic, Stop/Replay and End. Hands-free, captions,
  mute speaker/mic, language, conversation and settings are in the options menu. Settings adds
  "Test SARA's voice", which reports what really played. Gemini branding is gone from the main screen.
- **Tests:** new `tests/test_neural_tts.py`; real-engine e2e updated for neural-first (including "never
  shows Speaking when no audio plays" and "browser voice takes over when the neural voice is down").
  The older tests' fake speech engine now fires `start` like real engines do.
  Focused results (Chromium): unit 218 passed; real-voice + UI e2e 19/19; camera / audio-session /
  real-audio 54/55, with the one failure (the Urdu fallback above) fixed and re-run (3 targeted tests passed).
  The full 55 were not re-run, and WebKit / the full regression suite were not run. Not verified: real phones and
  audibility through physical speakers. Screenshots: `docs/screenshots/2026-12-02-sara-friend-natural-voice/`.

### SARA Friend redesign: voice-first companion screen (branch `feature/sara-friend-voice-ui`)

The Friend window is now a voice-first companion with its own look (dark navy, indigo/purple, a little
cyan; light theme supported). The main SARA dashboard is unchanged.

- **Voice mode (default on every open):** large animated orb with real states (Ready, Listening,
  Thinking, Speaking, Muted), a waveform under it, a live caption, Replay / Stop, and a "Conversation"
  button that expands the full history (collapsed by default, with a message count). The caption shows
  your words while you speak; SARA's reply appears **as her voice reaches it**: word-boundary events
  from the browser voice, playback time for the neural fallback. Its chat bubble stays dimmed until the
  voice has started. A slim "type instead" field stays available.
- **Voice dock:** Hands-free, Mute mic, a large central mic (tap / hold to talk; still user-controlled),
  Speaker, Camera.
- **Text mode** (header Voice/Text dropdown with icons, keyboard-accessible): a messaging layout with
  bubbles, quick prompts and an input with send and dictation. Switching to Text stops Friend's voice and
  listening at once; the conversation history is kept; replies in Text mode are not spoken (Replay still works).
- **Header:** SARA Friend branding, Online / Offline / Setup needed indicator, mode dropdown, existing
  language selector, settings, and minimize / maximize / close on desktop. Minimize shrinks Friend to a
  small floating pill and **keeps the audio session** (voice and Hands-free continue); maximize fills the screen.
- **Mobile:** full screen with back button, touch targets of at least 44 px, bottom voice controls, safe-area padding,
  icon-only mode switch on narrow phones; no horizontal scroll at 320-430 px. The cloud-mode notice no
  longer covers Friend while it is open.
- **Kept:** Gemini integration, voice fallback to the free neural voice, Urdu voices, assistant / globe
  sound suppression and audio ownership, Hindi / English / Urdu / Hinglish, camera parking and restore
  (now also from the dock's Camera button), memory and security controls. All element IDs used by the
  existing logic are unchanged.
- **Fixed while testing:** after a neural-voice fallback the caption code could throw and leave Friend
  stuck in "Speaking" (index past the last sentence). In voice mode, buttons attached to a reply (e.g. "Open Maps", links) now
  show under the caption instead of only inside the collapsed history. The silent tap-to-unlock utterance
  now runs only on phones and tablets (desktop browsers don't need it).
- **Correction to the previous entry (PR #8):** two older tests in `test_friend_camera_e2e.py`
  (`test_interrupt_while_speaking_and_replay`, `test_voice_choice_by_language_and_mutes`) had been
  failing on `main` since PR #8: their stub counted the silent unlock utterance as speech. That suite
  was last run before that change, so PR #8 wrongly reported it as passing. The stub now ignores the
  empty unlock utterance. Since Friend opens with the transcript collapsed, that file's `_open_friend`
  helper now expands the conversation, and the theme test measures the window background (the input
  is transparent inside its pill now).
- **Screenshots:** `docs/screenshots/2026-12-02-sara-friend-voice-ui/` (desktop voice / conversation /
  text-light / minimized; mobile voice dark + light, text, 320 px).
- **Tests:** new `tests/e2e/test_friend_ui_e2e.py` (voice-first default, progressive transcript,
  text-mode stop and history, muted state, mode-menu keyboard, offline indicator, minimize / maximize,
  camera button, mobile layout at 320 / 390 / 430). Focused runs only (Chromium); WebKit and the full
  regression suite were not run.

### SARA Friend voice: assistant soundscape silenced under Friend, Friend replies reliably spoken (branch `fix/sara-friend-voice-playback`)

Live report after PR #7 (Gemini text working, `/friend/diagnose` `generate_ok: true`): the assistant's
background sound kept playing when Friend opened, and Friend answered in text only. Verified on the live
site in desktop Chrome before changing anything.

- **Root cause (assistant "background voice"): the globe soundscape, not the voice path.** The dashboard's
  Web Audio globe sound (ambient hum, generative pad music, bells, radar pings) only followed globe
  visibility and the assistant's visual state; it never checked the audio owner. On production with
  Friend open (`FRIEND_MODE`) it created 21 new oscillators in 8 s. Earlier fixes covered `/tts` audio,
  `speechSynthesis` and the mic only, and every older test stubbed speech, so this was never measured.
  Fix: the globe sound is part of the assistant's audio; whenever Friend owns the speaker it is cut at once
  (gains to 0, AudioContext suspended, no new notes or pings, taps inside Friend don't restart it) and
  it resumes when Friend closes. The assistant's neural voice itself was verified to pause on the
  Friend click in production (real `<audio>`, paused at 5.9 s).
- **Dead safety net fixed.** The assistant's "never play while Friend owns the speaker" guard listened
  for `play` on `document`, but `new Audio()` elements aren't in the document, so it never fired.
  The guard is now on each assistant voice element.
- **Friend voice: one fragile path replaced by a checked one.** Friend spoke only through the browser's
  speech engine, with no watchdog, no fallback and no error: an utterance the browser dropped, blocked or
  had no voice for left the reply as text, silently (and Urdu script with no Urdu voice was never spoken).
  Now: replies are spoken in sentence-sized pieces (Chrome stops long utterances), the utterance is kept
  referenced, a paused engine is resumed, and if speech hasn't started within 3 s the rest is spoken by the
  existing free neural `/tts` voice (Edge voices, no key; Urdu voices `ur-PK-UzmaNeural` /
  `ur-PK-AsadNeural` added). Taps on send / mic / orb / Replay / quick prompts unlock playback for the
  reply that follows (iOS Safari, Android Chrome). If the browser still blocks playback, Friend shows a
  clear message pointing to Replay. Speaker stays ON by default; the mic stays user-controlled.
- **No overlap, no stale speech.** Friend's mic is stopped while it speaks; Hands-free listens again only
  after the voice has ended. Closing Friend stops its voice and mic, aborts a neural download in flight,
  and a Gemini reply that arrives after closing is shown but never spoken. The assistant's Voice and
  Auto Mic settings are left untouched and its soundscape returns.
- **Camera mode:** unchanged commands; Friend keeps speaking with the camera in front (compact controls),
  the assistant's sound stays off, and closing the camera brings the conversation back and releases the stream.
- **Tests:** new `tests/e2e/test_friend_voice_real_e2e.py` (8 tests) uses Chrome's **real**
  `speechSynthesis`, `<audio>` and Web Audio; only the mic, Gemini and `/tts` bytes are simulated.
  Focused runs (Chromium): new tests 8/8, `test_audio_session_e2e`, `test_real_audio_e2e`,
  `test_friend_camera_e2e` pass; `test_friend.py` + `test_cloud.py` 213 passed. WebKit and the full
  regression suite were not run. Gemini code, keys, model and client lifecycle unchanged.
- **Not verified physically:** what is actually heard through speakers. Checks rely on browser state
  (speech `start`/`end` events, `<audio>` time, AudioContext state). Mobile devices not tested.

---

## 2026-12-01

### 3:20 PM IST: Production hotfix: Gemini never reached Google; assistant audio races (branch `fix/sara-gemini-client-lifecycle-audio-abort`)

Live report after PR #6: Friend chat returned HTTP 503 with
`GEMINI_REQUEST_STATUS=RuntimeError` / `GEMINI_ERROR_CATEGORY=error`, and the assistant kept
talking after Friend opened. Deployed commit checked first: `main` = `9a6f775` (PR #6, `475cd3e`).

- **Root cause (Gemini): our own code, not Google.** `_client().models.generate_content(...)`
  built a temporary `genai.Client`, took `.models` from it and dropped the Client; the SDK closes its
  HTTP client when the Client is garbage-collected, so the request died locally with
  `RuntimeError: Cannot send a request, as the client has been closed`. No request ever reached Google.
  Reproduced locally with a fake key: inline call raises that RuntimeError, a held client reaches Google
  and gets a proper 400. The old "Abhi AI se jud nahi pa rahi" message, and every Friend chat/vision
  call since the feature shipped, were this bug. My earlier tests mocked the whole SDK, which hid it.
  Fix: one `_generate()` helper keeps the client alive for the call and closes it afterwards.
- **Diagnostics now say what really happened.** Every failure logs `GEMINI_KEY_PRESENT`,
  `GEMINI_MODEL`, `GEMINI_SDK_VERSION`, `GEMINI_UPSTREAM_HTTP_STATUS` (Google's status, never to be
  confused with our own 503), `GEMINI_EXCEPTION_TYPE`, `GEMINI_ERROR_CATEGORY`,
  `GEMINI_QUOTA_EXCEEDED` and a sanitized, 200-character `GEMINI_ERROR_MESSAGE` (key-like text removed;
  never the prompt, reply or image). New login-protected `GET /friend/diagnose` checks the model with
  `models.get` and one 8-token generation (free tier; no billing, no fallback) and returns only sanitized fields.
- **Assistant audio: real-audio races closed.** (1) `attachAudio()` can wait ~150 ms for the
  AudioContext; the owner check ran before that wait, so audio created just before Friend opened
  started playing just after. Reproduced in WebKit (iPhone Safari engine); fixed by re-checking
  ownership immediately before and after `play()`. (2) Pending `/tts` downloads are now aborted
  (AbortController) instead of just ignored. (3) A capture-phase `play` listener pauses any assistant
  voice element if it ever starts while the assistant does not own the speaker. Radio, Quran and music
  players are not touched.
- **Camera:** unchanged; focused camera tests re-run and pass.
- **Also caught:** an f-string that only parses on Python 3.12 (project targets 3.10); fixed.
- **Tests (focused, no full browser suite):** 10 new backend tests that run the REAL google-genai
  client against a faked wire (6 fail on the old code), 5 new real-audio browser tests (Chromium + WebKit) (real `<audio>` +
  real AudioContext, no stubs; the AudioContext race fails on the old code in WebKit), plus the existing
  audio/camera ownership tests. Backend 545 passed; focused browser 38 passed; ruff clean.
- **Not verified:** no live Gemini key was available here, so the real model-list and generation
  checks run via `/friend/diagnose` after deploy. Real speakers, phones and a real microphone were not
  tested; browser audio ran headless.

### 09:40 AM IST: Friend audio conflict, camera foreground, Gemini errors, polling (branch `fix/sara-friend-audio-camera-gemini`; production runs `fee909c` until merged)

- **Fixed: the dashboard assistant kept talking (and listening) behind SARA
  Friend.** Opening Friend didn't stop the assistant's speech. A reply
  still loading from `/tts`, or a queued Auto Mic restart, could start
  later, so Friend's mic heard SARA's own voice.
  - New **audio session** (`window.saraAudio`): one owner at a time,
    `ASSISTANT_MODE`, `FRIEND_MODE`, `FRIEND_CAMERA_MODE` or `IDLE`.
  - **Opening Friend:** the assistant's current and queued speech is
    cancelled and its recognition is aborted, including a round that is
    still starting.
  - **Stale callbacks:** every reply, fallback voice and Auto Mic timer
    carries an ownership token, so one started before the switch can never
    speak or listen afterwards.
  - **Closing Friend** (any way: ✕, 💖, Escape, back, tab switch): Friend's
    speech and mic stop and the assistant gets the audio back with the same
    Voice and Auto Mic settings. Nothing queued earlier is replayed.
  - **Unchanged:** radio, Quran and music players. Logout and leaving the
    page set `IDLE`.
- **Fixed: "Camera open karo" in Friend left the Friend window on top of the
  camera.** The camera workspace had a fixed `z-index: 1080`, while every
  tool window gets `++toolWin.z` (from 1060) on each open and click, so
  after about 20 clicks in Friend it covered the camera.
  - Opening the camera now **parks** the open tool windows (hidden, state
    and conversation kept) and takes the top of the same window stack.
  - From Friend, the camera fills the screen on desktop and is full screen
    on phones.
  - A compact **💖 SARA Friend** chip shows listening / thinking /
    speaking, the camera's mic button talks to Friend, and replies appear
    as captions.
  - Closing the camera releases the stream and restores Friend with its
    conversation; the assistant stays muted while Friend is active.
    "Home screen kholo" closes both and gives the voice back to the
    assistant.
- **Fixed: one generic Gemini error for every failure.** Errors now have
  their own categories and messages: invalid request (400), key rejected
  (401/403), model unavailable (404), quota or rate limit (429), service
  down (5xx), timeout, network, library missing.
  - Requests time out after 30 s, and the SDK import is inside the error
    handling.
  - Sanitized log lines: `GEMINI_KEY_PRESENT`, `GEMINI_MODEL`,
    `GEMINI_REQUEST_STATUS`, `GEMINI_ERROR_CATEGORY`,
    `GEMINI_QUOTA_EXCEEDED`. The key, messages and images are never logged.
  - `gemini-3.5-flash-lite` was checked against Google's models page: it is
    a current stable model with a free tier. There's still no paid
    fallback.
- **Fixed: unnecessary background requests.**
  - `/events` used a 1 s `setInterval` with no in-flight guard, so a slow
    server stacked overlapping requests. It now runs one request at a time,
    slows to 3 s when idle and pauses while the tab is hidden.
  - `/logs/backend` polls only while its panel is on screen and the tab is
    visible.
  - `/bluetooth/state` stops after the cloud server answers "desktop only";
    local mode is unchanged.
  - `/health` is skipped while the tab is hidden.
- **Fixed (tests):** the in-process e2e server could deadlock when two
  requests imported a module for the first time at once, because pytest's
  assertion-rewrite import hook isn't thread-safe. The fixture now imports
  those modules up front. This doesn't affect production.
- **Tests:**
  - New `tests/e2e/test_audio_session_e2e.py`: 17 tests × Chromium and
    WebKit. It covers the assistant being silenced, pending and fallback
    speech dropped, no overlapping recognition, settings restored, rapid
    switching, the camera parking Friend and restoring it, home and logout
    cleanup, camera permission denied, both themes, Gemini error messages,
    polling overlap and hidden-tab pause, and cloud Bluetooth.
  - 18 new backend tests: Gemini error categories, transport errors,
    sanitized diagnostics, request timeout, HTTP codes, and the Bluetooth
    responses.
  - Full suite: 535 backend passed (6 skipped), 314 browser passed, 0
    failed. Audio, camera and microphone were simulated; no physical
    device or live Gemini key was used.

## 2026-11-30

### 10:00 PM: SARA Friend companion and Smart Camera (branch `feature/sara-friend-companion`, merged in PR #5)
- **New: SARA Friend**, a personal AI companion (💖 in the desktop header,
  a Friend tab and Apps card on phones). It runs on **Google Gemini**
  (`google-genai`, default model `gemini-3.5-flash-lite`, set with
  `GEMINI_MODEL`); the key stays on the server (`GEMINI_API_KEY`).
  - Talks in **English, Hindi, Urdu (right-to-left), Hinglish and Roman
    Urdu**: Auto mode answers in the user's language, or pick one.
    Hinglish and Roman Urdu are spoken with a Hindi voice while the text
    stays as written.
  - Stories, jokes, original shayari/nazm, word games and trip ideas. For
    songs, SARA offers legal links or the Radio and never claims to sing.
  - Honest personality: it says it's an AI, never claims to be human or
    physically with you, and doesn't encourage dependency.
  - **Voice:** tap to talk, hands-free, mute mic, mute speaker,
    interrupt/stop, replay, voice and speed choice, and listening,
    thinking and speaking animations. The mic is off while SARA speaks (no
    feedback loop), stops after an idle timeout and when Friend closes.
    There's no background recording, and typing always works.
  - **Tools:** Maps (OSRM routes, nearby places through a Google Maps
    search link), Weather, News, Stocks, Quran, Radio, Notebook (asks
    before saving), Calculator and Skills. Actions are picked by the
    server from **your words**, never from the AI's reply; they skip the
    AI entirely and never fall back to the paid assistant
    (`/run?allow_ai=false`).
  - **Memory:** off, this session only (default), or saved on this device
    with consent. You can view, edit, delete or clear it. It is never
    stored on the server. Passwords, PINs, OTPs, keys and exact
    coordinates are refused.
  - **Zero-cost safeguards:** a daily limit (200 messages and 30 photos a
    day), a token cap, a history cap, a cooldown and an idle timeout, plus
    a friendly message when the quota runs out. There's **no paid
    fallback**: without a key, Friend says it isn't set up. Billing depends
    on the Google project the key belongs to (see `docs/DEPLOY_RENDER.md`).
    Logs keep only error codes, never messages.
- **New: Smart Camera** (`#camWs`), a visible camera workspace. It's full
  screen on phones and a focused panel with a dimmed backdrop on desktop.
  It has a live indicator, back, minimize, fullscreen and close; front and
  rear cameras plus switching; photo capture (saved to your device only);
  mirror; and voice. "Keep preview when minimized" shows a small picture
  in the corner; it's off by default, so minimizing stops the camera.
  - Commands in English, Hindi and Urdu (open, close, fullscreen,
    front/back, switch, photo, mirror, minimize, home) work from the main
    assistant and from Friend.
  - **AI Vision:** sends one frame to Gemini only after you confirm each
    time. The frame is resized and compressed, never streamed or stored.
  - Clear messages for permission denied, no camera, camera busy and
    unsupported browsers. SARA says the camera is on only after the
    browser confirms it. All camera tracks stop on close, minimize, home,
    page hide and logout.
- **Fixed: hidden live camera on phones.** "Camera open karo" used to
  start the stream inside the hidden phone camera sheet (a 0x0 video), so
  the camera was on but invisible; on desktop the preview was small. Now
  every camera command opens the visible workspace, and the phone Apps
  card does the same. The camera no longer reopens by itself after a
  reload on phones.
- **Fixed: the map slid in again on every rotation to landscape.** The
  landscape map rule now disables the desktop slide-in animation, as the
  portrait rule already did. This also caused an intermittent landscape
  maps test failure on `main`.
- **Fixed:** the camera's "Keep preview" checkbox and Friend's memory
  radio buttons were stretched by a global input-width rule. The camera
  picker no longer goes blank when the browser reports an unknown camera
  ID.
- **Fixed (tests):** the orientation test measured the tab bar before the
  async `visualViewport` resize had resized the shell (this also failed on
  `main`). It now waits for the shell's `--m-vvh` value. The old "camera
  opens a sheet" test was replaced with one that checks the new visible
  workspace.
- **Docs:** README (SARA Friend and Smart Camera sections),
  `docs/DEPLOY_RENDER.md` (Gemini env vars, costs and limits, ephemeral
  disk) and `.env.example`.
- **Tests:** 69 new backend tests (`tests/test_friend.py`) and 33 new
  browser tests, run on both Chromium and WebKit for 66 runs
  (`tests/e2e/test_friend_camera_e2e.py`). Full suite: 517 backend
  passed (5 skipped), 280 browser passed, 0 failed. Gemini is mocked: no live
  Gemini key, physical phone, real camera or real microphone was used.

### 06:05 PM: Automatic current location, new map inputs, login loader (branch `feature/maps-location-login`)
- **New: Maps finds your location when it opens.** It asks the browser for
  permission if needed, shows a loader, then puts **your location** in
  From (as an address, e.g. "Sector 18, Noida") with its accuracy
  ("±18 m", or "(approximate)" if worse than 1 km), and shows a marker with
  an accuracy circle. A ↻ button gets a fresh fix.
  - "Mujhe Patna jana hai" routes from your current location to Patna.
    "Noida se Patna jana hai" uses Noida, and SARA doesn't even ask for your
    location. Places you type or say are never overwritten.
  - Clear messages for **permission denied**, **timeout**, **GPS
    unavailable**, **unsupported browser** and **non-HTTPS**, each with a
    retry and a manual start place. An invalid position from the device
    (out of range, or 0,0) is rejected, never shown.
  - **Privacy:** one fix per request (no tracking), kept only in this
    browser tab's memory and dropped when Maps closes. The address lookup
    gets coordinates rounded to ~100 m and goes through the existing
    rate-limited OpenStreetMap Nominatim lookup; the server keeps no
    coordinates in logs. SARA never swaps your GPS position for an IP-based
    guess. If no address is found, it shows the coordinates.
- **New: map input controls.** From/To fields with green/red markers, a
  current-location button, a swap button (it also swaps "my location"),
  clear (×) buttons, voice input for the destination, loading spinners,
  validation (empty, too short, same place, out-of-range coordinates such
  as "123, 456"), Enter to move from From to To and then to search,
  compact travel modes, and a "Get directions" button that stays visible.
  Typed coordinates ("28.6139, 77.2090") work as places. Touch targets are
  44px on phones, there's no sideways scrolling, and light/dark themes work.
- **Checked and unchanged:** `Permissions-Policy: geolocation=(self)`, the
  HTTPS requirement, high accuracy with a 15s timeout (cached position ≤30s
  for automatic fixes, always fresh for the buttons), and lat/lon order in
  both the Google Maps and Leaflet engines. Routes still come from **OSRM**.
  No Google Places or Routes API is used.
- **New: PIN login loader.** "Authenticating…" with a spinner and progress
  bar, no double submissions, a "Server is waking up…" note when a sleeping
  Render instance is slow, error messages and a fresh Unlock button after a
  wrong PIN, a show/hide PIN button, `enterkeyhint="go"` for phone
  keyboards, and the dashboard's light/dark theme. No artificial delay.
  Minimum PIN length, rate limiting, lockout and the secure HttpOnly
  cookie are unchanged.
- **Changed: the dashboard's date/location HUD no longer tracks you.** It
  used `watchPosition` (continuous updates while SARA was open); it now takes
  **one** location fix when the page loads.
- **Fixed: old AI replies reappeared in the phone chat.** On every page load
  the event feed replays recent events, and each old AI reply was added to
  Chat as a new message. Replayed history is now ignored by the phone chat.
  Desktop's AI Output panel is unchanged.
- **Tests:** new unit tests for typed coordinates; a new Playwright module
  (`tests/e2e/test_maps_location_login_e2e.py`, Chromium + WebKit) covers
  everything above. Not tested on a physical phone.

### 08:21 PM: Browser-test reliability (same branch)
Root causes of intermittent failures, fixed in the test setup:
- **Shared server events:** `events.py` keeps one list for the whole pytest
  process, shared by every module's test server, and a page that loads
  replays it. Events from earlier tests reached later pages. The list is now
  cleared before each test (`tests/e2e/conftest.py`).
- **Background noise:** Playwright's WebKit has a fake speech recognizer that
  "hears" "Test". With Auto Mic on, pages in the old maps tests sent "Test" to
  `/run` in a loop, and each one emitted an AI event. Every test page now
  stubs the microphone and starts with geolocation "not granted".
- **Unclosed browser contexts:** contexts were closed on a test's last line,
  so a failing assertion left its page running for the rest of the module.
  They are now always closed after each test, and a passing test that leaves
  one open fails.
- **Fixed sleeps:** all 28 fixed waits (150 ms to 1.2 s) were replaced with
  waits on the real condition (map initialised, window open/closed, theme
  applied, request sent, animation finished). Two real races this removed:
  reading a validation message before `route()` had awaited the map, and
  measuring a sheet's buttons mid slide-in animation (43.999px instead of 44).
- **A hang:** Chromium can't run page scripts while a navigation is pending,
  so a login test that held the POST open waited forever. Login loading is now
  checked by recording, after SARA's own handler, whether each submit would
  really have been sent.
- **Results:** 448 unit tests passed (4 skipped); ruff clean; **216
  Playwright tests passed, 0 failed** (Chromium + WebKit: 72 location/login,
  96 app shell, 48 maps). The browser suite went from ~10 to ~3.5 minutes.
- **Known:** the HUD's own address lookup sends the browser's coordinates
  unrounded (existing behaviour, unchanged); only Maps' lookup is rounded to
  ~100 m.

### 12:50 PM: Phone UI follows the light / dark theme
- **Fixed:** the phone app shell now follows **Settings → Theme**. Home,
  Chat, Apps, Settings, the News/Camera/Logs sheets and the full-screen Maps
  screen switch between dark and light right away, and the choice is
  remembered (same `theme` setting as desktop).
- Contrast fixed for light mode: the online badge, mic buttons, inline code,
  links, Auto Mic/Skills labels, map fields, route cards and Start
  Navigation.
- Tool windows (Quran, Radio, Skills, Notebook, Calculator) keep their dark
  design in both themes, as they do on desktop.
- **Desktop unchanged in both themes:** element geometry was compared with
  `main` at 1920/1440/1280/1024/768px in Chromium and WebKit, dark and light.
- **Tests:** a new browser test switches the theme on a phone and checks the
  shell, Maps and the tool windows.

### 12:25 PM: Native-app phone UI (branch `feature/mobile-app-shell`)
- **New: phone app shell.** Phones (≤ 767px, and phones in landscape) no
  longer get a squeezed desktop dashboard. They get an app with a bottom tab
  bar: **Home · Chat · Maps · Apps**.
  - **Home:** SARA logo, online status and Settings in a compact header;
    an animated SARA orb that shows Ready / Listening / Thinking / Speaking;
    a greeting with your name; a command box with a send button; a large mic
    button; and 8 quick-access cards.
  - **Chat:** a full-screen conversation with message bubbles, Markdown
    (bold, lists, links, inline code and code blocks), a typing indicator,
    suggestion chips, a mic button and a message box that stays above the
    keyboard. It's kept for the browser session and can be cleared.
    Commands typed or spoken on Home open Chat automatically.
  - **Maps:** full screen with a Back button, a "my location" button,
    compact From/To and travel modes, distance and time per route, and
    Start Navigation. It still uses OSRM routing and the existing Google
    Maps / OpenStreetMap setup.
  - **Apps:** Weather, Stocks, News, Skills, Quran, Radio, Notebook,
    Calculator, Maps, Camera, System logs and Settings. Tool windows open
    full screen. Weather and Stocks run in Chat. Skills examples go to Chat.
  - **Settings:** the existing toolbar (Auto Mic, voice, Bluetooth, AC,
    theme...) and the language and camera choices, plus Change name/voice,
    Log out and the cloud-mode notice.
- **How it works:** no feature was rewritten. The shell sends commands
  through the same `runCustomCommand()`, and existing panels (media player,
  news, camera, logs, toolbar) are *moved* into the shell on phones so
  their handlers keep working. They move back on wider screens.
- **Phone details:** `100dvh` plus the visual viewport (the input stays above
  the iOS/Android keyboard and the tab bar hides while typing), safe-area
  insets, 44px+ touch targets, 16px inputs (no iOS zoom), zoom still
  allowed, no sideways scrolling, and reduced motion is respected.
- **Login:** larger phone unlock screen (56px PIN field, 54px button). Same
  form and same authentication.
- **Fixed:** in landscape on phones, the Maps window was always on screen,
  even when closed, because `display: grid !important` beat `[hidden]`.
- **Fixed:** the welcome banner and cloud notice covered content on phones.
- **Desktop and tablet unchanged:** every rule is inside a phone-only media
  query. Element boxes and styles were measured before and after at 1920,
  1440, 1280, 1024 and 768px in Chromium and WebKit, and they match. The
  only differences are live content (clock, log timings, signal bars).
- **Tests:** 443 unit tests; Playwright (Chromium + WebKit) old suite
  updated and a new `tests/e2e/test_mobile_app_e2e.py` covering layout at
  320–1440px and in landscape, tabs, chat, Markdown and HTML escaping,
  keyboard handling (simulated), mic, settings, every app, maps, rotation,
  restoring desktop panels, and login. Not tested on a physical phone.

## 2026-11-28

### 10:05 PM: Mobile layout fix, Google Maps support, OSM 403 fix
- **Fixed: map tiles returned 403.** The site sent `Referrer-Policy:
  same-origin`, so the browser sent **no Referer** to OpenStreetMap, which its
  tile servers reject. It's now `strict-origin-when-cross-origin`, which sends
  only the site's origin. A Google key restricted to this site needs that too.
- **Fixed: phone view was broken.** The header toolbar was a 780px-wide row
  inside a box that clips overflow, so on phones the Maps, Notebook,
  Calculator, theme and online buttons were cut off and unreachable.
  - **New:** phone/tablet header with SARA logo, ONLINE, ⚙️ Settings and ☰ Menu.
  - **New:** slide-out menu with Chat, Maps, Weather, News, Stocks, Skills,
    Quran, Radio, Notebook and Calculator, plus a Settings section holding the
    original toolbar (with text labels) and the language/camera choices.
  - **New:** phone order is compact SARA animation → command bar → widgets.
    It uses `100dvh`, safe-area insets, 44px+ touch targets and 16px inputs
    (so iOS doesn't zoom in) and never scrolls sideways.
  - **Fixed:** log buttons cut off at 768/1024px and on desktop Safari; the
    location HUD overflowed at 320px; the cloud notice covered the menu and
    content.
  - **Desktop unchanged:** 29 of 29 measured elements are identical at 1440px.
- **New: Google Maps JavaScript API** when `GOOGLE_MAPS_API_KEY` is set:
  road / satellite / terrain / hybrid views, markers, routes, zoom and
  fullscreen. It falls back to OpenStreetMap automatically if the key is
  invalid, restricted or billing is off, and the panel says so.
  - The key goes only to logged-in pages, must look like a real key, and is
    never in HTML, logs or git. The map loads only when opened.
    `SARA_GOOGLE_MAPS_DAILY_LIMIT` (default 300 loads/day) caps cost.
  - Google Routes and Places APIs are **not** enabled; they need approval.
- **New: phone map** opens fullscreen on "Mujhe Noida se Patna jana hai". In
  landscape the controls sit left and the map right, with the buttons always
  visible. The route re-fits after rotation.
- **Tests:** 443 unit tests plus 48 Playwright browser tests on Chromium and
  WebKit (Safari engine) at 320–1440px, portrait and landscape.

### 7:22 PM: Smart Maps & Navigation (`d90e38c`)
- **New:** 🗺️ Maps button in the dashboard header, with an interactive map
  (Leaflet + OpenStreetMap). It supports zoom, pan and fullscreen.
- **New:** voice and typed navigation in Hindi, English and Hinglish:
  - "Mujhe Noida se Patna jana hai": route from Noida to Patna
  - "Delhi airport jana hai": route from your current location
  - "Nearby hospital dikhao", "Nearest petrol pump": opens Google Maps
  - "Main abhi kahan hoon", "Start navigation", "Open Google Maps", "Close map"
- **New:** driving, walking and cycling routes with real distance and time,
  plus alternative routes. Public transport opens in Google Maps.
- **New:** **Open Google Maps** and **Start Navigation** buttons. On phones
  they open the Google Maps app.
- **New:** 11 nearby categories: hospital, restaurant, petrol pump, ATM,
  bank, hotel, railway station, airport, pharmacy, parking, EV charging.
- **New:** mobile layout with a fullscreen map, an info panel at the bottom
  and large touch buttons.
- **Privacy:** location is used only with browser permission and never saved.
  Places and coordinates no longer appear in server logs.
- **Fixed:** "Main abhi kahan hoon" wasn't recognised before.
- **Tests:** 125 new (total 431 passed).

### 6:44 PM: Login diagnostics and favicon (`496d0af`)
- **New:** the server logs explain at startup why login is or isn't ready
  (`SARA_PIN_PRESENT`, `SARA_PIN_LENGTH_VALID`, `COOKIE_SECRET_PRESENT`,
  `CLOUD_MODE_ENABLED`, `AUTH_READY`). The PIN itself is never printed.
- **New:** a warning when the PIN variable has a wrong name (e.g. `sara_pin`).
- **New:** reads a Render Secret File (`/etc/secrets/.env`) if one is used.
- **Fixed:** `/favicon.ico` was empty; it now shows the green SARA "S" icon.

### 6:40 PM: First startup diagnostics (`3ebc6df`)
- Added the first version of the safe PIN diagnostics, replaced by `496d0af`.

### 6:11 PM: Minimum PIN length 8 → 6 (`ee8f08e`, merged in PR #2)
- In cloud mode, `SARA_PIN` now needs at least 6 characters instead of 8.
- The login page checks the length in cloud mode only. On your laptop,
  short PINs like `1234` still work.

### 5:57 PM: Free cloud deployment on Render (`c3c6424`, merged in PR #1)
- **New:** LOCAL_MODE (your laptop, everything works) and CLOUD_MODE
  (Render). In cloud mode, desktop controls are turned off: shutdown, apps,
  files, WhatsApp, email, Bluetooth and AC.
- **New:** `Dockerfile`, `render.yaml` (free plan) and `requirements.txt`.
- **New:** `GET /health` endpoint for Render and cron-job.org monitoring.
- **Security:** a PIN is required in cloud mode, login cookies are signed,
  wrong PINs get locked out, there are rate limits and a daily AI limit,
  security headers are sent, and links can't reach the server's internal
  network.
- **Fixed:** the home page `/` returned 404 on Render.
- **Docs:** `docs/DEPLOY_RENDER.md` explains step-by-step deployment.

---

## 2026-10-20

### Initial version (`a7cc82d`)
- Sara voice assistant: dashboard, voice commands, AI chat, news, weather,
  music, radio, Quran, games, notebook, calculator, camera, Bluetooth, AC,
  WhatsApp and email.
