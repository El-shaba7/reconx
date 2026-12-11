import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.List;

import ghidra.app.decompiler.DecompInterface;
import ghidra.app.decompiler.DecompileOptions;
import ghidra.app.decompiler.DecompileResults;
import ghidra.app.script.GhidraScript;
import ghidra.program.model.listing.Function;

/**
 * Export genuine Ghidra decompiler C code to a bounded JSON file.
 *
 * Arguments:
 *   args[0] output JSON path (required)
 *   args[1] max functions to attempt (default 16)
 *   args[2] max output bytes (default 16384)
 *   args[3] per-function timeout seconds (default 15)
 */
public class ExportDecompiledFunctions extends GhidraScript {

    private static final class Entry {
        final String name;
        final String entry;
        final String signature;
        final String cCode;

        Entry(String name, String entry, String signature, String cCode) {
            this.name = name == null ? "" : name;
            this.entry = entry == null ? "" : entry;
            this.signature = signature == null ? "" : signature;
            this.cCode = cCode == null ? "" : cCode;
        }
    }

    private static int parseIntArg(String[] args, int index, int defaultValue) {
        if (args == null || index >= args.length || args[index] == null) {
            return defaultValue;
        }
        try {
            return Integer.parseInt(args[index].trim());
        }
        catch (NumberFormatException ex) {
            return defaultValue;
        }
    }

    private static String basename(String value) {
        if (value == null || value.isEmpty()) {
            return "";
        }
        String normalized = value.replace('\\', '/');
        int slash = normalized.lastIndexOf('/');
        return slash >= 0 ? normalized.substring(slash + 1) : normalized;
    }

    private static String cleanSingleLine(String value) {
        if (value == null) {
            return "";
        }
        StringBuilder out = new StringBuilder();
        for (int i = 0; i < value.length(); ) {
            int cp = value.codePointAt(i);
            i += Character.charCount(cp);
            if (cp == '\n' || cp == '\r' || cp == '\t') {
                out.append(' ');
            }
            else if (cp < 0x20 || cp == 0x7f) {
                out.append(' ');
            }
            else {
                out.appendCodePoint(cp);
            }
        }
        return out.toString().trim();
    }

    private static String jsonEscape(String value) {
        if (value == null) {
            return "";
        }
        StringBuilder out = new StringBuilder(value.length() + 16);
        for (int i = 0; i < value.length(); ) {
            int cp = value.codePointAt(i);
            i += Character.charCount(cp);
            switch (cp) {
                case '"':
                    out.append("\\\"");
                    break;
                case '\\':
                    out.append("\\\\");
                    break;
                case '\n':
                    out.append("\\n");
                    break;
                case '\r':
                    out.append("\\r");
                    break;
                case '\t':
                    out.append("\\t");
                    break;
                case '\b':
                    out.append("\\b");
                    break;
                case '\f':
                    out.append("\\f");
                    break;
                default:
                    if (cp < 0x20 || cp == 0x7f) {
                        out.append(String.format("\\u%04x", cp));
                    }
                    else {
                        out.appendCodePoint(cp);
                    }
                    break;
            }
        }
        return out.toString();
    }

    private static String functionSignature(Function function) {
        try {
            if (function.getSignature() != null) {
                String signature = function.getSignature().getPrototypeString(false);
                if (signature != null && !signature.trim().isEmpty()) {
                    return cleanSingleLine(signature);
                }
            }
        }
        catch (Exception ignored) {
            // Fall through to the function name.
        }
        return cleanSingleLine(function.getName());
    }

    private static String buildJson(String programName, List<Entry> entries,
            int totalFunctionsSeen, boolean truncated) {
        StringBuilder out = new StringBuilder();
        out.append('{');
        out.append("\"provenance\":\"ghidra_decomp_interface\",");
        out.append("\"program_name\":\"").append(jsonEscape(basename(programName))).append("\",");
        out.append("\"functions_decompiled\":[");
        for (int i = 0; i < entries.size(); i++) {
            Entry entry = entries.get(i);
            if (i > 0) {
                out.append(',');
            }
            out.append('{');
            out.append("\"name\":\"").append(jsonEscape(entry.name)).append("\",");
            out.append("\"entry\":\"").append(jsonEscape(entry.entry)).append("\",");
            out.append("\"signature\":\"").append(jsonEscape(entry.signature)).append("\",");
            out.append("\"c_code\":\"").append(jsonEscape(entry.cCode)).append('"');
            out.append('}');
        }
        out.append("],");
        out.append("\"total_functions_seen\":").append(totalFunctionsSeen).append(',');
        out.append("\"truncated\":").append(truncated ? "true" : "false");
        out.append('}');
        return out.toString();
    }

    @Override
    protected void run() throws Exception {
        if (args == null || args.length < 1 || args[0] == null || args[0].trim().isEmpty()) {
            throw new IllegalArgumentException(
                "ExportDecompiledFunctions requires args[0] output JSON path");
        }

        Path outputPath = Paths.get(args[0]);
        int maxFunctions = parseIntArg(args, 1, 16);
        int maxOutputBytes = parseIntArg(args, 2, 16384);
        int perFunctionTimeoutSec = parseIntArg(args, 3, 15);
        if (maxFunctions < 0) {
            maxFunctions = 0;
        }
        if (maxOutputBytes < 1) {
            throw new IllegalArgumentException("maxOutputBytes must be at least 1");
        }
        if (perFunctionTimeoutSec < 1) {
            throw new IllegalArgumentException("perFunctionTimeoutSec must be at least 1");
        }

        String programName = currentProgram == null ? "" : basename(currentProgram.getName());
        List<Entry> entries = new ArrayList<>();
        int totalFunctionsSeen = 0;
        boolean truncated = false;
        DecompInterface decompInterface = new DecompInterface();

        try {
            DecompileOptions options = new DecompileOptions();
            decompInterface.setOptions(options);
            decompInterface.toggleCCode(true);
            if (!decompInterface.openProgram(currentProgram)) {
                throw new IllegalStateException("DecompInterface failed to open current program");
            }

            int attempted = 0;
            for (Function function : currentProgram.getFunctionManager().getFunctions(true)) {
                totalFunctionsSeen++;
                if (function == null || function.isExternal() || function.isThunk()) {
                    continue;
                }
                if (attempted >= maxFunctions) {
                    truncated = true;
                    break;
                }
                attempted++;

                String cCode = "";
                DecompileResults results = decompInterface.decompileFunction(
                    function, perFunctionTimeoutSec, monitor);
                if (results != null && results.decompileCompleted()
                        && results.getDecompiledFunction() != null
                        && results.getDecompiledFunction().getC() != null) {
                    cCode = results.getDecompiledFunction().getC();
                }

                entries.add(new Entry(
                    cleanSingleLine(function.getName()),
                    cleanSingleLine(function.getEntryPoint().toString()),
                    functionSignature(function),
                    cCode));
            }

            String json = buildJson(programName, entries, totalFunctionsSeen, truncated);
            while (!entries.isEmpty()
                    && json.getBytes(StandardCharsets.UTF_8).length > maxOutputBytes) {
                entries.remove(entries.size() - 1);
                truncated = true;
                json = buildJson(programName, entries, totalFunctionsSeen, truncated);
            }
            if (json.getBytes(StandardCharsets.UTF_8).length > maxOutputBytes) {
                entries.clear();
                truncated = true;
                json = buildJson(programName, entries, totalFunctionsSeen, truncated);
            }

            Path parent = outputPath.getParent();
            if (parent != null) {
                Files.createDirectories(parent);
            }
            Files.write(outputPath, json.getBytes(StandardCharsets.UTF_8));
            println("ExportDecompiledFunctions wrote " + entries.size() + " function(s)");
        }
        finally {
            try {
                decompInterface.dispose();
            }
            catch (Exception ignored) {
                // Disposal failures must not mask the decompilation result.
            }
        }
    }
}
