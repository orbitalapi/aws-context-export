import java.nio.file.*;
import java.util.*;
import java.util.concurrent.*;
import org.antlr.v4.runtime.CharStream;
import org.antlr.v4.runtime.CharStreams;
import lang.taxi.*;

// Use the bare Taxi compiler and the same import boundary as the TaxiHub worker.
// Each argument is a coordinate, source directory, and comma-separated transitive dependencies.
public class TaxiCheck {
    static List<CharStream> sources(Path root, String id) throws Exception {
        List<CharStream> inputs = new ArrayList<>();
        try (var paths = Files.walk(root)) {
            for (Path path : paths.filter(p -> Files.isRegularFile(p, LinkOption.NOFOLLOW_LINKS) && p.toString().endsWith(".taxi")).sorted().toList()) {
                inputs.add(CharStreams.fromString(Files.readString(path), "[" + id + "]/" + root.relativize(path)));
            }
        }
        if (inputs.isEmpty()) throw new IllegalArgumentException("No Taxi sources in " + root);
        return inputs;
    }

    static TaxiDocument compile(String id, List<CharStream> inputs, List<TaxiDocument> imports) throws Exception {
        var task = new FutureTask<>(() -> new lang.taxi.Compiler(inputs, imports, new CompilerTokenCache(),
                new CompilerConfig(), ImportSymbolFilters.INSTANCE.getIncludeEverything()).compileWithMessages());
        Thread.ofPlatform().daemon().start(task);
        var result = task.get(120, TimeUnit.SECONDS);
        int errors = 0;
        for (var message : result.getFirst()) {
            if (message.getSeverity().toString().equalsIgnoreCase("ERROR")) {
                errors++;
                System.out.printf("%s:%d:%d %s%n", message.getSourceName(), message.getLine(),
                        message.getChar(), message.getDetailMessage());
            }
        }
        var doc = result.getSecond();
        System.out.printf("%s errors=%d types=%d services=%d queries=%d%n", id, errors,
                doc.getTypes().size(), doc.getServices().size(), doc.getQueries().size());
        if (errors != 0) System.exit(1);
        return doc;
    }

    public static void main(String[] args) throws Exception {
        var packages = Path.of(System.getProperty("taxi.packages", "/check/packages"));
        var documents = new HashMap<String, TaxiDocument>();
        for (String item : args) {
            if (item.equals("--workspace")) {
                compile("workspace", sources(packages, "workspace"), List.of());
                continue;
            }
            var fields = item.split(":", -1);
            var imports = new ArrayList<TaxiDocument>();
            if (!fields[2].isEmpty()) {
                for (String dep : fields[2].split(",")) imports.add(Objects.requireNonNull(documents.get(dep)));
            }
            var root = packages.resolve(fields[1]).resolve("src");
            documents.put(fields[0], compile(fields[0], sources(root, fields[0]), imports));
        }
    }
}
