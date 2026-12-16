import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:path/path.dart' as p;

/// Lance le moteur Python (reparvideo-engine) et relaie ses événements JSON.
class Engine {
  Engine._(this.executable, this.prefixArgs);

  final String executable;
  final List<String> prefixArgs;
  Process? _process;

  /// Moteur livré à côté de l'application, sinon moteur de développement
  /// (engine/.venv) trouvé en remontant l'arborescence.
  static Engine locate() {
    final exeDir = p.dirname(Platform.resolvedExecutable);
    final bundled = p.join(exeDir, 'engine', 'reparvideo-engine.exe');
    if (File(bundled).existsSync()) return Engine._(bundled, const []);

    var dir = Directory(exeDir);
    for (var i = 0; i < 10; i++) {
      final py = p.join(dir.path, 'engine', '.venv', 'Scripts', 'python.exe');
      final script = p.join(dir.path, 'engine', 'reparvideo_engine.py');
      if (File(py).existsSync() && File(script).existsSync()) {
        return Engine._(py, [script]);
      }
      final parent = dir.parent;
      if (parent.path == dir.path) break;
      dir = parent;
    }
    throw const EngineMissing();
  }

  bool get running => _process != null;

  /// Exécute une commande et renvoie le flux d'événements.
  Stream<Map<String, dynamic>> run(List<String> args) {
    final controller = StreamController<Map<String, dynamic>>();
    () async {
      final stderrBuf = StringBuffer();
      try {
        final proc = await Process.start(
          executable,
          [...prefixArgs, ...args],
          environment: const {'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'},
        );
        _process = proc;
        final errDone = proc.stderr
            .transform(utf8.decoder)
            .listen(stderrBuf.write)
            .asFuture<void>();
        await for (final line in proc.stdout
            .transform(utf8.decoder)
            .transform(const LineSplitter())) {
          final t = line.trim();
          if (!t.startsWith('{')) continue;
          try {
            controller.add(jsonDecode(t) as Map<String, dynamic>);
          } on FormatException {
            // ligne incomplète : ignorée
          }
        }
        await errDone;
        final code = await proc.exitCode;
        if (code != 0 && _process != null) {
          controller.add({
            'event': 'crash',
            'message': stderrBuf.isEmpty
                ? 'Le moteur s\'est arrêté (code $code).'
                : stderrBuf.toString().trim().split('\n').last,
          });
        }
      } catch (e) {
        controller.add({'event': 'crash', 'message': 'Moteur introuvable ou bloqué : $e'});
      } finally {
        _process = null;
        await controller.close();
      }
    }();
    return controller.stream;
  }

  void cancel() {
    final proc = _process;
    _process = null;
    proc?.kill();
  }
}

class EngineMissing implements Exception {
  const EngineMissing();
  @override
  String toString() => 'Moteur de réparation introuvable (dossier "engine" manquant).';
}
