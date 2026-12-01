package zond.ibgateway;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.awt.*;
import javax.swing.*;

/** Verify reviewed actions and stale-control protection on real Swing dialogs. */
public final class AuthPromptTest {
    private static final ObjectMapper JSON = new ObjectMapper();
    private static JDialog choicesDialog;
    private static JComboBox<String> methods;
    private static JDialog rejectionDialog;
    private static JDialog mobileDialog;
    private static JPasswordField mobileCode;
    private static JDialog checkboxDialog;
    private static JCheckBox checkbox;
    private static JPasswordField checkboxCode;
    private static int checkboxChanges;
    private static int clicked;
    private static void check(boolean condition) { if (!condition) throw new AssertionError(); }

    public static void main(String[] args) throws Exception {
        SwingUtilities.invokeAndWait(() -> {
            JDialog dialog = new JDialog((Frame)null, "Authentication");
            JPanel panel = new JPanel(); dialog.add(panel);
            JLabel instruction = new JLabel("Enter the code from your device"); panel.add(instruction);
            JPasswordField input = new JPasswordField("must-not-leave-ui", 16); panel.add(input);
            JLabel label = new JLabel("Security code"); label.setLabelFor(input); panel.add(label);
            JButton submit = new JButton("Submit"); panel.add(submit);
            JButton cancel = new JButton("Cancel"); panel.add(cancel);
            dialog.pack(); dialog.setVisible(true);
            AuthPrompt prompt = new AuthPrompt(dialog);
            check(prompt.actionable());
            check(!prompt.request.toString().contains("must-not-leave-ui"));
            check(prompt.request.path("fields").get(0).path("label").asText().equals("Security code"));
            check(prompt.current(new ApiConfiguration(14002), null));
            instruction.setText("The code expired. Enter a new code.");
            check(!prompt.current(new ApiConfiguration(14002), null));
            prompt = new AuthPrompt(dialog);
            check(!prompt.apply(JSON.createObjectNode().put("auth_action", "made-up-action")));
            check(input.getPassword().length == 17);
            panel.remove(input); panel.remove(label);
            check(!prompt.current(new ApiConfiguration(14002), null));
            JComboBox<String> availableMethods = new JComboBox<>(new String[]{"IB Key", "Security code"});
            panel.add(availableMethods); dialog.pack();
            AuthPrompt choice = new AuthPrompt(dialog);
            check(choice.request.path("fields").get(0).path("choices").get(1).asText().equals("2: Security code"));
            availableMethods.addItem("Another method");
            check(!choice.current(new ApiConfiguration(14002), null));
            JCheckBox option = new JCheckBox("Reviewed option"); panel.add(option); dialog.pack();
            check(new AuthPrompt(dialog).supported());
            check(new AuthPrompt(dialog).request.path("fields").get(1).path("id").asText().equals("auth_choice_2"));
            panel.add(new JList<>(new String[]{"Unsupported control"})); dialog.pack();
            check(!new AuthPrompt(dialog).supported());
            check(new AuthPrompt(dialog).issue().equals("list"));
            panel.removeAll();
            JEditorPane link = new JEditorPane("text/html", "<html><a href='first'>Use another method</a></html>");
            link.setEditable(false); link.addHyperlinkListener(event -> {}); panel.add(link); dialog.pack();
            AuthPrompt linkPrompt = new AuthPrompt(dialog);
            check(linkPrompt.actionable());
            link.setText("<html><a href='second'>Use another method</a></html>");
            check(!linkPrompt.current(new ApiConfiguration(14002), null));
            JDialog unrelated = new JDialog((Frame)null, "must-not-leave-ui");
            unrelated.add(new JButton("A separate decision")); unrelated.pack(); unrelated.setVisible(true);
            AuthPrompt ambiguous = AuthPrompt.find(new ApiConfiguration(14002), null);
            check(!ambiguous.supported() && ambiguous.issue().equals("multiple_dialogs"));
            unrelated.dispose();
            check(AuthPrompt.find(new ApiConfiguration(14002), null).supported());
            dialog.dispose();
            choicesDialog = new JDialog((Frame)null, "Choose authentication");
            JPanel choicesPanel = new JPanel(); choicesDialog.add(choicesPanel);
            methods = new JComboBox<>(new String[]{"IB Key", "Security code"}); choicesPanel.add(methods);
            JButton yes = new JButton("Continue"), no = new JButton("Cancel");
            yes.addActionListener(event -> clicked = 1); no.addActionListener(event -> clicked = 2);
            choicesPanel.add(yes); choicesPanel.add(no); choicesDialog.pack(); choicesDialog.setVisible(true);
            check(new AuthPrompt(choicesDialog).apply(JSON.createObjectNode()
                .put("auth_choice_1", "2: Security code").put("auth_action", "1: Continue")));
        });
        SwingUtilities.invokeAndWait(() -> {
            check(methods.getSelectedIndex() == 1 && clicked == 0);
            check(new AuthPrompt(choicesDialog).apply(JSON.createObjectNode()
                .put("auth_choice_1", "2: Security code").put("auth_action", "2: Cancel")));
        });
        SwingUtilities.invokeAndWait(() -> { check(clicked == 2); choicesDialog.dispose(); });
        SwingUtilities.invokeAndWait(() -> {
            clicked = 0;
            rejectionDialog = new JDialog((Frame)null, "Unrecognized Username or Password");
            JPanel panel = new JPanel(); rejectionDialog.add(panel);
            JButton ok = new JButton("OK");
            ok.addActionListener(event -> { clicked = 3; rejectionDialog.dispose(); }); panel.add(ok);
            JEditorPane link = new JEditorPane("text/html", "<html>Recover your account <a href='recovery'>here</a></html>");
            link.setEditable(false); link.addHyperlinkListener(event -> clicked = 4); panel.add(link);
            rejectionDialog.pack(); rejectionDialog.setVisible(true);
            check(new AuthPrompt(rejectionDialog).credentialsRejected());
            JButton cancel = new JButton("Cancel"); panel.add(cancel); rejectionDialog.pack();
            check(!new AuthPrompt(rejectionDialog).credentialsRejected()); panel.remove(cancel);
            JPasswordField code = new JPasswordField(10); panel.add(code); rejectionDialog.pack();
            check(!new AuthPrompt(rejectionDialog).credentialsRejected()); panel.remove(code);
            JRadioButton option = new JRadioButton("Sign out", true); panel.add(option); rejectionDialog.pack();
            check(!new AuthPrompt(rejectionDialog).credentialsRejected()); panel.remove(option);
            rejectionDialog.setTitle("Existing session detected"); rejectionDialog.pack();
            check(!new AuthPrompt(rejectionDialog).credentialsRejected());
            check(!new AuthPrompt(rejectionDialog).dismissCredentialError(new ApiConfiguration(14002), null));
            rejectionDialog.setTitle("Unrecognized Username or Password");
            AuthPrompt stale = new AuthPrompt(rejectionDialog);
            check(stale.dismissCredentialError(new ApiConfiguration(14002), null));
            rejectionDialog.setTitle("A different decision");
        });
        SwingUtilities.invokeAndWait(() -> {
            check(clicked == 0 && rejectionDialog.isShowing());
            rejectionDialog.setTitle("Unrecognized Username or Password");
            check(new AuthPrompt(rejectionDialog).dismissCredentialError(new ApiConfiguration(14002), null));
        });
        SwingUtilities.invokeAndWait(() -> check(clicked == 3 && !rejectionDialog.isShowing()));
        SwingUtilities.invokeAndWait(() -> {
            clicked = 0;
            mobileDialog = new JDialog((Frame)null, "Second Factor Authentication");
            JPanel panel = new JPanel(); mobileDialog.add(panel);
            panel.add(new JLabel("Enter Mobile Authenticator app code"));
            mobileCode = new JPasswordField(16); panel.add(mobileCode);
            JButton ok = new JButton("OK"), cancel = new JButton("Cancel");
            ok.addActionListener(event -> {
                check(new String(mobileCode.getPassword()).equals("246810"));
                clicked = 5; mobileDialog.dispose();
            });
            cancel.addActionListener(event -> clicked = 6);
            panel.add(ok); panel.add(cancel); mobileDialog.pack(); mobileDialog.setVisible(true);
            AuthPrompt prompt = new AuthPrompt(mobileDialog);
            check(prompt.request.path("fields").size() == 1);
            check(prompt.request.path("fields").get(0).path("required").asBoolean());
            check(!prompt.apply(JSON.createObjectNode()));
            check(!prompt.apply(JSON.createObjectNode().put("auth_input_1", "")));
            JButton method = new JButton("Use another method"); panel.add(method); mobileDialog.pack();
            check(new AuthPrompt(mobileDialog).request.path("fields").size() == 2);
            check(!prompt.apply(JSON.createObjectNode().put("auth_input_1", "246810")));
            check(mobileCode.getPassword().length == 0);
            panel.remove(method); mobileDialog.pack();
            mobileDialog.setTitle("A different decision");
            check(new AuthPrompt(mobileDialog).request.path("fields").size() == 2);
            mobileDialog.setTitle("Second Factor Authentication");
            check(new AuthPrompt(mobileDialog).apply(JSON.createObjectNode().put("auth_input_1", "246810")));
            check(!new AuthPrompt(mobileDialog).request.toString().contains("246810"));
            mobileDialog.setTitle("Changed before submission");
        });
        SwingUtilities.invokeAndWait(() -> {
            check(clicked == 0 && mobileDialog.isShowing());
            mobileDialog.setTitle("Second Factor Authentication");
            check(new AuthPrompt(mobileDialog).apply(JSON.createObjectNode().put("auth_input_1", "246810")));
        });
        SwingUtilities.invokeAndWait(() -> check(clicked == 5 && !mobileDialog.isShowing()));
        testFailureRoutes();
        testCheckboxes();
        System.out.println("PASS: private inputs, stale controls, choices, checkboxes, acknowledgments, single-step authenticator");
    }

    private static void testFailureRoutes() throws Exception {
        SwingUtilities.invokeAndWait(() -> {
            for (String[] failure : new String[][]{
                {"Authentication failed", "The security code expired. Request a new code.", "Sign-in did not complete"},
                {"Error during authentication", "The request timed out.", "Sign-in did not complete"},
                {"Connection to server failed", "Check connectivity.", "Sign-in did not complete"},
                {"Login failed", "Too many failed login attempts. Please wait before retrying.", "before retrying"},
                {"Login failed", "You have been locked out.", "account-recovery"},
                {"Login failed", "Your password has expired and must be reset.", "Reset the expired password"},
            }) {
                JDialog dialog = new JDialog((Frame)null, failure[0]);
                JPanel panel = new JPanel(); dialog.add(panel);
                panel.add(new JLabel(failure[1])); panel.add(new JButton("OK"));
                dialog.pack(); dialog.setVisible(true);
                AuthPrompt prompt = new AuthPrompt(dialog);
                check(prompt.actionable() && prompt.loginFailed() && !prompt.credentialsRejected());
                String text = prompt.request.path("prompt").asText();
                check(text.startsWith(failure[0]) && text.contains(failure[1]) && text.contains(failure[2]));
                check(prompt.returnsToLogin(JSON.createObjectNode().put("auth_action", "1: OK")));
                check(!prompt.dismissCredentialError(new ApiConfiguration(14002), null));
                dialog.dispose();
            }
            JDialog dialog = new JDialog((Frame)null, "Choose authentication");
            JPanel panel = new JPanel(); dialog.add(panel);
            panel.add(new JButton("Continue")); panel.add(new JButton("Cancel"));
            JEditorPane links = new JEditorPane("text/html", "<html>Reset password <a href='#pass_reset'>here</a>. "
                + "Check application <a href='#account_status'>here</a>.</html>");
            links.setEditable(false); links.addHyperlinkListener(event -> {}); panel.add(links);
            dialog.pack(); dialog.setVisible(true);
            AuthPrompt prompt = new AuthPrompt(dialog);
            check(!prompt.loginFailed());
            check(!prompt.returnsToLogin(JSON.createObjectNode().put("auth_action", "1: Continue")));
            check(prompt.returnsToLogin(JSON.createObjectNode().put("auth_action", "2: Cancel")));
            var choices = prompt.request.path("fields").get(0).path("choices");
            check(choices.get(2).asText().equals("3: Retrieve username or reset password"));
            check(choices.get(3).asText().equals("4: Continue or check account application"));
            dialog.dispose();
        });
    }

    private static void testCheckboxes() throws Exception {
        SwingUtilities.invokeAndWait(() -> {
            clicked = 0;
            checkboxDialog = new JDialog((Frame)null, "Follow-up choice");
            JPanel panel = new JPanel(); checkboxDialog.add(panel);
            checkbox = new JCheckBox("Remember this choice");
            checkbox.addActionListener(event -> checkboxChanges++); panel.add(checkbox);
            checkboxCode = new JPasswordField(12); panel.add(checkboxCode);
            JButton ok = new JButton("Continue"); ok.addActionListener(event -> clicked++); panel.add(ok);
            checkboxDialog.pack(); checkboxDialog.setVisible(true);
            AuthPrompt prompt = new AuthPrompt(checkboxDialog);
            check(prompt.actionable() && !checkbox.isSelected() && checkboxChanges == 0);
            var field = prompt.request.path("fields").get(1);
            check(field.path("label").asText().equals("Remember this choice (currently unchecked)"));
            check(field.path("selected_index").asInt() == 0);
            check(!prompt.apply(JSON.createObjectNode().put("auth_action", "1: Continue")));
            check(!prompt.apply(JSON.createObjectNode().put("auth_choice_1", "unknown").put("auth_action", "1: Continue")));
            check(prompt.apply(JSON.createObjectNode().put("auth_choice_1", "Checked")
                .put("auth_input_1", "private-code").put("auth_action", "1: Continue")));
            checkbox.setText("A different decision");
        });
        SwingUtilities.invokeAndWait(() -> {
            check(!checkbox.isSelected() && checkboxChanges == 0 && clicked == 0);
            checkbox.setText("Remember this choice");
            check(new AuthPrompt(checkboxDialog).apply(JSON.createObjectNode().put("auth_choice_1", "Checked")
                .put("auth_input_1", "private-code").put("auth_action", "1: Continue")));
        });
        SwingUtilities.invokeAndWait(() -> {
            check(checkbox.isSelected() && checkboxChanges == 1 && clicked == 0);
            check(checkboxCode.getPassword().length == 0);
            AuthPrompt prompt = new AuthPrompt(checkboxDialog);
            check(prompt.request.path("fields").get(1).path("selected_index").asInt() == 1);
            checkbox.setSelected(false);
            check(!prompt.current(new ApiConfiguration(14002), null));
            checkbox.setSelected(true);
            check(prompt.apply(JSON.createObjectNode().put("auth_choice_1", "Checked").put("auth_action", "1: Continue")));
            checkbox.setSelected(false); // A late state change must also cancel the queued button click.
        });
        SwingUtilities.invokeAndWait(() -> {
            check(clicked == 0);
            check(new AuthPrompt(checkboxDialog).apply(JSON.createObjectNode()
                .put("auth_choice_1", "Unchecked").put("auth_action", "1: Continue")));
        });
        SwingUtilities.invokeAndWait(() -> {
            check(clicked == 1 && !checkbox.isSelected() && checkboxChanges == 1);
            checkbox.setSelected(true); checkbox.setEnabled(false);
            AuthPrompt disabled = new AuthPrompt(checkboxDialog);
            var field = disabled.request.path("fields").get(1);
            check(field.path("label").asText().equals("Remember this choice (currently checked; disabled)"));
            check(field.path("choices").size() == 1 && field.path("choices").get(0).asText().equals("Checked"));
            check(!disabled.apply(JSON.createObjectNode().put("auth_choice_1", "Unchecked").put("auth_action", "1: Continue")));
            checkbox.setEnabled(true);
            check(!disabled.current(new ApiConfiguration(14002), null));
            checkbox.setEnabled(false);
            check(disabled.apply(JSON.createObjectNode().put("auth_choice_1", "Checked").put("auth_action", "1: Continue")));
        });
        SwingUtilities.invokeAndWait(() -> {
            check(clicked == 2 && checkbox.isSelected() && checkboxChanges == 1);
            checkboxDialog.dispose();
        });
    }
}
