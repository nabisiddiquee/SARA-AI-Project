# Changelog

All notable changes to SARA AI, grouped by date (newest first).
Each entry lists the commit so you can see the exact code with `git show <commit>`.

---

## 2026-11-30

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
