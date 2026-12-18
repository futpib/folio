import java.awt.*;
import java.nio.file.*;
import java.util.*;
import javax.swing.*;

/** Test only: replace the installed Gateway's login action, never its controls. */
public final class AuthenticationPatch {
    private static Path directory;
    private static Window login;
    private static GatewaySession settings;
    private static String savedSettings;
    private static JDialog blockedDialog;
    private static JDialog authDialog;
    private static final Set<AbstractButton> patched = Collections.newSetFromMap(new IdentityHashMap<>());

    public static void premain(String options) {
        directory = Path.of(options);
        Thread.setDefaultUncaughtExceptionHandler((thread, failure) -> failed(failure));
        SwingUtilities.invokeLater(() -> new javax.swing.Timer(50, event -> scan()).start());
    }

    private static java.util.List<Component> children(Container root) {
        var result = new ArrayList<Component>();
        for (Component child : root.getComponents()) {
            if (!child.isVisible()) continue;
            result.add(child);
            if (child instanceof Container container) result.addAll(children(container));
        }
        return result;
    }

    private static void mark(String name) throws Exception {
        Files.writeString(directory.resolve(name), "yes");
    }

    private static void failed(Throwable failure) {
        try {
            var trace = new java.io.StringWriter();
            failure.printStackTrace(new java.io.PrintWriter(trace));
            Files.writeString(directory.resolve("patch-failed"), trace.toString());
        } catch (Exception ignored) {}
    }

    private static void scan() {
        try {
            if (Files.deleteIfExists(directory.resolve("show-modal"))) {
                blockedDialog = new JDialog(login, "test-user", Dialog.ModalityType.APPLICATION_MODAL);
                blockedDialog.add(new JLabel("test-gateway-password"));
                blockedDialog.pack();
                SwingUtilities.invokeLater(() -> blockedDialog.setVisible(true));
            }
            if (Files.deleteIfExists(directory.resolve("dismiss-modal"))) blockedDialog.dispose();
            if (Files.deleteIfExists(directory.resolve("show-code"))) {
                var options = new twslaunch.jauthentication.h()
                    .a(twslaunch.jauthentication.SecurityCodeDialogType.SMS_ONE_TIME_PASSCODE);
                authDialog = twslaunch.jauthentication.bf.a(login, options);
            }
            if (authDialog instanceof twslaunch.jauthentication.bf code && "654321".equals(code.b().a()))
                mark("code-submitted");
            if (Files.deleteIfExists(directory.resolve("show-mobile-code"))) {
                var type = twslaunch.jauthentication.SecurityCodeDialogType.MOBILE_AUTH_APP;
                var options = new twslaunch.jauthentication.h().a(type)
                    .a(twslaunch.trader.common.tag.c.a("Second_Factor_Auth"));
                // Exercise the same simple code dialog and result callback used by Gateway.
                var answer = twslaunch.jauthentication.aR.a((Component)login, type.promptText(), type.helpUrl(), options);
                if (!"246810".equals(answer.a())) throw new IllegalStateException("unexpected authenticator response");
                mark("mobile-code-submitted");
            }
            if (Files.deleteIfExists(directory.resolve("show-checkbox"))) {
                // Inject the previously unsupported control after the real TOTP dialog.
                authDialog = new JDialog(login, "Follow-up choice", Dialog.ModalityType.APPLICATION_MODAL);
                JDialog dialog = authDialog;
                JPanel panel = new JPanel(); dialog.add(panel);
                JCheckBox option = new JCheckBox("Remember this choice"); panel.add(option);
                JButton next = new JButton("Continue"); next.setEnabled(false); panel.add(next);
                option.addActionListener(event -> {
                    next.setEnabled(option.isSelected());
                    try { mark("checkbox-changed"); } catch (Exception failure) { failed(failure); }
                });
                next.addActionListener(event -> {
                    try {
                        if (!option.isSelected()) throw new IllegalStateException("unreviewed checkbox");
                        mark("checkbox-confirmed"); dialog.dispose();
                    } catch (Exception failure) { failed(failure); }
                });
                dialog.pack(); SwingUtilities.invokeLater(() -> dialog.setVisible(true));
            }
            if (Files.deleteIfExists(directory.resolve("show-native-recovery"))) {
                // Use Gateway's own recovery dialog after its offline settings model is available.
                Path profile = Files.createDirectories(directory.resolve("settings/account"));
                String[] choices = {"ibg.Wed.xml", "ibg.Mon.xml", "Reset Default Settings"};
                Object result = feature.messages.aP.H.b(null, choices, "File does not exist " + profile.resolve("ibg.xml"));
                if (!"ibg.xml".equals(result)) throw new IllegalStateException("expected No on recovery dialog");
                mark("settings-recovered");
            }
            if (Files.deleteIfExists(directory.resolve("show-recovery"))) {
                Path profile = Files.createDirectories(directory.resolve("settings/account"));
                Files.writeString(profile.resolve("ibg.Fri.xml"), "test backup");
                authDialog = new JDialog(login, "IBKR Gateway", Dialog.ModalityType.APPLICATION_MODAL);
                JDialog dialog = authDialog;
                JPanel panel = new JPanel(); dialog.add(panel);
                panel.add(new JLabel("<html>We are having trouble loading your settings, they may be corrupted.<br>"
                    + "File does not exist " + profile.resolve("ibg.xml") + "<br>"
                    + "Would you like to try recovering them from the backup settings below?</html>"));
                JComboBox<String> backups = new JComboBox<>(new String[]{"ibg.Wed.xml", "ibg.Tue.xml", "ibg.Sat.xml", "ibg.Fri.xml", "Reset Default Settings"});
                panel.add(backups);
                JCheckBox suppress = new JCheckBox("Don't display this message again.", true); panel.add(suppress);
                JButton yes = new JButton("Yes"), no = new JButton("No"); panel.add(yes); panel.add(no);
                yes.addActionListener(event -> failed(new IllegalStateException("backup recovery was selected")));
                no.addActionListener(event -> {
                    try {
                        if (backups.getSelectedIndex() != 4 || suppress.isSelected())
                            throw new IllegalStateException("unexpected recovery choice");
                        mark("settings-recovered"); dialog.dispose();
                    } catch (Exception failure) { failed(failure); }
                });
                dialog.pack(); SwingUtilities.invokeLater(() -> dialog.setVisible(true));
            }
            if (Files.deleteIfExists(directory.resolve("show-conflict"))) {
                var pane = new JOptionPane("Another session is active. Continue and sign out that session?",
                    JOptionPane.QUESTION_MESSAGE, JOptionPane.YES_NO_OPTION);
                authDialog = pane.createDialog(login, "Existing session detected");
                pane.addPropertyChangeListener(JOptionPane.VALUE_PROPERTY, event -> {
                    if (Integer.valueOf(JOptionPane.YES_OPTION).equals(event.getNewValue())) {
                        try { mark("takeover-approved"); } catch (Exception failure) { failed(failure); }
                    }
                });
                SwingUtilities.invokeLater(() -> authDialog.setVisible(true));
            }
            if (Files.deleteIfExists(directory.resolve("hide-auth")) && authDialog != null) authDialog.dispose();
            if (Files.deleteIfExists(directory.resolve("reauth")) && login != null) {
                Files.deleteIfExists(directory.resolve("authenticated"));
                Files.deleteIfExists(directory.resolve("submitted"));
                if (settings != null) settings.show(false);
                login.setVisible(true);
            }
            if (Files.deleteIfExists(directory.resolve("hide")) && login != null) login.setVisible(false);
            if (Files.deleteIfExists(directory.resolve("accept-mfa"))) {
                if (!Files.exists(directory.resolve("submitted"))) throw new IllegalStateException("no login submitted");
                if (settings == null) settings = new GatewaySession(login, () -> {
                    try { mark("authenticated"); } catch (Exception failure) { failed(failure); }
                });
                else { settings.show(true); mark("authenticated"); }
            }
            if (settings != null) {
                String current = settings.settings();
                if (!current.equals(savedSettings)) {
                    Files.writeString(directory.resolve("api-settings"), current);
                    savedSettings = current;
                }
            }
            for (Window window : Window.getWindows()) {
                if (!window.isShowing()) continue;
                var controls = children(window);
                for (Component control : controls) {
                    if (!(control instanceof AbstractButton button) ||
                        !Set.of("Log In", "Paper Log In").contains(button.getText()) || !patched.add(button)) continue;
                    // The original listeners must never see even dummy credentials.
                    for (var listener : button.getActionListeners()) button.removeActionListener(listener);
                    button.addActionListener(event -> {
                        try {
                            var current = children(window);
                            var passwords = current.stream().filter(c -> c instanceof JPasswordField && c.isEnabled()).map(c -> (JPasswordField)c).toList();
                            var names = current.stream().filter(c -> c instanceof JTextField && !(c instanceof JPasswordField) && c.isEnabled() && ((JTextField)c).isEditable()).map(c -> (JTextField)c).toList();
                            if (passwords.size() != 1 || names.size() != 1) throw new IllegalStateException("unexpected controls");
                            char[] password = passwords.get(0).getPassword();
                            boolean valid = Arrays.equals(password, "test-gateway-password".toCharArray()) && names.get(0).getText().equals("test-user");
                            Arrays.fill(password, '\0');
                            if (!valid) throw new IllegalStateException("unexpected test credentials");
                            if (Files.deleteIfExists(directory.resolve("reject-credentials"))) {
                                mark("credentials-rejected");
                                // Use the installed Gateway's original acknowledgment and recovery links.
                                twslaunch.jconnection.aV.a(window);
                                mark("error-dismissed");
                                return;
                            }
                            Path failure = directory.resolve("reject-authentication");
                            if (Files.exists(failure)) {
                                String[] message = Files.readString(failure).split("\n", 2);
                                Files.delete(failure);
                                // Preserve the installed login controls while exercising other failure routes.
                                JOptionPane.showMessageDialog(window, message[1], message[0], JOptionPane.ERROR_MESSAGE);
                                return;
                            }
                            if (Files.deleteIfExists(directory.resolve("cancel-authentication"))) {
                                JOptionPane.showConfirmDialog(window, "Choose an authentication method.",
                                    "Choose authentication", JOptionPane.OK_CANCEL_OPTION);
                                return;
                            }
                            names.get(0).setText(""); passwords.get(0).setText("");
                            login = window;
                            window.setVisible(false);
                            mark("submitted");
                        } catch (Exception failure) {
                            failed(failure);
                        }
                    });
                    mark("patched");
                }
            }
        } catch (Exception failure) {
            failed(failure);
        }
    }
}
