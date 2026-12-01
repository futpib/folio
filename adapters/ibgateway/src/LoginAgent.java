package zond.ibgateway;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.awt.Component;
import java.awt.Container;
import java.awt.Window;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.util.*;
import java.util.concurrent.*;
import javax.swing.*;

/** Translate the Gateway login UI into application-neutral zond forms. */
public final class LoginAgent {
    private static final ObjectMapper JSON = new ObjectMapper();
    private static final BlockingQueue<JsonNode> replies = new LinkedBlockingQueue<>(32);
    private static PrintStream protocol;
    private static String mode;
    private static int apiPort;
    private static ApiConfiguration apiConfiguration;
    private static volatile boolean apiConfigured;
    private static volatile boolean busy;
    private static volatile Window suppressed;
    private static volatile Login login;
    private static volatile AuthPrompt authPrompt;
    private static volatile AuthPrompt suppressedPrompt;
    private static boolean rejectedCredentials;
    private static String retryReason = "", retryMessage = "";
    private static boolean recoveryAttempted;
    private static Path settingsDirectory;
    private static volatile String status = "starting";
    private static boolean diagnostics;
    private static volatile boolean watchingStartup;
    private static volatile String phase = "waiting_login_window", ui = "no_window";
    private static volatile String configurationStage = "waiting_gateway_window";
    private static String reportedPhase, reportedUi, reportedIssue;
    private static final ExecutorService worker = Executors.newSingleThreadExecutor(r -> {
        Thread t = new Thread(r, "zond-gateway-login"); t.setDaemon(true); return t;
    });

    public static void premain(String options) throws Exception {
        String[] parts = options.split(":");
        if (parts.length != 2 || !Set.of("paper", "live").contains(parts[0])) throw new IllegalArgumentException("expected mode:port");
        mode = parts[0]; apiPort = Integer.parseInt(parts[1]);
        if (apiPort < 1 || apiPort > 65535) throw new IllegalArgumentException("invalid API port");
        apiConfiguration = new ApiConfiguration(apiPort);
        String settings = System.getProperty("folio.gateway.settings");
        settingsDirectory = settings == null ? null : Path.of(settings);
        InputStream incoming = System.in;
        protocol = System.out;
        System.setIn(InputStream.nullInputStream());
        System.setOut(new PrintStream(OutputStream.nullOutputStream()));
        System.setErr(new PrintStream(OutputStream.nullOutputStream()));
        Thread reader = new Thread(() -> {
            try (BufferedReader lines = new BufferedReader(new InputStreamReader(incoming, StandardCharsets.UTF_8))) {
                while (true) {
                    // Broker replies contain at most 16 bounded answer fields.
                    StringBuilder line = new StringBuilder();
                    int c;
                    while ((c = lines.read()) != '\n') {
                        if (c == -1 || line.length() >= 1024 * 1024) throw new IOException("protocol closed");
                        line.append((char)c);
                    }
                    JsonNode message = JSON.readTree(line.toString());
                    if (message.path("type").asText().equals("retry")) { suppressed = null; suppressedPrompt = null; }
                    else { replies.put(message); }
                }
            } catch (Exception ignored) { Runtime.getRuntime().halt(1); }
        }, "zond-gateway-protocol");
        reader.setDaemon(true); reader.start();
        worker.submit(() -> {
            try {
                JsonNode ready = replies.take();
                if (!ready.path("type").asText().equals("ready") || ready.path("version").asInt() != 1) throw new IOException("unsupported broker");
                diagnostics = ready.path("diagnostics").asBoolean(false);
                diagnose("waiting_login_window");
                SwingUtilities.invokeLater(() -> new javax.swing.Timer(500, event -> scan()).start());
            } catch (Exception ignored) { Runtime.getRuntime().halt(1); }
        });
    }

    private record Login(Window window, JTextField username, JPasswordField password, AbstractButton submit) {}

    private static List<Component> components(Container root) {
        List<Component> result = new ArrayList<>();
        for (Component c : root.getComponents()) {
            if (!c.isVisible()) continue;
            result.add(c);
            if (c instanceof Container child) result.addAll(components(child));
        }
        return result;
    }

    private static Login findLogin() {
        for (Window window : Window.getWindows()) {
            if (!window.isShowing()) continue;
            String title = window instanceof JFrame f ? f.getTitle() : window instanceof JDialog d ? d.getTitle() : "";
            if (!Set.of("Login", "New Login", "IB Gateway", "IBKR Gateway").contains(title)) continue;
            List<Component> children = components(window);
            AbstractButton apiButton = children.stream().filter(c -> c instanceof AbstractButton b && "IB API".equals(b.getText())).map(c -> (AbstractButton)c).findFirst().orElse(null);
            if (apiButton != null && !apiButton.isSelected()) { apiButton.doClick(); return null; }
            AbstractButton modeButton = children.stream().filter(c -> c instanceof AbstractButton b && (mode.equals("paper") ? "Paper Trading" : "Live Trading").equals(b.getText())).map(c -> (AbstractButton)c).findFirst().orElse(null);
            if (modeButton != null && !modeButton.isSelected()) { modeButton.doClick(); return null; }
            List<JPasswordField> passwords = children.stream().filter(c -> c instanceof JPasswordField && c.isEnabled()).map(c -> (JPasswordField)c).toList();
            List<JTextField> names = children.stream().filter(c -> c instanceof JTextField && !(c instanceof JPasswordField) && c.isEnabled() && ((JTextField)c).isEditable()).map(c -> (JTextField)c).toList();
            if (passwords.size() != 1 || names.size() != 1) continue;
            String expected = mode.equals("paper") ? "Paper Log In" : "Log In";
            AbstractButton submit = children.stream().filter(c -> c instanceof AbstractButton b && expected.equals(b.getText())).map(c -> (AbstractButton)c).findFirst().orElse(null);
            if (submit != null) return new Login(window, names.get(0), passwords.get(0), submit);
        }
        return null;
    }

    private static void scan() {
        login = findLogin();
        authPrompt = AuthPrompt.find(apiConfiguration, login == null ? null : login.window());
        if (login != null) {
            apiConfiguration.reset(); apiConfigured = false;
        } else if (authPrompt == null) {
            try {
                apiConfigured = apiConfiguration.tick();
                configurationStage = apiConfiguration.stage();
            }
            catch (RuntimeException ignored) {
                apiConfigured = false;
                configurationStage = "api_settings_error";
            }
        }
        observe();
        if (busy) return;
        Login found = login;
        if (authPrompt != null && !authPrompt.same(suppressedPrompt)) {
            busy = true;
            worker.submit(() -> {
                try { if (!completeLogin()) suppressedPrompt = authPrompt; }
                catch (Exception ignored) {
                    suppressedPrompt = authPrompt;
                    try { diagnose("login_error"); setStatus("failed"); } catch (Exception ignoredAgain) {}
                }
                finally { watchingStartup = false; busy = false; }
            });
        } else if (authPrompt == null && found != null && found.window() != suppressed) {
            suppressedPrompt = null;
            busy = true;
            worker.submit(() -> authenticate(found));
        } else if (authPrompt == null && found == null) {
            suppressed = null;
            busy = true;
            worker.submit(() -> {
                try {
                    boolean ready = apiReady();
                    diagnose(ready ? "ready" : startupStage());
                    setStatus(ready ? "ready" : "unavailable");
                }
                catch (Exception ignored) { Runtime.getRuntime().halt(1); }
                finally { busy = false; }
            });
        }
    }

    private static String startupStage() {
        return authPrompt != null ? authPrompt.supported() ? "waiting_auth_input" : "unsupported_auth_prompt"
            : login != null ? "waiting_login_completion"
            : apiConfigured ? "waiting_api_handshake" : configurationStage;
    }

    private static void observe() {
        boolean visible = false, modal = false;
        for (Window window : Window.getWindows()) {
            if (!window.isShowing()) continue;
            visible = true;
            if (window instanceof JDialog dialog && dialog.isModal() && !apiConfiguration.owns(window)) modal = true;
        }
        ui = modal ? "modal_dialog" : login != null ? "login_form" : visible ? "window" : "no_window";
        try { diagnose(watchingStartup ? startupStage() : phase); }
        catch (IOException ignored) { Runtime.getRuntime().halt(1); }
    }

    private static synchronized void diagnose(String next) throws IOException {
        AuthPrompt prompt = authPrompt;
        diagnose(next, next.equals("unsupported_auth_prompt") && prompt != null ? prompt.issue() : "none");
    }

    private static synchronized void diagnose(String next, String issue) throws IOException {
        phase = next;
        if (!diagnostics || (next.equals(reportedPhase) && ui.equals(reportedUi) && issue.equals(reportedIssue))) return;
        // Folio opts into one-way, fixed-vocabulary diagnostics. Never send UI text or values.
        String observedUi = ui;
        send(JSON.createObjectNode().put("method", "diagnostic").put("stage", next)
            .put("ui", observedUi).put("prompt_issue", issue));
        reportedPhase = next; reportedUi = observedUi; reportedIssue = issue;
    }

    private static synchronized void send(ObjectNode message) throws IOException {
        protocol.println(JSON.writeValueAsString(message));
        protocol.flush();
        if (protocol.checkError()) throw new IOException("broker closed");
    }

    private static JsonNode receive(String expected) throws Exception {
        while (true) {
            JsonNode message = replies.take();
            String type = message.path("type").asText();
            if (type.equals("error")) throw new IOException("broker rejected request");
            if (type.equals(expected)) return message;
        }
    }

    private static void setStatus(String next) throws Exception {
        if (next.equals(status)) return;
        send(JSON.createObjectNode().put("method", "status").put("state", next));
        receive("recorded"); status = next;
    }

    private static void result(String id, String outcome) throws Exception {
        if (id == null) return;
        send(JSON.createObjectNode().put("method", "result").put("challenge_id", id).put("outcome", outcome));
        receive("recorded");
    }

    private static ObjectNode localCredentials() throws Exception {
        String file = System.getProperty("folio.credentials.file");
        if (file == null) return JSON.createObjectNode();
        Process reader = new ProcessBuilder(System.getProperty("folio.credentials.python", "python3"),
            System.getProperty("folio.credentials.reader"), file)
            .redirectError(ProcessBuilder.Redirect.DISCARD).start();
        try {
            reader.getOutputStream().close();
            byte[] data = reader.getInputStream().readNBytes(65537);
            try {
                if (!reader.waitFor(10, TimeUnit.SECONDS) || reader.exitValue() != 0 || data.length > 65536)
                    throw new IOException("cannot read local credentials");
                return (ObjectNode)JSON.readTree(data);
            } finally { Arrays.fill(data, (byte)0); }
        } finally { reader.destroyForcibly(); }
    }

    private static void authenticate(Login target) {
        String id = null;
        boolean answered = false;
        ObjectNode values = null;
        try {
            watchingStartup = false;
            diagnose("reading_credentials");
            // Once rejected, never silently reuse credentials from the local file in this process.
            values = rejectedCredentials ? JSON.createObjectNode() : localCredentials();
            ObjectNode request = JSON.createObjectNode().put("method", "challenge").put("retry_credentials", rejectedCredentials)
                .put("retry_reason", retryReason).put("retry_message", retryMessage)
                .put("prompt", credentialPrompt());
            var fields = request.putArray("fields");
            if (!values.hasNonNull("username")) fields.add(JSON.createObjectNode().put("id", "username").put("label", "IBKR username").put("kind", "text"));
            if (!values.hasNonNull("password")) fields.add(JSON.createObjectNode().put("id", "password").put("label", "IBKR password").put("kind", "secret"));
            request.putObject("context").put("application", "IB Gateway").put("mode", mode)
                .put("api_port", apiPort).put("read_only_api", true);
            if (!fields.isEmpty()) {
                diagnose("waiting_credentials");
                send(request);
                id = receive("opened").path("challenge_id").asText();
                JsonNode answer;
                boolean withdrawing = false;
                while (true) {
                    answer = replies.poll(500, TimeUnit.MILLISECONDS);
                    if (answer != null && answer.path("type").asText().equals("error")) throw new IOException("broker rejected request");
                    if (answer != null && answer.path("type").asText().equals("answered")) break;
                    if (!withdrawing && (login == null || login.window() != target.window() || authPrompt != null)) {
                        send(JSON.createObjectNode().put("method", "withdraw").put("challenge_id", id));
                        withdrawing = true;
                    }
                }
                if (!id.equals(answer.path("challenge_id").asText())) throw new IOException("unexpected answer");
                JsonNode supplied = answer.path("values");
                if (withdrawing) {
                    receive("recorded");
                    if (supplied.isObject()) ((ObjectNode)supplied).removeAll();
                    return;
                }
                if (!supplied.isObject()) { diagnose("credentials_declined"); suppressed = target.window(); return; }
                answered = true;
                try {
                    if (login == null || login.window() != target.window()) {
                        result(id, "cancelled"); return;
                    }
                    for (JsonNode field : fields) {
                        String name = field.path("id").asText();
                        values.put(name, supplied.path(name).asText());
                    }
                } finally { ((ObjectNode)supplied).removeAll(); }
            }
            // Re-check the exact controls on the EDT before delivering any secrets.
            boolean[] submitted = {false};
            ObjectNode credentials = values;
            diagnose("submitting_credentials");
            SwingUtilities.invokeAndWait(() -> {
                Login current = findLogin();
                if (current == null || current.window() != target.window() || current.password() != target.password()) return;
                if (AuthPrompt.find(apiConfiguration, current.window()) != null) return;
                current.username().setText(credentials.path("username").asText());
                current.password().setText(credentials.path("password").asText());
                if (current.submit().isEnabled()) {
                    // Do not wait inside a login callback that opens a modal authentication dialog.
                    SwingUtilities.invokeLater(current.submit()::doClick); submitted[0] = true;
                }
            });
            values.removeAll();
            if (!submitted[0]) { diagnose("login_not_submitted"); result(id, "failed"); setStatus("failed"); suppressed = target.window(); return; }
            diagnose("credentials_submitted");
            // Each form records delivery, leaving the channel free for follow-up authentication.
            result(id, "succeeded"); id = null;
            setStatus("working");
            if (!completeLogin()) { suppressed = target.window(); suppressedPrompt = authPrompt; }
        } catch (Exception ignored) {
            // Neither application errors nor credential values go to logs or stdout.
            if (answered && id != null) {
                try { result(id, "failed"); } catch (Exception ignoredAgain) {}
            }
            watchingStartup = false;
            try { diagnose("login_error"); setStatus("failed"); } catch (Exception ignoredAgain) {}
            suppressed = target.window();
        } finally {
            if (values != null) values.removeAll();
            watchingStartup = false;
            SwingUtilities.invokeLater(() -> target.password().setText(""));
            busy = false;
        }
    }

    private static boolean completeLogin() throws Exception {
        watchingStartup = true;
        setStatus("working");
        long deadline = System.nanoTime() + TimeUnit.MINUTES.toNanos(5);
        AuthPrompt handled = null;
        AuthPrompt retryPrompt = null;
        String reason = "";
        while (System.nanoTime() < deadline) {
            AuthPrompt prompt = authPrompt;
            if (prompt != null && !prompt.supported()) {
                watchingStartup = false;
                diagnose("unsupported_auth_prompt", prompt.issue()); setStatus("failed"); return false;
            }
            if (prompt == null) {
                handled = null;
                if (retryPrompt != null && login != null) {
                    prepareRetry(reason, retryPrompt);
                    suppressed = null;
                    watchingStartup = false;
                    return true;
                }
            }
            else if (prompt.actionable() && !prompt.same(handled)) {
                boolean[] recovering = {false};
                if (!recoveryAttempted) SwingUtilities.invokeAndWait(() -> {
                    recovering[0] = prompt.recoverSettings(apiConfiguration,
                        login == null ? null : login.window(), settingsDirectory);
                });
                if (recovering[0]) {
                    recoveryAttempted = true;
                    diagnose("recovering_settings");
                } else if (login != null && prompt.credentialsRejected()) {
                    boolean[] dismissed = {false};
                    SwingUtilities.invokeAndWait(() -> {
                        Login current = login;
                        if (current != null) dismissed[0] = prompt.dismissCredentialError(apiConfiguration, current.window());
                    });
                    if (!dismissed[0]) { Thread.sleep(200); continue; }
                    retryPrompt = prompt;
                    reason = "credentials_rejected";
                    diagnose("credentials_rejected");
                } else {
                    PromptResult result = answerPrompt(prompt);
                    if (result == PromptResult.STOP) return false;
                    if (result == PromptResult.RETRY_LOGIN) {
                        retryPrompt = prompt;
                        reason = "authentication_incomplete";
                    }
                }
                // If recovery leaves the dialog open, offer it for review instead of retrying.
                handled = recovering[0] ? null : prompt;
            }
            if (authPrompt == null && login == null && apiReady()) {
                retryReason = ""; retryMessage = "";
                watchingStartup = false; diagnose("ready"); setStatus("ready"); return true;
            }
            Thread.sleep(200);
        }
        watchingStartup = false; diagnose("login_timeout"); setStatus("failed"); return false;
    }

    private static void prepareRetry(String reason, AuthPrompt prompt) {
        rejectedCredentials = true;
        retryReason = reason;
        // Keep prior error text on the private form, bounded independently of Gateway's UI.
        int length = prompt.message.codePointCount(0, prompt.message.length());
        retryMessage = prompt.message.substring(0, prompt.message.offsetByCodePoints(0, Math.min(length, 600)))
            + (length > 600 ? "…" : "");
    }

    private static String credentialPrompt() {
        String retry = switch (retryReason) {
            case "credentials_rejected" -> "IBKR rejected the username or password. Check the username and Caps Lock; passwords are case sensitive. ";
            case "authentication_incomplete" -> "The previous sign-in did not complete and Gateway returned to login. Resolve the Gateway message below before retrying. ";
            default -> "";
        };
        if (rejectedCredentials) retry += "Enter credentials to try again, or reject this form to stop. "
            + "Previously used credentials will not be sent automatically. Answers are not saved to .env.local.\n\n";
        return retry + "Sign in to IB Gateway (" + mode + "). Approve IBKR Mobile authentication when prompted."
            + (retryMessage.isEmpty() ? "" : "\n\nPrevious Gateway message:\n" + retryMessage);
    }

    private enum PromptResult { STOP, CONTINUE, RETRY_LOGIN }

    private static PromptResult answerPrompt(AuthPrompt target) throws Exception {
        boolean[] current = {false};
        SwingUtilities.invokeAndWait(() -> current[0] = target.current(apiConfiguration,
            login == null ? null : login.window()));
        if (!current[0]) return PromptResult.CONTINUE;
        diagnose("waiting_auth_input");
        send(target.request);
        String id = receive("opened").path("challenge_id").asText();
        boolean withdrawing = false;
        JsonNode answer;
        while (true) {
            answer = replies.poll(200, TimeUnit.MILLISECONDS);
            if (answer != null && answer.path("type").asText().equals("error")) throw new IOException("broker rejected request");
            if (answer != null && answer.path("type").asText().equals("answered")) break;
            if (!withdrawing && !target.same(authPrompt)) {
                send(JSON.createObjectNode().put("method", "withdraw").put("challenge_id", id));
                withdrawing = true;
            }
        }
        if (!id.equals(answer.path("challenge_id").asText())) throw new IOException("unexpected answer");
        JsonNode supplied = answer.path("values");
        if (withdrawing) {
            // The withdrawal acknowledgement belongs to this step, not the next form's result.
            receive("recorded");
            if (supplied.isObject()) ((ObjectNode)supplied).removeAll();
            return PromptResult.CONTINUE;
        }
        if (!supplied.isObject()) {
            watchingStartup = false; diagnose("auth_input_declined"); setStatus("failed"); return PromptResult.STOP;
        }
        boolean[] applied = {false};
        boolean[] stillCurrent = {false};
        boolean retry = target.returnsToLogin((ObjectNode)supplied);
        try {
            diagnose("submitting_auth_input");
            SwingUtilities.invokeAndWait(() -> {
                stillCurrent[0] = target.current(apiConfiguration, login == null ? null : login.window());
                if (stillCurrent[0]) {
                    applied[0] = target.apply((ObjectNode)supplied);
                    stillCurrent[0] = target.current(apiConfiguration, login == null ? null : login.window());
                }
            });
        } finally { ((ObjectNode)supplied).removeAll(); }
        result(id, applied[0] ? "succeeded" : "cancelled");
        // The periodic scan can still hold the old snapshot after controls change on the EDT.
        if (!applied[0] && stillCurrent[0]) {
            watchingStartup = false; diagnose("auth_input_not_submitted"); setStatus("failed"); return PromptResult.STOP;
        }
        diagnose(applied[0] ? "auth_input_submitted" : "auth_prompt_changed");
        return applied[0] && retry ? PromptResult.RETRY_LOGIN : PromptResult.CONTINUE;
    }

    private static boolean apiReady() {
        if (!apiConfigured) return false;
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress(InetAddress.getLoopbackAddress(), apiPort), 500);
            socket.setSoTimeout(500);
            DataOutputStream out = new DataOutputStream(socket.getOutputStream());
            byte[] version = "v100..178".getBytes(StandardCharsets.US_ASCII);
            out.write(new byte[]{'A','P','I',0}); out.writeInt(version.length); out.write(version); out.flush();
            DataInputStream in = new DataInputStream(socket.getInputStream());
            int size = in.readInt();
            if (size < 4 || size > 4096) return false;
            String[] response = new String(in.readNBytes(size), StandardCharsets.US_ASCII).split("\u0000");
            return response.length >= 2 && Integer.parseInt(response[0]) >= 100;
        } catch (Exception ignored) { return false; }
    }
}
