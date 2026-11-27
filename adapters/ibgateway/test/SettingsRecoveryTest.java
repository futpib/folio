package zond.ibgateway;

import java.awt.*;
import java.nio.file.*;
import javax.swing.*;

/** Exercise recovery through actual Swing callbacks, including stale and unsafe choices. */
public final class SettingsRecoveryTest {
    private static final ApiConfiguration CONFIG = new ApiConfiguration(14002);
    private static Path root, profile, backup;
    private static JDialog dialog;
    private static JPanel panel;
    private static JLabel message;
    private static JComboBox<String> choices;
    private static JCheckBox suppress;
    private static JButton yes;
    private static int clicks;

    private static void check(boolean value) { if (!value) throw new AssertionError(); }
    private static String text(Path missing) {
        return "We are having trouble loading your settings, they may be corrupted.\n"
            + "File does not exist " + missing + "\n"
            + "Would you like to try recovering them from the backup settings below?";
    }
    private static boolean recover() { return new AuthPrompt(dialog).recoverSettings(CONFIG, null, root); }

    public static void main(String[] args) throws Exception {
        root = Path.of(args[0]); profile = Files.createDirectories(root.resolve("account"));
        backup = Files.writeString(profile.resolve("ibg.Fri.xml"), "backup");
        SwingUtilities.invokeAndWait(() -> {
            dialog = new JDialog((Frame)null, "IBKR Gateway"); panel = new JPanel(); dialog.add(panel);
            message = new JLabel(text(profile.resolve("ibg.xml"))); panel.add(message);
            panel.add(new JLabel("IBKR GATEWAY"));
            choices = new JComboBox<>(new String[]{"ibg.Fri.xml", "Reset Default Settings"}); panel.add(choices);
            suppress = new JCheckBox("Don't display this message again."); panel.add(suppress);
            yes = new JButton("Yes"); yes.addActionListener(event -> clicks++); panel.add(yes);
            panel.add(new JButton("No")); dialog.pack(); dialog.setVisible(true);
            check(!new AuthPrompt(dialog).recoverSettings(CONFIG, null, null));
            choices.setSelectedIndex(1); check(!recover()); choices.setSelectedIndex(0);
            choices.setEnabled(false); check(!recover()); choices.setEnabled(true);
            yes.setEnabled(false); check(!recover()); yes.setEnabled(true);
            dialog.setTitle("Existing session detected"); check(!recover()); dialog.setTitle("IBKR Gateway");
            message.setText(text(root.resolveSibling("other/ibg.xml"))); check(!recover());
            message.setText(text(profile.resolve("../account/ibg.xml"))); check(!recover());
            message.setText(text(profile.resolve("ibg.xml")) + " Sign out another session?"); check(!recover());
            message.setText(text(profile.resolve("ibg.xml")));
            suppress.setText("Reset settings"); check(!recover()); suppress.setText("Don't display this message again.");
            JPasswordField secret = new JPasswordField(8); panel.add(secret); dialog.pack();
            check(!recover()); panel.remove(secret); dialog.pack();
            check(recover()); choices.setSelectedIndex(1); // Change after scheduling, before click.
        });
        SwingUtilities.invokeAndWait(() -> {
            check(clicks == 0); choices.setSelectedIndex(0); check(recover());
        });
        SwingUtilities.invokeAndWait(() -> {
            check(clicks == 1 && choices.getSelectedIndex() == 0 && !suppress.isSelected());
            suppress.setSelected(true); check(recover());
        });
        SwingUtilities.invokeAndWait(() -> check(clicks == 2 && suppress.isSelected()));
        Files.writeString(profile.resolve("ibg.xml"), "existing settings");
        SwingUtilities.invokeAndWait(() -> check(!recover()));
        Files.delete(profile.resolve("ibg.xml"));
        SwingUtilities.invokeAndWait(() -> {
            check(recover());
            try { Files.delete(backup); } catch (Exception failure) { throw new RuntimeException(failure); }
        });
        SwingUtilities.invokeAndWait(() -> { check(clicks == 2); check(!recover()); });
        Path outside = Files.writeString(root.resolveSibling("outside.xml"), "outside");
        Files.createSymbolicLink(backup, outside);
        SwingUtilities.invokeAndWait(() -> { check(!recover()); dialog.dispose(); });
        System.out.println("PASS: selected backup recovery, preserved preferences, reset refusal, stale and missing files");
    }
}
