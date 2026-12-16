import 'dart:async';
import 'dart:io';

import 'package:desktop_drop/desktop_drop.dart';
import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:path/path.dart' as p;
import 'package:shared_preferences/shared_preferences.dart';

import 'engine.dart';
import 'models.dart';

class HomePage extends StatefulWidget {
  const HomePage({super.key});

  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> {
  final _pathCtrl = TextEditingController();
  final List<VideoItem> _items = [];
  Engine? _engine;
  String? _engineError;
  String? _library; // null = automatique
  bool _dragging = false;
  bool _scanning = false;
  bool _repairing = false;
  bool _onlyDamaged = false;
  String? _banner;
  List<String> _sources = [];

  @override
  void initState() {
    super.initState();
    try {
      _engine = Engine.locate();
    } catch (e) {
      _engineError = e.toString();
    }
    SharedPreferences.getInstance().then((prefs) {
      setState(() => _library = prefs.getString('library'));
      final last = prefs.getString('lastSource');
      if (last != null && _pathCtrl.text.isEmpty) _pathCtrl.text = last;
    });
  }

  @override
  void dispose() {
    _engine?.cancel();
    _pathCtrl.dispose();
    super.dispose();
  }

  // ------------------------------------------------------------------ actions
  Future<void> _scan(List<String> paths) async {
    paths = paths.map((e) => e.trim().replaceAll('"', '')).where((e) => e.isNotEmpty).toList();
    if (paths.isEmpty || _engine == null || _repairing) return;
    final missing = paths.where((x) => !FileSystemEntity.isDirectorySync(x) && !File(x).existsSync());
    if (missing.isNotEmpty) {
      setState(() => _banner = 'Chemin introuvable : ${missing.first}');
      return;
    }
    _sources = paths;
    if (paths.length == 1) {
      _pathCtrl.text = paths.first;
      (await SharedPreferences.getInstance()).setString('lastSource', paths.first);
    } else {
      _pathCtrl.text = '${paths.length} éléments déposés';
    }
    setState(() {
      _scanning = true;
      _banner = null;
      _items.clear();
    });
    await for (final ev in _engine!.run(['scan', ...paths])) {
      if (ev['event'] == 'file') {
        _items.add(VideoItem(
          path: ev['path'] as String,
          size: (ev['size'] as num?)?.toInt() ?? 0,
          status: VideoItem.parseStatus(ev['status'] as String?),
          repairedExists: ev['repaired'] == true,
        ));
        setState(() {});
      } else if (ev['event'] == 'crash') {
        setState(() => _banner = ev['message'] as String?);
      }
    }
    setState(() {
      _scanning = false;
      if (_items.isEmpty && _banner == null) _banner = 'Aucune vidéo MP4 trouvée.';
    });
  }

  Future<void> _browse() async {
    final dir = (await FilePicker.pickDirectory(dialogTitle: 'Dossier contenant les vidéos'))?.toFilePath(windows: true);
    if (dir != null) _scan([dir]);
  }

  Future<void> _pickLibrary() async {
    final dir = (await FilePicker.pickDirectory(dialogTitle: 'Dossier des vidéos saines (modèles)'))
        ?.toFilePath(windows: true);
    if (dir == null) return;
    (await SharedPreferences.getInstance()).setString('library', dir);
    setState(() => _library = dir);
  }

  Future<void> _autoLibrary() async {
    (await SharedPreferences.getInstance()).remove('library');
    setState(() => _library = null);
  }

  List<VideoItem> get _damaged => _items.where((e) => e.status == FileStatus.damaged).toList();

  Future<void> _repair() async {
    final todo = _damaged.where((e) => !e.repairedExists).toList();
    if (todo.isEmpty || _engine == null) return;
    final byKey = {for (final it in todo) it.key: it};
    setState(() {
      _repairing = true;
      _banner = null;
      for (final it in todo) {
        it
          ..phase = Phase.queued
          ..message = null
          ..result = null;
      }
    });
    final args = ['repair'];
    if (_library != null) args.addAll(['--library', _library!]);
    args.addAll(todo.map((e) => e.path));
    await for (final ev in _engine!.run(args)) {
      final it = byKey[VideoItem.normalize((ev['path'] ?? '') as String)];
      switch (ev['event']) {
        case 'library_start':
          _banner = 'Recherche des modèles dans : ${(ev['dirs'] as List).join(', ')}';
        case 'library_progress':
          _banner = 'Indexation des modèles… ${ev['done']} / ${ev['total']}';
        case 'library_done':
          _banner = '${ev['templates']} vidéos saines disponibles comme modèles.';
        case 'start':
          it?.phase = Phase.running;
          it?.step = 'analyse';
          it?.percent = 0;
        case 'progress':
          it?.step = ev['step'] as String?;
          it?.percent = (ev['percent'] as num?)?.toDouble();
          it?.message = ev['message'] as String?;
        case 'result':
          if (it != null) {
            it.phase = ev['ok'] == true ? Phase.done : (ev['skipped'] == true ? Phase.skipped : Phase.failed);
            it.result = ev;
            it.message = ev['message'] as String?;
            if (ev['ok'] == true) it.repairedExists = true;
          }
        case 'crash':
          _banner = ev['message'] as String?;
        case 'done':
          _banner = '${ev['repaired']} fichier(s) réparé(s).';
      }
      setState(() {});
    }
    setState(() {
      _repairing = false;
      for (final it in todo) {
        if (it.phase == Phase.queued || it.phase == Phase.running) {
          it.phase = Phase.idle;
          it.message = 'Interrompu';
        }
      }
    });
  }

  void _stop() {
    _engine?.cancel();
    setState(() => _banner = 'Réparation arrêtée.');
  }

  void _openFolder(String file) {
    Process.run('explorer.exe', ['/select,', p.normalize(file)]);
  }

  // ----------------------------------------------------------------------- UI
  @override
  Widget build(BuildContext context) {
    final scheme = Theme.of(context).colorScheme;
    final damaged = _damaged;
    final pending = damaged.where((e) => !e.repairedExists).length;
    final shown = _onlyDamaged ? _items.where((e) => e.status != FileStatus.ok).toList() : _items;
    return Scaffold(
      body: DropTarget(
        onDragEntered: (_) => setState(() => _dragging = true),
        onDragExited: (_) => setState(() => _dragging = false),
        onDragDone: (d) {
          setState(() => _dragging = false);
          _scan(d.files.map((f) => f.path).toList());
        },
        child: Padding(
          padding: const EdgeInsets.fromLTRB(24, 20, 24, 16),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Row(children: [
                ClipRRect(
                  borderRadius: BorderRadius.circular(8),
                  child: Image.asset('assets/logo.png', width: 40, height: 40),
                ),
                const SizedBox(width: 12),
                Text('ReVideo', style: Theme.of(context).textTheme.headlineSmall),
                const SizedBox(width: 12),
                Text('répare les vidéos MP4 dont l\'en-tête est brouillé',
                    style: TextStyle(color: scheme.onSurfaceVariant)),
              ]),
              const SizedBox(height: 16),
              if (_engineError != null) _errorCard(_engineError!),
              _dropZone(scheme),
              const SizedBox(height: 10),
              _libraryRow(scheme),
              const SizedBox(height: 14),
              _toolbar(damaged.length, pending),
              if (_banner != null)
                Padding(
                  padding: const EdgeInsets.only(top: 8),
                  child: Text(_banner!, style: TextStyle(color: scheme.onSurfaceVariant)),
                ),
              const SizedBox(height: 8),
              Expanded(child: _list(shown, scheme)),
            ],
          ),
        ),
      ),
    );
  }

  Widget _errorCard(String msg) => Card(
        color: Theme.of(context).colorScheme.errorContainer,
        child: Padding(padding: const EdgeInsets.all(12), child: Text(msg)),
      );

  Widget _dropZone(ColorScheme scheme) {
    return AnimatedContainer(
      duration: const Duration(milliseconds: 150),
      padding: const EdgeInsets.all(16),
      decoration: BoxDecoration(
        color: _dragging ? scheme.primaryContainer : scheme.surfaceContainerLow,
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: _dragging ? scheme.primary : scheme.outlineVariant, width: _dragging ? 2 : 1),
      ),
      child: Column(children: [
        Row(children: [
          Icon(Icons.file_download_outlined, color: scheme.primary),
          const SizedBox(width: 8),
          Text('Glissez-déposez ici un dossier ou des vidéos, ou indiquez le chemin :',
              style: TextStyle(color: scheme.onSurfaceVariant)),
        ]),
        const SizedBox(height: 10),
        Row(children: [
          Expanded(
            child: TextField(
              controller: _pathCtrl,
              enabled: !_repairing,
              decoration: const InputDecoration(
                isDense: true,
                border: OutlineInputBorder(),
                hintText: r'C:\Users\...\Videos',
                prefixIcon: Icon(Icons.folder_open),
              ),
              onSubmitted: (v) => _scan([v]),
            ),
          ),
          const SizedBox(width: 8),
          OutlinedButton.icon(
            onPressed: _repairing ? null : _browse,
            icon: const Icon(Icons.search),
            label: const Text('Parcourir…'),
          ),
          const SizedBox(width: 8),
          FilledButton.tonalIcon(
            onPressed: _repairing || _scanning ? null : () => _scan(_sources.length > 1 && _pathCtrl.text.endsWith('déposés') ? _sources : [_pathCtrl.text]),
            icon: _scanning
                ? const SizedBox(width: 16, height: 16, child: CircularProgressIndicator(strokeWidth: 2))
                : const Icon(Icons.manage_search),
            label: const Text('Analyser'),
          ),
        ]),
      ]),
    );
  }

  Widget _libraryRow(ColorScheme scheme) {
    return Row(children: [
      Icon(Icons.video_library_outlined, size: 18, color: scheme.onSurfaceVariant),
      const SizedBox(width: 6),
      const Text('Modèles : '),
      Expanded(
        child: Text(
          _library ?? 'recherche automatique (vidéos saines du dossier parent)',
          overflow: TextOverflow.ellipsis,
          style: TextStyle(color: scheme.onSurfaceVariant),
        ),
      ),
      TextButton(onPressed: _repairing ? null : _pickLibrary, child: const Text('Choisir un dossier…')),
      if (_library != null) TextButton(onPressed: _repairing ? null : _autoLibrary, child: const Text('Automatique')),
    ]);
  }

  Widget _toolbar(int damaged, int pending) {
    final ok = _items.where((e) => e.status == FileStatus.ok).length;
    final empty = _items.where((e) => e.status == FileStatus.empty).length;
    return Row(children: [
      Text(_items.isEmpty
          ? 'Aucune vidéo analysée'
          : '${_items.length} vidéo(s) : $damaged abîmée(s), $ok saine(s)${empty > 0 ? ', $empty vide(s)' : ''}'),
      const SizedBox(width: 12),
      if (_items.isNotEmpty)
        FilterChip(
          label: const Text('Masquer les vidéos saines'),
          selected: _onlyDamaged,
          onSelected: (v) => setState(() => _onlyDamaged = v),
        ),
      const Spacer(),
      if (_repairing)
        FilledButton.icon(
          style: FilledButton.styleFrom(backgroundColor: Theme.of(context).colorScheme.error),
          onPressed: _stop,
          icon: const Icon(Icons.stop),
          label: const Text('Arrêter'),
        )
      else
        FilledButton.icon(
          onPressed: pending > 0 && _engine != null ? _repair : null,
          icon: const Icon(Icons.build),
          label: Text(pending > 0 ? 'Réparer $pending vidéo(s)' : 'Rien à réparer'),
        ),
    ]);
  }

  Widget _list(List<VideoItem> items, ColorScheme scheme) {
    if (items.isEmpty) {
      return Center(
        child: Text(
          _scanning ? 'Analyse en cours…' : 'Déposez un dossier pour commencer.',
          style: TextStyle(color: scheme.onSurfaceVariant),
        ),
      );
    }
    return Card(
      margin: EdgeInsets.zero,
      clipBehavior: Clip.antiAlias,
      child: ListView.separated(
        itemCount: items.length,
        separatorBuilder: (_, _) => const Divider(height: 1),
        itemBuilder: (_, i) => _tile(items[i], scheme),
      ),
    );
  }

  Widget _tile(VideoItem it, ColorScheme scheme) {
    final (IconData icon, Color color, String label) = switch (it.status) {
      FileStatus.ok => (Icons.check_circle_outline, Colors.green, 'Saine'),
      FileStatus.damaged => (Icons.broken_image_outlined, Colors.orange, 'Abîmée'),
      FileStatus.empty => (Icons.block, scheme.outline, 'Vide (0 octet)'),
      FileStatus.error => (Icons.error_outline, scheme.error, 'Illisible'),
    };
    Widget? sub;
    Widget? trailing;
    final r = it.result;
    switch (it.phase) {
      case Phase.queued:
        sub = const Text('En attente…');
      case Phase.running:
        sub = Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Text('${stepLabels[it.step] ?? it.step ?? ''}${it.message != null ? ' — ${it.message}' : ''}'),
          const SizedBox(height: 4),
          LinearProgressIndicator(value: it.percent == null ? null : it.percent! / 100),
        ]);
      case Phase.done:
        final warn = (r?['warnings'] as List?)?.cast<String>() ?? const [];
        sub = Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Text(
            'Réparée — ${r?['width']}×${r?['height']}, ${formatDuration(r?['duration'] ?? 0)}, '
            '${(r?['integrity'] as num?)?.toStringAsFixed(1).replaceAll('.', ',')} % d\'images intactes'
            '${r?['truncated'] == true ? ' · téléchargement incomplet : ${r?['usable_percent']} % de l\'épisode récupérable' : ''}',
            style: const TextStyle(color: Colors.green),
          ),
          Text('→ ${p.basename(r?['output'] ?? '')}', style: TextStyle(color: scheme.onSurfaceVariant, fontSize: 12)),
          for (final w in warn) Text('⚠ $w', style: const TextStyle(color: Colors.orange, fontSize: 12)),
        ]);
        trailing = IconButton(
          tooltip: 'Afficher dans l\'explorateur',
          icon: const Icon(Icons.folder_open),
          onPressed: () => _openFolder(r?['output'] as String),
        );
      case Phase.failed:
        sub = Text('Échec : ${it.message ?? 'erreur inconnue'}', style: TextStyle(color: scheme.error));
      case Phase.skipped:
        sub = Text(it.message ?? '');
      case Phase.idle:
        sub = Text([
          formatSize(it.size),
          label,
          if (it.status == FileStatus.damaged && it.repairedExists) 'déjà réparée',
          if (it.message != null) it.message!,
        ].join(' · '));
    }
    return ListTile(
      leading: Icon(icon, color: color),
      title: Text(it.name, overflow: TextOverflow.ellipsis),
      subtitle: sub,
      trailing: trailing,
      dense: true,
    );
  }
}
