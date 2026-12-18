package zond.ibgateway;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.awt.*;
import java.io.*;
import java.nio.file.*;
import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import javax.swing.*;
import javax.swing.event.HyperlinkEvent;
import javax.swing.text.JTextComponent;
import javax.swing.text.html.*;

/** A bounded snapshot of a Gateway dialog, with explicit handling for known acknowledgments. */
final class AuthPrompt {
    private static final ObjectMapper JSON = new ObjectMapper();
    final Window window;
    final ObjectNode request;
    private final List<JTextField> inputs = new ArrayList<>();
    private final List<JComboBox<?>> selections = new ArrayList<>();
    private final List<JCheckBox> checkboxes = new ArrayList<>();
    private final List<Action> actions = new ArrayList<>();
    private final List<Component> identity;
    private final Action codeSubmit;
    final String message;
    private String issue = "none";

    private record Action(Component control, String label, String href) {
        void click() {
            if (control instanceof AbstractButton button) button.doClick();
            else if (control instanceof JEditorPane pane) {
                var event = new HyperlinkEvent(pane, HyperlinkEvent.EventType.ACTIVATED, null, href);
                for (var listener : pane.getHyperlinkListeners()) listener.hyperlinkUpdate(event);
            }
        }
    }

    static AuthPrompt find(ApiConfiguration configuration, Window login) {
        Window top = null;
        for (Window window : Window.getWindows()) {
            if (!window.isShowing() || !(window instanceof JDialog) || window == login
                || configuration.owns(window)) continue;
            if (top == null || ownedBy(window, top)) top = window;
            else if (!ownedBy(top, window)) return unsupported(window);
        }
        return top == null ? null : new AuthPrompt(top);
    }

    private static boolean ownedBy(Window window, Window owner) {
        for (Window w = window.getOwner(); w != null; w = w.getOwner()) if (w == owner) return true;
        return false;
    }

    private static AuthPrompt unsupported(Window window) {
        AuthPrompt result = new AuthPrompt(window); result.issue = "multiple_dialogs"; return result;
    }

    private static List<Component> children(Container root) {
        List<Component> result = new ArrayList<>();
        for (Component c : root.getComponents()) {
            if (!c.isVisible()) continue;
            result.add(c);
            // Combo boxes own editor/buttons that are implementation details.
            if (c instanceof Container child && !(c instanceof JComboBox<?>)) result.addAll(children(child));
        }
        return result;
    }

    private static String plain(String value) {
        if (value == null) return "";
        if (value.toLowerCase(java.util.Locale.ROOT).contains("<html")) {
            StringBuilder result = new StringBuilder();
            try {
                new javax.swing.text.html.parser.ParserDelegator().parse(new StringReader(value),
                    new HTMLEditorKit.ParserCallback() {
                        public void handleText(char[] text, int position) { result.append(text).append(' '); }
                    }, true);
                value = result.toString();
            } catch (IOException ignored) { return ""; }
        }
        return value.replaceAll("[\\p{Cntrl}\\s]+", " ").trim();
    }

    private static String label(Component control, List<Component> children, String fallback) {
        for (Component c : children) {
            if (c instanceof JLabel l && l.getLabelFor() == control && !plain(l.getText()).isEmpty())
                return plain(l.getText());
        }
        return fallback;
    }

    AuthPrompt(Window window) {
        this.window = window;
        identity = children(window);
        var text = new LinkedHashSet<String>();
        if (window instanceof JDialog dialog) text.add(plain(dialog.getTitle()));
        for (Component c : identity) {
            if (c instanceof JLabel l) text.add(plain(l.getText()));
            // Never copy editable control values (including a previously entered code).
            if (c instanceof JTextComponent t && !t.isEditable() && !(t instanceof JPasswordField)) {
                try { text.add(plain(t.getDocument().getText(0, t.getDocument().getLength()))); }
                catch (javax.swing.text.BadLocationException ignored) { issue = "unreadable_text"; }
            }
            if (c instanceof JTextField f && f.isEditable()) inputs.add(f);
            if (c instanceof JComboBox<?> box) {
                if (box.isEditable()) issue = "editable_choice";
                selections.add(box);
            }
            if (c instanceof JButton b && !plain(b.getText()).isEmpty()
                && !plain(b.getText()).equalsIgnoreCase("Help"))
                actions.add(new Action(b, plain(b.getText()), null));
            // A radio button changes the authentication method; make that a separate reviewed step.
            if (c instanceof JRadioButton b && !b.isSelected() && b.isEnabled())
                actions.add(new Action(b, plain(b.getText()), null));
            if (c instanceof JCheckBox box) checkboxes.add(box);
            if (c instanceof JList<?>) issue = "list";
            if (c instanceof JTree) issue = "tree";
            if (c instanceof JTable) issue = "table";
            if (c instanceof JTextArea t && t.isEditable()) issue = "editable_multiline_input";
            if (c instanceof JEditorPane pane && pane.getDocument() instanceof HTMLDocument doc
                && pane.getHyperlinkListeners().length > 0) {
                for (var link = doc.getIterator(HTML.Tag.A); link.isValid(); link.next()) {
                    Object href = link.getAttributes().getAttribute(HTML.Attribute.HREF);
                    if (href == null) continue;
                    try {
                        String name = plain(doc.getText(link.getStartOffset(), link.getEndOffset() - link.getStartOffset()));
                        if (!name.isEmpty() && !name.equalsIgnoreCase("Help"))
                            actions.add(new Action(pane, linkLabel(name, href.toString()), href.toString()));
                    } catch (javax.swing.text.BadLocationException ignored) { issue = "unreadable_text"; }
                }
            }
        }
        // Gateway's look and feel can repeat its branding inside the dialog chrome.
        message = plain(String.join(" ", text.stream().filter(value ->
            !value.equalsIgnoreCase("IBKR Gateway") && !value.equalsIgnoreCase("IB Gateway")).toList()));
        codeSubmit = mobileCodeSubmission(text);
        String guidance = codeSubmit != null
            ? "Enter the code from your mobile authenticator. Submitting this form sends the code to IBKR. "
                + "Reject the form to stop this sign-in attempt."
            : failureGuidance();
        if (guidance.isEmpty()) guidance = "Choose the action to perform in Gateway. "
            + "If Gateway is waiting for IBKR Mobile, approve in that app; this form closes when Gateway continues.";
        if (codeSubmit == null && !inputs.isEmpty()) guidance +=
            " Leave response fields empty when choosing Cancel or changing authentication method.";
        if (!selections.isEmpty() || !checkboxes.isEmpty()) guidance +=
            " Changing an option shows the updated dialog before continuing.";
        String prompt = String.join("\n", text.stream().filter(value -> !value.isEmpty()).toList())
            + "\n\n" + guidance;
        request = JSON.createObjectNode().put("method", "challenge").put("prompt", prompt);
        request.putObject("context").put("step", "gateway_dialog");
        var fields = request.putArray("fields");
        if (inputs.size() > 4 || selections.size() + checkboxes.size() > 4 || actions.size() > 32) issue = "control_limit";
        if (prompt.getBytes(java.nio.charset.StandardCharsets.UTF_8).length > 4096) issue = "text_limit";
        for (int i = 0; i < inputs.size(); i++) {
            String name = codeSubmit != null ? "Mobile authenticator code"
                : label(inputs.get(i), identity, "Authentication response " + (i + 1));
            if (name.getBytes(java.nio.charset.StandardCharsets.UTF_8).length > 200) issue = "text_limit";
            fields.addObject().put("id", "auth_input_" + (i + 1)).put("label", name)
                .put("kind", "secret").put("required", codeSubmit != null);
        }
        for (int i = 0; i < selections.size(); i++) {
            JComboBox<?> box = selections.get(i);
            var field = fields.addObject().put("id", "auth_choice_" + (i + 1))
                .put("label", label(box, identity, "Gateway option " + (i + 1)))
                .put("kind", "choice").put("selected_index", box.getSelectedIndex());
            var choices = field.putArray("choices");
            if (box.getItemCount() == 0 || box.getItemCount() > 32) issue = "choice_limit";
            for (int j = 0; j < box.getItemCount(); j++) choices.add((j + 1) + ": " + plain(String.valueOf(box.getItemAt(j))));
        }
        for (int i = 0; i < checkboxes.size(); i++) {
            JCheckBox box = checkboxes.get(i);
            String name = plain(box.getText());
            if (name.isEmpty()) name = label(box, identity, "Checkbox " + (i + 1));
            var field = fields.addObject().put("id", "auth_choice_" + (selections.size() + i + 1))
                .put("label", name + " (currently " + (box.isSelected() ? "checked" : "unchecked")
                    + (box.isEnabled() ? ")" : "; disabled)"))
                .put("kind", "choice").put("selected_index", box.isEnabled() && box.isSelected() ? 1 : 0);
            var choices = field.putArray("choices");
            if (box.isEnabled()) choices.add("Unchecked").add("Checked");
            else choices.add(box.isSelected() ? "Checked" : "Unchecked");
        }
        if (!actions.isEmpty() && codeSubmit == null) {
            var choices = fields.addObject().put("id", "auth_action").put("label", "Gateway action")
                .put("kind", "choice").putArray("choices");
            for (int i = 0; i < actions.size(); i++) choices.add((i + 1) + ": " + actions.get(i).label());
        }
        for (JsonNode field : fields) {
            if (field.path("label").asText().getBytes(java.nio.charset.StandardCharsets.UTF_8).length > 200) issue = "text_limit";
            for (JsonNode choice : field.path("choices")) {
                if (choice.asText().getBytes(java.nio.charset.StandardCharsets.UTF_8).length > 1024) issue = "text_limit";
            }
        }
        if (request.toString().getBytes(java.nio.charset.StandardCharsets.UTF_8).length > 60000) issue = "text_limit";
    }

    // Fixed vocabulary only: these values may appear in ordinary logs and read errors.
    String issue() { return issue; }
    boolean supported() { return issue.equals("none"); }
    boolean actionable() { return supported() && !actions.isEmpty(); }

    private static String linkLabel(String label, String href) {
        // Gateway uses identical "here" labels for different recovery routes.
        return switch (href) {
            case "#pass_reset" -> "Retrieve username or reset password";
            case "#account_status" -> "Continue or check account application";
            case "#change_pass" -> "Change expired password in Account Management";
            default -> label;
        };
    }

    private String failureGuidance() {
        String lower = message.toLowerCase(java.util.Locale.ROOT);
        if (lower.contains("locked out") || lower.contains("too many failed login attempts"))
            return "IBKR has restricted sign-in after failed attempts. Follow the wait or account-recovery "
                + "instructions above before retrying. Reject this form to stop the attempt.";
        if (lower.contains("password has expired"))
            return "Reset the expired password using IBKR's account-recovery instructions before signing in again. "
                + "Reject this form to stop the attempt.";
        if (loginFailed()) return "Sign-in did not complete. Review the Gateway message above, then choose a recovery action. "
            + "If Gateway returns to login, Folio will ask for credentials again. Reject this form to stop the attempt.";
        return "";
    }

    boolean loginFailed() {
        if (!(window instanceof JDialog dialog)) return false;
        String title = plain(dialog.getTitle()).toLowerCase(java.util.Locale.ROOT);
        String lower = message.toLowerCase(java.util.Locale.ROOT);
        return java.util.Set.of("unrecognized username or password", "invalid username or password",
            "login failed", "authentication failed", "error during authentication",
            "connection to server failed").contains(title)
            || lower.contains("locked out") || lower.contains("too many failed login attempts")
            || lower.contains("password has expired");
    }

    boolean returnsToLogin(ObjectNode values) {
        if (loginFailed()) return true;
        if (codeSubmit != null) return false;
        String selected = values.path("auth_action").asText();
        for (int i = 0; i < actions.size(); i++) {
            Action action = actions.get(i);
            if (selected.equals((i + 1) + ": " + action.label()) && action.href() == null
                && java.util.Set.of("Cancel", "No", "Back").contains(action.label())) return true;
        }
        return false;
    }

    private Action mobileCodeSubmission(java.util.Set<String> text) {
        if (!supported() || inputs.size() != 1 || !selections.isEmpty() || actions.size() != 2
            || !(window instanceof JDialog dialog)
            || !plain(dialog.getTitle()).equals("Second Factor Authentication")
            || !text.contains("Enter Mobile Authenticator app code")) return null;
        if (identity.stream().anyMatch(c -> c instanceof AbstractButton && !(c instanceof JButton))) return null;
        Action submit = null;
        boolean cancel = false;
        for (Action action : actions) {
            if (!(action.control() instanceof JButton) || action.href() != null) return null;
            if (action.label().equals("OK") && submit == null) submit = action;
            else if (action.label().equals("Cancel") && !cancel) cancel = true;
            else return null;
        }
        return cancel ? submit : null;
    }

    private Action credentialErrorAcknowledgment() {
        if (!supported() || !inputs.isEmpty() || !selections.isEmpty()
            || !(window instanceof JDialog dialog)
            || !plain(dialog.getTitle()).equalsIgnoreCase("Unrecognized Username or Password")) return null;
        if (identity.stream().anyMatch(c -> c instanceof AbstractButton && !(c instanceof JButton))) return null;
        var buttons = actions.stream().filter(action -> action.href() == null).toList();
        if (buttons.size() != 1 || !(buttons.get(0).control() instanceof JButton)
            || !buttons.get(0).label().equals("OK")) return null;
        return buttons.get(0);
    }

    boolean credentialsRejected() { return credentialErrorAcknowledgment() != null; }

    private Action settingsRecovery(Path settingsDirectory) {
        if (settingsDirectory == null || !supported() || !inputs.isEmpty()
            || selections.size() != 1 || checkboxes.size() != 1 || actions.size() != 2
            || !(window instanceof JDialog dialog)
            || !plain(checkboxes.get(0).getText()).equals("Don't display this message again.")) return null;
        // Gateway can put the choices in a JOptionPane with no native window title.
        String title = plain(dialog.getTitle());
        JComboBox<?> backups = selections.get(0);
        if (title.isEmpty()) {
            if (SwingUtilities.getAncestorOfClass(JOptionPane.class, backups) == null) return null;
        } else if (!java.util.Set.of("IB Gateway", "IBKR Gateway").contains(title)) return null;
        if (identity.stream().anyMatch(c -> c instanceof AbstractButton
            && !(c instanceof JButton) && !(c instanceof JCheckBox))) return null;
        Action no = null;
        boolean yes = false;
        for (Action action : actions) {
            if (!(action.control() instanceof JButton) || action.href() != null
                || !action.control().isEnabled()) return null;
            if (action.label().equals("No") && no == null) no = action;
            else if (action.label().equals("Yes") && !yes) yes = true;
            else return null;
        }
        if (!yes || no == null || !checkboxes.get(0).isEnabled()) return null;
        String prefix = "We are having trouble loading your settings, they may be corrupted. File does not exist ";
        String suffix = " Would you like to try recovering them from the backup settings below?";
        if (!message.startsWith(prefix) || !message.endsWith(suffix)) return null;
        if (!backups.isEnabled() || backups.getItemCount() == 0
            || !String.valueOf(backups.getItemAt(backups.getItemCount() - 1)).equals("Reset Default Settings")) return null;
        for (int i = 0; i < backups.getItemCount() - 1; i++)
            if (!String.valueOf(backups.getItemAt(i)).matches("ibg\\.[A-Za-z0-9_-]+\\.xml")) return null;
        try {
            Path missing = Path.of(message.substring(prefix.length(), message.length() - suffix.length()));
            if (!missing.isAbsolute() || !missing.equals(missing.normalize())
                || !missing.getFileName().toString().equals("ibg.xml")
                || Files.exists(missing, LinkOption.NOFOLLOW_LINKS)) return null;
            Path parent = missing.getParent().toRealPath();
            if (!parent.startsWith(settingsDirectory.toRealPath())) return null;
        } catch (IOException | InvalidPathException ignored) { return null; }
        return no;
    }

    boolean recoverSettings(ApiConfiguration configuration, Window login, Path settingsDirectory) {
        Action action = settingsRecovery(settingsDirectory);
        if (action == null || !current(configuration, login)) return false;
        SwingUtilities.invokeLater(() -> {
            if (!current(configuration, login) || settingsRecovery(settingsDirectory) == null) return;
            JComboBox<?> backups = selections.get(0);
            backups.setSelectedIndex(backups.getItemCount() - 1);
            AuthPrompt updated = new AuthPrompt(window);
            if (!identity.equals(updated.identity) || !message.equals(updated.message)
                || !updated.current(configuration, login) || updated.settingsRecovery(settingsDirectory) == null) return;
            if (checkboxes.get(0).isSelected()) checkboxes.get(0).doClick();
            updated = new AuthPrompt(window);
            // Selection callbacks may replace the dialog or its controls; never click a stale action.
            if (identity.equals(updated.identity) && message.equals(updated.message)
                && updated.current(configuration, login) && updated.settingsRecovery(settingsDirectory) != null
                && backups.getSelectedIndex() == backups.getItemCount() - 1 && !checkboxes.get(0).isSelected()) action.click();
        });
        return true;
    }

    boolean dismissCredentialError(ApiConfiguration configuration, Window login) {
        Action action = credentialErrorAcknowledgment();
        if (action == null || !current(configuration, login)
            || !action.control().isEnabled()) return false;
        // Only acknowledge this exact error. Recovery links and other dialogs remain explicit.
        SwingUtilities.invokeLater(() -> {
            if (current(configuration, login) && action.control().isEnabled()) action.click();
        });
        return true;
    }

    boolean same(AuthPrompt other) {
        return other != null && window == other.window && identity.equals(other.identity)
            && issue.equals(other.issue) && actions.equals(other.actions) && request.equals(other.request);
    }

    boolean current(ApiConfiguration configuration, Window login) { return same(find(configuration, login)); }

    boolean apply(ObjectNode values) {
        // Called on the EDT only after comparing the exact window, controls and prompt.
        JsonNode fields = request.path("fields");
        for (JsonNode field : fields) {
            String value = values.path(field.path("id").asText()).asText();
            if (field.path("required").asBoolean(true) && value.isEmpty()) return false;
            if (field.has("choices") && !value.isEmpty()) {
                boolean valid = false;
                for (JsonNode choice : field.path("choices")) if (choice.asText().equals(value)) valid = true;
                if (!valid) return false;
            }
        }
        for (int i = 0; i < selections.size(); i++) {
            String chosen = values.path("auth_choice_" + (i + 1)).asText();
            if (!selections.get(i).isShowing() || !selections.get(i).isEnabled()) return false;
            int index = Integer.parseInt(chosen.substring(0, chosen.indexOf(':'))) - 1;
            JComboBox<?> box = selections.get(i);
            if (index != box.getSelectedIndex()) {
                // Changing method can itself open a modal. Review its resulting controls
                // in a fresh form before delivering a code or activating another action.
                SwingUtilities.invokeLater(() -> {
                    if (window.isShowing() && same(new AuthPrompt(window)) && box.isEnabled()) box.setSelectedIndex(index);
                });
                return true;
            }
        }
        for (int i = 0; i < checkboxes.size(); i++) {
            JCheckBox box = checkboxes.get(i);
            boolean selected = values.path("auth_choice_" + (selections.size() + i + 1)).asText().equals("Checked");
            if (selected != box.isSelected()) {
                if (!box.isShowing() || !box.isEnabled()) return false;
                // Checkbox callbacks can change the dialog or open another one. Apply
                // only this reviewed change, then ask again before submitting anything.
                SwingUtilities.invokeLater(() -> {
                    if (window.isShowing() && same(new AuthPrompt(window)) && box.isEnabled()) box.doClick();
                });
                return true;
            }
        }
        if (!same(new AuthPrompt(window))) return false;
        Action action = codeSubmit;
        if (action == null) {
            String selected = values.path("auth_action").asText();
            action = actions.get(Integer.parseInt(selected.substring(0, selected.indexOf(':'))) - 1);
        }
        for (int i = 0; i < inputs.size(); i++) {
            String value = values.path("auth_input_" + (i + 1)).asText();
            if (!value.isEmpty()) {
                if (!inputs.get(i).isShowing() || !inputs.get(i).isEnabled()) return false;
                inputs.get(i).setText(value);
            }
        }
        if (!action.control().isShowing() || !action.control().isEnabled()) return false;
        // Modal callbacks may never return until a subsequent prompt is answered.
        Action selectedAction = action;
        SwingUtilities.invokeLater(() -> {
            if (window.isShowing() && same(new AuthPrompt(window)) && selectedAction.control().isEnabled()) selectedAction.click();
        });
        return true;
    }
}
