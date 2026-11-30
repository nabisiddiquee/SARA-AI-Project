# Maps location & login loader: screenshots (2026-11-30)

Taken with Playwright (WebKit = iPhone Safari engine, Chromium = Android Chrome
engine) against a local test server. **Not a physical phone.**

The location shown ("Sector 18, Noida", ±18 m) is **stubbed test data**: the
browser's geolocation and the address lookup were replaced by fixed values, so no
real position was used. Map tiles are a 1-pixel test image, so the map is plain.

| File | Shows |
|---|---|
| `loc-phone-loading-dark.png` | Maps just opened: "Getting your location" loader |
| `loc-phone-located-dark.png` | Location found: From filled, accuracy shown, marker on the map |
| `loc-phone-route-dark.png` | Route from the current location to Patna (OSRM distance and time) |
| `loc-phone-located-light.png`, `loc-phone-route-light.png` | Same in the light theme |
| `loc-landscape-route.png` | Phone in landscape: controls on the left, map on the right |
| `login-iphone-dark-authenticating.png` | PIN submitted: "Authenticating…" with spinner and progress bar |
| `login-iphone-dark-waking.png` | Slow (sleeping) server: "Server is waking up…" notice |
| `login-android-light-authenticating.png` | Loader in the light theme |
