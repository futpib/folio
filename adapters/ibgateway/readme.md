# IB Gateway without VNC

Folio can launch this adapter itself on demand, keep it alive across reads and
clean up its process group on shutdown. See the
[Folio setup guide](../../docs/folio.md#on-demand-ib-gateway). The launcher holds
an exclusive settings-directory lock for the lifetime of Gateway. The external
supervisor examples below are for independently managed deployments; legacy
`[credential_adapters]` configuration requires migration on current Zond.

This optional integration belongs to `ibkr-tws-http` and uses zondd's generic
[application-input protocol](https://github.com/futpib/zondd/blob/master/adapters/readme.md).
It runs separately from the HTTP server; the server never receives credentials.
The adapter starts IB Gateway on a private Xvfb display. A Java agent
observes Gateway's Swing login controls, selects IB API and the configured
paper/live mode, reads `IBKR_USERNAME` and `IBKR_PASSWORD` from the checkout's
untracked `.env.local`, and asks zondd only for missing values. If the file is
absent, both fields are requested. Android shows the
configured recipient separately from the application's prompt. Credentials are
supplied to the original login controls only after checking that they still
belong to the same window. No coordinates, screenshots, or VNC are needed.

IBKR Mobile approval still happens in IBKR Mobile. The adapter waits up to five
minutes for the authenticated TWS API handshake. It reports ready only after the
login form is gone, API settings have been saved and verified, and the configured
API socket responds to that handshake.
A port merely accepting TCP is insufficient. Socket outages alone do not trigger
a password prompt. Reappearing login controls do.

Follow-up Swing dialogs are sent as fresh Zond forms, including security-code
entry, authentication-method choices and session-conflict confirmations. The
user selects the exact Gateway action; the adapter does not pick a default or
take over another session automatically. Dialog text travels only over the
private input channel. Answers are applied only while the same window, controls
and prompt remain present; changed/disappeared dialogs withdraw pending forms.
Modal callbacks do not block the worker from servicing the next prompt.
Once per sign-in, the adapter handles the known missing-`ibg.xml` dialog inside
the managed settings directory, including Gateway's untitled Swing option pane.
It selects **Reset Default Settings**, clears **Don't display this message
again**, and presses **No**, rechecking the dialog after each change. Unknown
dialogs and repeats during the same sign-in still go to Zond review.
If upgrading from a credentials-only registration, rerun `folio setup ibkr --yes`
to register the dialog fields, then restart `folio.service`.

When Folio owns the launcher, login and API settings stages are recorded live in
`journalctl --user -u folio.service -f` and `folio logs ibkr --follow`, including
whether a modal dialog is visible. Timeout errors retain the last stage. See the
[diagnostic guide](../../docs/folio.md#on-demand-ib-gateway) for interpretation.
Only fixed stage/UI codes are reported, never control values, window titles,
dialog text or raw Gateway output. Folio advertises `diagnostics: true` in its
private pipe greeting; the agent then sends one-way `diagnostic` messages without
an acknowledgement. Legacy supervisors receive the original protocol only.

## Install

The repository's [user-service setup](../../README.md#persistent-user-service)
installs the HTTP bridge, builds this adapter, and registers it with zond:

```sh
./scripts/setup-user-service.py --gateway paper
```

Use `--gateway live` for a live login, `--settings-dir` for existing Gateway
settings, and `--tws-port` for a nondefault API port. Setup preserves existing
configuration and validates changes before applying them. The manual steps below
are available for custom deployments.

Requirements: the Arch `ib-tws` layout (default `/usr/share/ib-tws`), a JDK 17+
for compilation, Python 3, `xvfb-run`, and `xauth`. The installed Gateway provides
its JRE and Jackson libraries. The launcher rebuilds the bundled adapter at each
Gateway start. A running Gateway keeps the adapter it started with, even across
restarts of `folio.service`. Keep the JDK installed. To build manually, run

```sh
cd ~/code/folio
adapters/ibgateway/build.sh
```

A failed build stops startup without launching a stale adapter. Builds replace
the JAR only after successful compilation and packaging. `--agent-jar PATH`
explicitly selects a prebuilt adapter and skips the startup build.

Merge this into `~/.config/zondd/config.toml`, adjusting absolute paths and the
Gateway API port. Existing Gateway settings can be used; run only one instance
against a settings directory. The adapter launches Gateway itself, so stop any
other launcher for that same instance before enabling it.

```toml
[credential_adapters.ibkr]
label = "IBKR Gateway — paper account"
program = "/home/me/code/folio/adapters/ibgateway/launch.py"
args = ["--settings-dir", "/home/me/.ib-gateway-paper", "--mode", "paper", "--api-port", "4002"]
cwd = "/home/me"
```

For live trading choose `--mode live`, the live instance's settings and API
port, and a matching configured label. After each login, the adapter opens
Configure → Settings → API → Settings, sets the socket port, enables
**Read-Only API**, and enables localhost-only connections when that control is
available. It saves, reopens, and verifies those settings before reporting ready.
These managed values also replace conflicting values in existing settings;
unrelated settings are preserved. Gateway handles its own account-specific
settings files, including encrypted files. No manual settings step is needed.
Configure the HTTP bridge to use this same loopback port. The launcher does not
read `/etc/ib-gw.conf` or the user's
shell wrapper settings; use its explicit options. It invokes the same
`ibgateway.GWClient` entrypoint supplied by `ib-tws`.

```sh
zondd check
zondctl reload
```

Open the Android Approvals screen, select Respond on the Gateway form, enter
credentials, and approve the IBKR Mobile request when it arrives. Decline or
expiry leaves the login waiting without repeatedly prompting. Use the Retry
button or `zondctl retry-adapter ibkr` to request another form. Failed attempts
also require Retry, avoiding a credential retry loop. No password is saved by
the adapter. At each reauthentication it rereads `.env.local`; a form is generated
only for missing values. Zond answers are not written back to the file. See the
[local credential format](../../docs/folio.md#local-credentials-and-zond-fallback).
`--env-file PATH` selects a different credential file. The launcher passes only
its path to Java; credentials travel over a private pipe, not arguments or
process environment variables.

The adapter recognizes the English Gateway login UI (the launcher selects
English), including the current `IBKR Gateway` window. Unknown UI layouts are
left untouched. Missing or ambiguous API settings controls prevent readiness.
It supports bounded text/code fields, dropdowns, radio choices, buttons and text
links. Unsupported controls fail explicitly; image/QR challenges and native
passkey interactions require direct Gateway access. Account takeover requires
the user's explicit Zond choice. The known English "Unrecognized Username or
Password" dialog is acknowledged automatically when its sole button is `OK`.
Folio then asks for both credentials again through Zond, without reusing rejected
local values. That form keeps the original error and explains correction and
rejection; answers are not saved to `.env.local`. Other authentication failures,
lockouts, expired passwords and connection errors show their message before the
recovery instructions. After an acknowledged error or Cancel/No/Back returns
Gateway to login, a fresh credential form appears without waiting for the login
timeout. No credentials are automatically resubmitted. Recovery links have
distinct labels, and those links and other dialogs require explicit input. The adapter
also recognizes the standard "Second Factor Authentication" mobile authenticator
code dialog with one code field and `OK`/`Cancel` buttons. Its Zond form asks only
for the code and submits it with `OK`; rejecting the form cancels sign-in.
It does not enable trading. It reports an unavailable/failed state when it cannot
finish; this is not a guarantee of coverage for every IBKR authentication method.

Keep `ibkr-tws-http` running as a separate service. It receives no credentials;
its existing reconnect loop reconnects after Gateway is ready. During login,
managed Folio reads fail promptly with `login_required` and **IBKR is not
authenticated yet**. Login continues in the independent Gateway supervisor;
callers retry after completing authentication. There
is one authentication flow for the Gateway session, independent of HTTP clients.

Gateway's own Auto Restart settings control token-preserving daily restarts.
This adapter does not configure those settings or guarantee token persistence
across a process/service restart. Weekly and server-triggered reauthentication
uses the same local-file/Zond fallback and may require IBKR Mobile approval.
Restarting zondd stops its managed adapter/Gateway group;
the bundled systemd service cleans up descendants. Run the broker as a user
service for lifecycle cleanup after a daemon crash.

## Verification

The Folio lifecycle path has standalone CLI/TWS tests plus optional real Zond
and installed-Gateway checks:

```sh
uv run pytest tests/test_folio_gateway.py
FOLIO_TEST_ZONDD=/usr/bin/zondd FOLIO_TEST_REAL_GATEWAY=1 \
  uv run pytest tests/test_folio_gateway.py
```

The installed-Gateway test uses the real launcher, login controls, API settings
and API listener inside a network namespace containing only loopback. It replaces
authentication with an offline session in both paper and live modes; it does not
sign in to an IBKR account or supply account data. It verifies automatic port and
read-only configuration, the real TWS handshake, waiting for simulated mobile
approval, session reuse and cleanup of the Java/Xvfb process group. Folio waits
for both the API connection and the launcher's verified-settings confirmation
before admitting managed Gateway requests.

With `FOLIO_TEST_ZONDD` set, the interactive installed-Gateway case also tests
consecutive Zond forms, repeated credential rejection and correction, explicit
session takeover, withdrawal, and Gateway's original error acknowledgment,
SMS-code controls, and single-step mobile authenticator submission. It triggers
Gateway's own settings recovery dialog on a second sign-in and checks that
no review form appears. Authentication remains offline.
The credential and failure-recovery steps run through a real `zondctl review`
terminal, including hidden input. Additional Swing dialogs on the installed login
screen exercise expired codes, throttling, lockout, password expiry, connection
failure and cancellation; these dialogs simulate provider responses.
This case needs passwordless `sudo` to create a network-only namespace while
preserving host UIDs for the credential-path checks; it drops privileges before
starting the test, Folio, Zond or Gateway. Other Gateway cases use unprivileged
user/network namespaces. Swing snapshot tests cover stale controls, choices and
unsupported widgets; the Folio/Zond tests also cover declining follow-up forms
and verify that dialog text and responses stay out of persistent logs.

```sh
cargo build --manifest-path "$HOME/code/zondd/Cargo.toml" --workspace --bins
python3 adapters/ibgateway/test/run.py --zondd "$HOME/code/zondd/target/debug/zondd"
python3 adapters/ibgateway/test/run.py --zondd "$HOME/code/zondd/target/debug/zondd" --real
python3 adapters/ibgateway/test/run.py --zondd "$HOME/code/zondd/target/debug/zondd" --stub-auth
```

The first test runs an actual Swing UI under Xvfb with the production Java
agent and daemon. It verifies private delivery into controls, automatic API port
and read-only configuration, saved-setting verification, API readiness,
reauthentication, rejection/retry, withdrawal when the window disappears, and
secret-free audit storage. Its API endpoint is a local fixture and never calls
IBKR. The second starts the installed Gateway with temporary settings, observes
its real login form, and verifies rejection/retry without submitting credentials.
The third uses the installed Gateway's real login controls, settings dialog, and
settings models, with a test-only authentication stub. It starts with a different
API port and read-only/localhost restrictions disabled, then verifies the
production adapter saves the requested settings and the HTTP bridge reconnects.
It also exercises a custom Gateway window title and a second login. Gateway and
the HTTP bridge run in a private network namespace containing only loopback; no
test credentials or other traffic can reach IBKR. This requires unprivileged
Linux user/network namespaces, `ip`, and the repository's installed `.venv`.
None of these tests authenticates a live IBKR account or completes IBKR Mobile 2FA.

To exercise the complete Android and HTTP path against the installed Gateway:

```sh
ZONDD_ANDROID_DEVICE=emulator-5554 \
python3 adapters/ibgateway/test/android.py --zondd-repo "$HOME/code/zondd"
```

This requires the normal Android E2E prerequisites, unprivileged Linux user and
network namespaces, `ip`, and the HTTP repository's installed `.venv`. `FLUTTER`
and `PYTHON` can select the Flutter executable and Python with Paramiko for the
SSH authentication fixture.

The test starts the unmodified installed Gateway with a **test-only second Java
agent** that replaces its login action. Android fills the original Swing controls
through the production adapter over SSH and Iroh. Dummy credentials are checked
inside that action, and a test signal simulates accepting mobile authentication.
The stub initializes Gateway's own offline session model, then opens its real
post-login settings UI. The test bootstrap uses internal Gateway 10.54 classes
and may need updating for another installed version; production automation uses
Swing controls and does not depend on these internal classes.
Both Gateway and the real HTTP server run in a private network namespace with
only loopback, so they cannot contact IBKR. A small local TWS protocol peer supplies
the handshake and account callbacks to the HTTP server's real official API client.
The test verifies rejection/retry, unavailability before authentication, account
reads by a restricted zondd caller, session loss, another Android login, automatic
HTTP reconnection, and secret-free audit/HTTP logs. It does not test IBKR's remote
authentication service or real mobile 2FA. The patch is built into its own test
JAR; the production agent never includes it or modifies installed Gateway files.
