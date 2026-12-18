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
    private static JButton yes, no;
    private static int clicks, yesClicks;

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
            choices = new JComboBox<>(new String[]{"ibg.Wed.xml", "ibg.Tue.xml", "ibg.Sat.xml", "ibg.Fri.xml", "Reset Default Settings"}); panel.add(choices);
            suppress = new JCheckBox("Don't display this message again."); panel.add(suppress);
            yes = new JButton("Yes"); yes.addActionListener(event -> yesClicks++); panel.add(yes);
            no = new JButton("No"); no.addActionListener(event -> {
                check("Reset Default Settings".equals(choices.getSelectedItem()) && !suppress.isSelected()); clicks++;
            }); panel.add(no); dialog.pack(); dialog.setVisible(true);
            check(!new AuthPrompt(dialog).recoverSettings(CONFIG, null, null));
            choices.setEnabled(false); check(!recover()); choices.setEnabled(true);
            suppress.setEnabled(false); check(!recover()); suppress.setEnabled(true);
            no.setEnabled(false); check(!recover()); no.setEnabled(true);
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
        SwingUtilities.invokeAndWait(() -> check(clicks == 0));
        // Reset does not depend on any backup being present or on the current selection.
        Files.delete(backup);
        for (int index = 0; index < 5; index++) for (boolean checked : new boolean[]{false, true}) {
            int selected = index, expected = index * 2 + (checked ? 2 : 1);
            SwingUtilities.invokeAndWait(() -> {
                choices.setSelectedIndex(selected); suppress.setSelected(checked); check(recover());
            });
            SwingUtilities.invokeAndWait(() -> check(clicks == expected && yesClicks == 0));
        }
        Files.writeString(profile.resolve("ibg.xml"), "existing settings");
        SwingUtilities.invokeAndWait(() -> check(!recover()));
        Files.delete(profile.resolve("ibg.xml"));
        SwingUtilities.invokeAndWait(() -> {
            // The prompt can show Gateway branding inside the pane with an empty dialog title.
            dialog.setTitle(""); check(!recover());
            panel.removeAll();
            choices.setModel(new DefaultComboBoxModel<>(new String[]{"ibg.Wed.xml", "ibg.Mon.xml", "Reset Default Settings"}));
            String warning = text(profile.resolve("ibg.xml"));
            message.setText("IBKR Gateway");
            JOptionPane pane = new JOptionPane(new Object[]{message, warning, choices}, JOptionPane.QUESTION_MESSAGE);
            pane.setOptions(new Object[0]);
            panel.add(pane); panel.add(suppress); panel.add(yes); panel.add(no); dialog.pack();
            dialog.setTitle("Existing session detected"); check(!recover()); dialog.setTitle("");
            AuthPrompt prompt = new AuthPrompt(dialog);
            check(prompt.request.path("prompt").asText().startsWith("IBKR Gateway\n" + warning));
            check(prompt.recoverSettings(CONFIG, null, root));
        });
        SwingUtilities.invokeAndWait(() -> {
            check(clicks == 11 && yesClicks == 0);
            choices.setSelectedIndex(0);
            choices.addActionListener(event -> message.setText("A different confirmation"));
            check(recover());
        });
        SwingUtilities.invokeAndWait(() -> {
            check(clicks == 11 && yesClicks == 0); check(!recover()); dialog.dispose();
        });
        System.out.println("PASS: reset defaults, unchecked, No; stale dialogs and callbacks rejected");
    }
}
