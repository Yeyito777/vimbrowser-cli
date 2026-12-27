# vimbrowser-cli

External Exocortex tool for controlling vimbrowser through its native Unix-domain IPC socket.

This tool follows `TOOL_STANDARD.md` and mirrors the `qutebrowser-cli` layout:

```text
vimbrowser-cli/
  manifest.json
  bin/vimbrowser-cli
  src/
    ipc.py
    commands.py
  config/.gitkeep
```

No third-party Python dependencies are required; it uses the system `python3` unless a local `.venv/bin/python3` exists.

## Diagnostics and timeout units

`vimbrowser-cli diagnose TAB --expected-origin https://outlook.office.com --pretty`
separates independent daemon/socket health, the serial UI queue, exact target
metadata, build identity, URL-host authentication evidence and in-flight/timeout
ambiguity. It never wakes/focuses tabs, reads page/account content, or signs in.
Renderer readiness and historical timeout cause remain unknown unless separately
established; valid frame metadata is not a renderer responsiveness probe. URLs
are reduced to origins, without titles, query tokens or unrelated tabs.

The new browser exposes an independent mode-0600 `ipc.sock.health` endpoint with
latest/last-16 operation metadata (not arguments/content). Old browsers can use
read-only metadata fallback but cannot provide this independent queue evidence.
A client disconnect before dispatch can skip a queued command; after dispatch,
closure/timeouts are not rollback. **Never blindly retry a mutation.**

CLI `--timeout` sets a deadline in **seconds** for each IPC request, including
connection, send and all partial reads. A tab alias lookup and the subsequent
command each have their own budget. Transport errors distinguish a request
that never went out from an uncertain outcome after sending started. Timeouts
report the configured deadline and the number of bytes received.
Check the outer tool's schema separately: `timeout_seconds` is seconds. An inner
coreutils timeout does not override a shorter outer tool deadline.

`open-context --brief CONTEXT URL` returns only `{ok,tab}` for the exact newly
created tab. This is opt-in to preserve existing full-state consumers and requires
the new browser; no automatic mutation fallback is attempted. Ordinary `open`
does not support `--brief`. If the reply is incomplete, check `tabs` before
deciding whether to open another tab.

Metadata commands and `screenshot --json` exit nonzero for browser errors
(`"ok":false`) while preserving JSON error results on stdout in JSON mode.
Malformed JSON fails without copying partial browser content to stderr.
`screenshot --json` prints the raw JSON instead of saving a file, even if
`--output` is also set.

## Socket resolution

Explicit flags/environment targets are authoritative even when missing (they
never fall through to the owner's live profile). Otherwise discovery uses the
first available default socket. Precedence:

1. `--socket PATH`
2. `--profile-dir DIR` → `DIR/ipc.sock`
3. `VIMBROWSER_IPC=PATH`
4. `VIMBROWSER_PROFILE_DIR=DIR` → `DIR/ipc.sock`
5. `~/.runtime/vimbrowser-yeyito/ipc.sock`
6. `$XDG_STATE_HOME/vimbrowser/ipc.sock`
7. `~/.local/state/vimbrowser/ipc.sock`
8. `/tmp/vimbrowser/ipc.sock`

## Commands

```bash
vimbrowser-cli status --pretty
vimbrowser-cli protocol --pretty
vimbrowser-cli commands --pretty
vimbrowser-cli browser-help
vimbrowser-cli tabs
vimbrowser-cli current-tab --id-only
vimbrowser-cli focus 3
vimbrowser-cli tab-order @active 0
vimbrowser-cli open https://example.com
vimbrowser-cli open --folder 42 https://example.com
vimbrowser-cli open --folder 0 https://example.com
vimbrowser-cli open-context discord-paramount https://discord.com/login
vimbrowser-cli open-context --folder 42 discord-paramount https://discord.com/login
vimbrowser-cli load @active https://example.com
vimbrowser-cli close-tab @last
vimbrowser-cli reload @active
vimbrowser-cli back @active
vimbrowser-cli forward @active
vimbrowser-cli stop @active
vimbrowser-cli zoom @active reset
vimbrowser-cli scroll 600
vimbrowser-cli url
vimbrowser-cli fps
vimbrowser-cli refresh
printf '%s' 'document.title' | vimbrowser-cli js @active
vimbrowser-cli js-file @active /tmp/script.js
vimbrowser-cli html @active
vimbrowser-cli text @active
vimbrowser-cli screenshot @active -o /tmp/tab.png
vimbrowser-cli activity 3 300000   # extend background rendering for a long auth wait
vimbrowser-cli activity 3 0        # release when finished
vimbrowser-cli frame-tree @active --pretty
vimbrowser-cli frame-text @active FRAME_ID
vimbrowser-cli frame-text @active --frame FRAME_ID
printf '%s' 'document.title' | vimbrowser-cli frame-js @active FRAME_ID
vimbrowser-cli inspect-controls @active --frame FRAME_ID --role button --name-exact Browse --require-one --pretty
vimbrowser-cli activate-control @active eh1_INSPECTED_TARGET
vimbrowser-cli input-region @active --frame FRAME_ID --at 412,318
vimbrowser-cli pointer @active ph1_REGION_HANDLE click --at 412,318 --hold 80
vimbrowser-cli pointer @active ph1_REGION_HANDLE drag --from 412,318 --to 590,318 --via 500,322
printf '%s' "$steps_json" | vimbrowser-cli pointer @active ph1_REGION_HANDLE steps
printf '%s' 'W7KQ' | vimbrowser-cli key-input @active ph1_FIELD_HANDLE
vimbrowser-cli key-input @active ph1_FIELD_HANDLE --key Enter
vimbrowser-cli upload-file @active '#attachment' /home/me/report.pdf
vimbrowser-cli upload-file @active index:1 /tmp/front.png /tmp/back.png
vimbrowser-cli upload-file @active 'activate:#browse-button' /home/me/resume.pdf
vimbrowser-cli upload-file @active 'handle:eh1_INSPECTED_TARGET' /home/me/resume.pdf
vimbrowser-cli upload-file @active chooser /home/me/resume.pdf
vimbrowser-cli upload-file-status @active --pretty
vimbrowser-cli upload-file-cancel @active
vimbrowser-cli shader on
vimbrowser-cli showfps off
vimbrowser-cli cookies @active
vimbrowser-cli cookies --url https://www.google.com/
vimbrowser-cli cookies --url https://www.google.com/ --values
vimbrowser-cli cookie-delete @active session
vimbrowser-cli cookie-set @active debug true
vimbrowser-cli network @active capture on https://mail.example.test/sync/
vimbrowser-cli network @active wait https://mail.example.test/sync/ 15000
vimbrowser-cli network @active list
vimbrowser-cli network @active body 42 --output /tmp/download.pdf
printf '%s' "$request_json" | vimbrowser-cli network-execute @active
printf '%s' 'status' | vimbrowser-cli raw
```

`close-tab`, `js` and `cookies` never default to the active tab: pass a stable
tab ID, or spell out `@active`. `cookies` omits cookie values (live session
secrets) and marks the output `"values_hidden": true` unless you pass
`--values` or set `VIMBROWSER_CLI_COOKIE_VALUES=1`. Programs that need values
should set the environment variable; older CLIs ignore it.

`vimbrowser-cli cookies --url URL` uses the browser's profile-level
`cookies-url` IPC command and does not require a matching tab to exist.

Tab arguments accept stable vimbrowser tab IDs plus these convenience aliases:

- `@active`
- `@first`
- `@last`

`js`, `frame-js`, `network-execute`, and `raw` accept their primary opaque payload only on stdin.
JavaScript is strict UTF-8, preserved byte-for-byte, and transported to the
browser as base64 so IPC framing and whitespace tokenization cannot alter it.
`network-execute` similarly transports versioned JSON without exposing request
bodies, dynamic URLs, or header values in OS process arguments.
`raw` accepts one exact UTF-8 IPC command line without CR, LF, or NUL. Inline
payload arguments are rejected before connecting to the browser.

### Context-bound network broker

`network TAB body REQUEST_ID --output PATH` saves the exact captured response
bytes without UTF-8 decoding or another network request. It refuses an existing
output file and prints only byte count/path/hash. Use this for binary payloads;
the legacy stdout body mode is for text.

`network TAB capture on [URL_PREFIX]` dynamically enables native request capture
for one exact tab. `capture status` reports the filter and latest request-ID
cursor; `capture off` stops new records. `network TAB wait URL_PREFIX
[TIMEOUT_MS] [AFTER_REQUEST_ID]` returns the newest matching existing request or
waits for a later one. Pass the cursor when only a newly created request is
acceptable. The maximum wait is 30 seconds; the CLI gives network commands a
35-second transport timeout.

`network-execute TAB` reads a version-1 JSON mutation from stdin and derives a
request from one captured template. Minimal example:

```json
{
  "version": 1,
  "templateRequestId": 42,
  "url": "https://mail.example.test/sync/next",
  "method": "POST",
  "bodyUtf8": "generated body",
  "headerOverrides": {"X-Request-Token": "template token"},
  "removeHeaders": ["X-Unwanted"],
  "timeoutMs": 30000
}
```

Omitted URL/method/body/headers inherit from the capture. `bodyBase64` is the
binary alternative to `bodyUtf8`. The URL must remain on the template's exact
HTTP(S) origin. Captured `Cookie`, `Host`, and `Content-Length` are always
removed and cannot be overridden; CEF attaches fresh cookies from the exact
tab's request context, computes transport headers, processes response
`Set-Cookie`, and refuses to follow redirects. Results include final URL,
status, headers, `body_utf8` (or `null`), `body_base64`, byte count, and an
explicit truncation flag. See vimbrowser's `docs/ipc.md` for the complete schema
and limits.

### Secure local-file upload

`upload-file TAB TARGET ABSOLUTE_PATH [ABSOLUTE_PATH ...]` assigns explicit local
files to a page `<input type=file>`, or atomically native-activates one custom
Browse control and supplies the chooser it opens. It does **not** inject file
contents into JavaScript or ask page script to open arbitrary paths.

Targets are deliberately strict:

- a bare target or `css:SELECTOR` is a CSS selector in the main document and
  must match exactly one element; zero or multiple matches are errors
- `index:N` explicitly selects the zero-based Nth `input[type=file]`; use this
  only when the input ordering is a stable part of the controlled page
- `activate:SELECTOR` asks the customized Chromium backend to resolve one visible
  element, activate it through Blink's trusted mouse input path, and supply the
  open-file chooser it causes; this is one synchronous IPC command and no native
  file-picker window is shown
- `handle:HANDLE` consumes one short-lived exact-node capability returned by
  `inspect-controls`; use this for cross-origin frame/OOPIF controls
- `chooser` arms the next browser-native open-file request from that stable tab
  for 60 seconds; after it reports `armed`, the user must click the intended
  upload control
- the resolved element must actually be `<input type=file>`

Every path must be absolute, existing, readable, and a regular file. Both the
CLI and browser validate paths, and the browser canonicalizes them before the
CEF call. The browser rejects multiple paths for an input without `multiple`
and checks `accept` extensions/MIME types where they can be inferred from file
extensions. Responses are structured JSON and contain counts/constraint
metadata, never file contents or local path strings. Example:

```json
{"ok":true,"tabid":3,"file_count":1,"target":{"kind":"css","match_count":1},"input":{"multiple":false,"accept":"application/pdf"}}
```

For dynamic pages, wait until the intended control exists and prefer a
site-specific unique selector. The command never falls back to a different
input when a target is missing or ambiguous. This command requires a rebuilt
vimbrowser that advertises `upload-file` in `vimbrowser-cli commands`.

Prefer `activate:SELECTOR` for sites that expose only a button, create an input
ephemerally during a click, or use a File System Access picker. Chromium verifies
that native hit testing reaches the selected control, gives the click real
transient user activation, and carries a browser-generated nonce through the
resulting chooser. Only that causally matching chooser can receive the files; an
unrelated chooser from the same tab is canceled rather than consuming the arm.
The IPC reply is held until the picker is consumed or fails.
Zero/multiple/invisible/obscured targets and controls that do not open a chooser
return structured errors. The plain `chooser` target remains for human-directed
workflows: its arm is tab-bound, one-shot, and automatically expires, and the user
then clicks the intended control. Use `upload-file-status` to inspect it and
`upload-file-cancel` whenever an arm is no longer intended.

### Exact cross-origin frame controls

`frame-tree TAB` exposes the current primary frame hierarchy using opaque CEF
frame IDs. Like `status`, `commands`, `protocol`, and `version`, it prints JSON
by default and accepts `--json` or `--pretty`. Pass exactly one frame ID as
`TAB FRAME_ID` or `TAB --frame FRAME_ID` to `frame-html`, `frame-text`, or `frame-js`, so
an agent can inspect an embedded cross-origin picker without violating the
page's same-origin boundary or guessing from a screenshot.

`inspect-controls` is read-only. It lists all matching native clickable
candidates in one frame and returns bounded role/name/text/context metadata plus
one random handle per exact DOM node. It never activates the first match.
`--require-one` turns zero/multiple matches into a structured nonzero result
while retaining the candidate list for diagnosis.

Handles expire after 15 seconds, are one-shot, and are bound inside Chromium to
the browser, frame, document, and original DOM node. `upload-file handle:...`
revalidates node identity, visibility, disabled state, local hit testing, and the
OOPIF compositor target before activating. Navigation, clone replacement,
coverage, replay, and cross-tab use fail closed. No coordinates, renderer DOM
IDs, process IDs, paths, or filenames are included in inspection responses.

`activate-control TAB HANDLE` uses the same exact-node and compositor
revalidation, then grants transient Chromium user activation only for that one
native click. Use it for a uniquely inspected control whose handler requires a
real interaction, such as “Log in with Google.” It deliberately has no selector,
coordinate, or arbitrary-script mode; plain DOM `.click()` remains untrusted.

`input-region TAB --frame FRAME --at X,Y` mints a `ph1_` handle (15 s,
one-shot) for trusted input at one point of one exact frame (X,Y in CSS px of
the tab's main viewport). The browser resolves what is under the point through
its own DevTools session, refuses it unless it belongs to FRAME, and binds the
handle to that element's box and the frame's visible box. Inside an
out-of-process iframe it can only bind to the iframe as a whole.

`pointer TAB HANDLE click|drag|steps` sends one trusted mouse gesture at
viewport points (`--at`, `--from`, `--to`, `--via`); `drag` interpolates the
path at ~60 Hz over `--duration` (or exactly `--moves N`); `steps` reads the raw
`[{"type":"move|down|up","x":..,"y":..,"delay_ms":..}]` list from stdin. Mint
the handle with `input-region --at` the press point (`--from` / `--at`). Clicks
and the press of a drag must hit that element. After the press, a drag (and a
`steps` list with a press) may move anywhere inside the same frame, as a slider
knob dragged along its track needs; it is still refused over a child or other
frame, under a cover, or outside the frame's visible box/viewport.
`--element-bound` keeps the whole path on the element (`--frame-bound` is the
default and still accepted). Before every step the browser checks the region and
a fresh DevTools hit test. A refused gesture stops without retry (a held button
is released), reports `dispatched_steps`, and the CLI adds a `hint` saying
exactly what to change (which point to mint the handle at, which flag to drop,
or where the path left the frame).

Blink acknowledges a mouse move only with a rendered frame. While the browser
window is off-screen (on a hidden dwm workspace X11 paces it with a 1 Hz fake
vblank) leased background tabs render about once a second. Browsers whose
`version` reply lists the `pointer-scheduled-moves` feature send moves on their
own schedule, so drags take their planned time anyway. On older builds every
move waits ~1 s, so `drag` then interpolates at most 8 moves. Either way the CLI
waits as long as the gesture can legitimately take (delays plus ~1.25 s per
acknowledged event) instead of disconnecting mid-gesture; `--timeout` only
raises that.

`key-input TAB HANDLE` types printable text from stdin (one trailing newline is
dropped) or sends `--key NAME` (Enter, Tab, Backspace, Delete, Escape, Space,
arrows, Home, End) as trusted key events. Mint the handle on the field; its
frame must be the tab's focused frame, so press the field with `pointer` first.
Keys reach only the page, never vimbrowser's own bindings.

`open` and `open-context` always create background tabs. `focus` is the only
named CLI command that selects another tab. `open-context NAME TARGET` backs the
new tab with a named persistent CEF request context; its cookies and site storage
are isolated from ordinary tabs and from other named contexts. This requires a
vimbrowser build that advertises the `open-background-context-tab` IPC command.

`open --folder ID TARGET` and `open-context --folder ID NAME TARGET` create the
tab directly in an existing sidebar folder in one browser operation, without
moving it afterward or changing the active tab, sidebar folder, selection, or
focus. Use `0` for the root. Put options before positional arguments; everything
after the target begins is URL/search text. List folder IDs with
`printf '%s' folders | vimbrowser-cli raw`.
Omitting `--folder` keeps the existing inherited placement: the viewed sidebar
folder when the sidebar is focused, otherwise the active tab's folder.
Folder placement is independent of cookie/storage isolation.

This uses the additive `open-background-tab-in-folder` and
`open-background-context-tab-in-folder` IPC commands. Invalid/missing folders
fail without creating a tab. Older browsers reject these command names; the CLI
never silently falls back to opening in the wrong folder or opening then moving.

Recent browser builds automatically lease 60 seconds of background activity for
page-directed IPC: JS/rAF, rendering, frame controls, uploads, navigation and
screenshots work without native focus. `activity TAB MILLISECONDS` explicitly
sets a lease (1..300000ms), or releases it (0). Extend it before long auth waits;
release it when done. Popups inherit the remaining lease. Blink visibility/focus
is emulated only for leased pages; the owner's native focus and selected tab are
unchanged. Status/tab/network/cookie metadata reads do not renew activity, and
`tabs --json` exposes `activity_remaining_ms`. `screenshot` is page-directed
too: it leases the tab and captures a freshly rendered frame of the current
page. Animations, transitions and image swaps still advance at the tab's frame
rate (about 1 Hz while the browser window is off-screen), so after a click that
loads or animates something, wait a second or two before the screenshot.
Requires the browser IPC command
`tab-activity`; installing only this CLI cannot fix an already-running old browser.

## Validation

Typical smoke test:

```bash
python3 -m py_compile src/*.py
python3 -m json.tool manifest.json >/dev/null
bin/vimbrowser-cli -h
bin/vimbrowser-cli status --pretty
bin/vimbrowser-cli tabs --json | python3 -m json.tool >/dev/null
printf '%s' 'document.location.href' | bin/vimbrowser-cli js @active
bin/vimbrowser-cli screenshot @active -o /tmp/vimbrowser-cli-test.png
```

The non-mutating automated tests use a temporary fake IPC socket and do not
connect to or change a running browser:

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT. See [`LICENSE`](LICENSE).
