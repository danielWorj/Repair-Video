import 'package:path/path.dart' as p;

enum FileStatus { ok, damaged, empty, error }

enum Phase { idle, queued, running, done, failed, skipped }

class VideoItem {
  VideoItem({required this.path, required this.size, required this.status, this.repairedExists = false});

  final String path;
  final int size;
  final FileStatus status;
  bool repairedExists;

  Phase phase = Phase.idle;
  String? step;
  double? percent;
  String? message;
  Map<String, dynamic>? result;

  String get name => p.basename(path);
  String get key => normalize(path);

  static String normalize(String path) => p.normalize(path).toLowerCase();

  static FileStatus parseStatus(String? s) => switch (s) {
        'ok' => FileStatus.ok,
        'damaged' => FileStatus.damaged,
        'empty' => FileStatus.empty,
        _ => FileStatus.error,
      };
}

const stepLabels = {
  'analyse': 'Analyse du fichier',
  'index': "Reconstruction de l'index",
  'modele': 'Choix du modèle',
  'resolution': 'Recherche de la résolution',
  'images_cles': 'Repérage des images clés',
  'ecriture': 'Écriture du fichier réparé',
  'verification': 'Vérification',
};

String formatSize(int bytes) {
  if (bytes <= 0) return '0 o';
  const units = ['o', 'Ko', 'Mo', 'Go'];
  var v = bytes.toDouble();
  var i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return '${v.toStringAsFixed(i == 0 ? 0 : 1).replaceAll('.', ',')} ${units[i]}';
}

String formatDuration(num seconds) {
  final s = seconds.round();
  final h = s ~/ 3600, m = (s % 3600) ~/ 60;
  return h > 0 ? '$h h ${m.toString().padLeft(2, '0')}' : '$m min';
}
