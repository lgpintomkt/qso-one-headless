import java.io.DataOutputStream;
import java.io.FileDescriptor;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;

// A single shell-owned UiAutomation connection for one disposable guest.
// No socket or input injection. Requests and replies use the private ADB pipe.
public final class SetupReader {
    // Negative frame lengths are fixed, non-sensitive failure categories.
    private static int failure;
    private static Object get(Object target, String method) throws Exception {
        return target.getClass().getMethod(method).invoke(target);
    }

    private static void attr(StringBuilder xml, String name, Object value) {
        if (value == null) return;
        String s = value.toString().replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace("\"", "&quot;").replace("\n", "&#10;");
        xml.append(' ').append(name).append("=\"").append(s).append('"');
    }

    private static void visit(Object node, StringBuilder xml, int depth) throws Exception {
        failure = -4;
        if (depth > 48 || xml.length() > 500000) throw new IllegalStateException();
        if (depth > 0 && !Boolean.TRUE.equals(get(node, "isVisibleToUser"))) return;
        failure = -3;
        String pkg = String.valueOf(get(node, "getPackageName"));
        if (!"com.qsoone.qso_one".equals(pkg)) throw new IllegalStateException();
        failure = -5;
        xml.append("<node");
        attr(xml, "package", pkg);
        attr(xml, "class", get(node, "getClassName"));
        boolean secret = Boolean.TRUE.equals(get(node, "isPassword"));
        attr(xml, "password", secret);
        if (!secret) {
            attr(xml, "text", get(node, "getText"));
            attr(xml, "content-desc", get(node, "getContentDescription"));
        }
        for (String prop : new String[]{"Clickable", "Enabled", "Editable", "Focused",
                                        "Selected", "Checkable", "Checked", "Scrollable"}) {
            attr(xml, prop.toLowerCase(java.util.Locale.ROOT), get(node, "is" + prop));
        }
        failure = -6;
        Class<?> rect = Class.forName("android.graphics.Rect");
        Object bounds = rect.getConstructor().newInstance();
        node.getClass().getMethod("getBoundsInScreen", rect).invoke(node, bounds);
        attr(xml, "bounds", get(bounds, "toShortString"));
        xml.append('>');
        failure = -7;
        int count = (Integer)get(node, "getChildCount");
        for (int i=0; i<count; i++) {
            failure = -7;
            Object child = node.getClass().getMethod("getChild", int.class).invoke(node, i);
            if (child == null) throw new IllegalStateException();
            visit(child, xml, depth+1);
        }
        xml.append("</node>");
    }

    public static void main(String[] args) {
        try {
            Class<?> looper = Class.forName("android.os.Looper");
            if (looper.getMethod("getMainLooper").invoke(null) == null)
                looper.getMethod("prepareMainLooper").invoke(null);
            Class<?> thread = Class.forName("android.os.HandlerThread");
            Object handler = thread.getConstructor(String.class).newInstance("SetupReader");
            get(handler, "start");
            Class<?> ui = Class.forName("android.app.UiAutomation");
            Object connection = Class.forName("android.app.UiAutomationConnection").getConstructor().newInstance();
            Object automation = ui.getConstructor(Class.forName("android.os.Looper"),
                    Class.forName("android.app.IUiAutomationConnection")).newInstance(get(handler, "getLooper"), connection);
            get(automation, "connect");
            try {
                Object info = get(automation, "getServiceInfo");
                java.lang.reflect.Field flags = info.getClass().getField("flags");
                flags.setInt(info, flags.getInt(info) | 2); // INCLUDE_NOT_IMPORTANT_VIEWS
                ui.getMethod("setServiceInfo", info.getClass()).invoke(automation, info);
                Method clear;
                Object cache;
                try {
                    clear = ui.getMethod("clearCache");
                    cache = automation;
                } catch (NoSuchMethodException older) {
                    Class<?> client = Class.forName("android.view.accessibility.AccessibilityInteractionClient");
                    cache = client.getMethod("getInstance").invoke(null);
                    clear = client.getMethod("clearCache");
                }
                DataOutputStream output = new DataOutputStream(new FileOutputStream(FileDescriptor.out));
                FileInputStream input = new FileInputStream(FileDescriptor.in);
                output.writeInt(0x51534f31);
                output.flush();
                while (input.read() == 'R') {
                    try {
                        failure = -1;
                        if (Boolean.FALSE.equals(clear.invoke(cache))) throw new IllegalStateException();
                        failure = -2;
                        Object root = get(automation, "getRootInActiveWindow");
                        if (root == null) throw new IllegalStateException();
                        StringBuilder xml = new StringBuilder("<hierarchy>");
                        visit(root, xml, 0);
                        byte[] data = xml.append("</hierarchy>").toString().getBytes(StandardCharsets.UTF_8);
                        output.writeInt(data.length);
                        output.write(data);
                    } catch (Exception unavailable) {
                        output.writeInt(failure);
                    }
                    output.flush();
                }
            } finally {
                get(automation, "disconnect");
            }
        } catch (Throwable unavailable) {
            // No tree, credentials or exception detail should appear in logs.
            System.exit(1);
        }
        System.exit(0);
    }
}
