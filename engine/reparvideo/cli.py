"""Interface en ligne de commande du moteur. Sortie : une ligne JSON par événement.

  reparvideo-engine scan CHEMIN...
  reparvideo-engine repair [--library DOSSIER]... [--force] FICHIER...
"""
import argparse
import json
import os
import sys
import time
import traceback

from . import __version__
from .damaged import RepairError, file_kind
from .library import Library
from .repair import Repairer, output_path_for

VIDEO_EXT = ('.mp4', '.m4v', '.mov')


def emit(**event):
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + '\n')
    sys.stdout.flush()


def list_files(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            for root, _, names in os.walk(p):
                for n in sorted(names):
                    if n.lower().endswith(VIDEO_EXT) and not n.endswith('.part'):
                        out.append(os.path.join(root, n))
        elif os.path.isfile(p):
            out.append(p)
    return out


def is_repaired_output(path):
    return os.path.splitext(path)[0].lower().endswith('_repare')


def cmd_scan(args):
    for f in list_files(args.paths):
        if is_repaired_output(f):
            continue
        try:
            kind = file_kind(f)
        except OSError as e:
            emit(event='file', path=f, status='error', message=str(e))
            continue
        emit(event='file', path=f, name=os.path.basename(f), size=os.path.getsize(f), status=kind,
             repaired=os.path.exists(output_path_for(f)))
    emit(event='done')


def default_cache():
    base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
    return os.path.join(base, 'ReparVideo', 'library.json')


def cmd_repair(args):
    files = [f for f in list_files(args.paths) if not is_repaired_output(f)]
    libdirs = list(args.library or [])
    if not libdirs:
        # par défaut : le dossier parent de chaque fichier (les autres séries servent de modèles)
        for f in files:
            parent = os.path.dirname(os.path.dirname(os.path.abspath(f)))
            if parent not in libdirs:
                libdirs.append(parent)
    emit(event='library_start', dirs=libdirs)
    lib = Library(libdirs, args.cache or default_cache(),
                  progress=lambda i, n: emit(event='library_progress', done=i, total=n) if i % 20 == 0 else None)
    emit(event='library_done', templates=len(lib.entries))
    ok = 0
    for f in files:
        kind = file_kind(f)
        if kind != 'damaged':
            emit(event='result', path=f, ok=False, skipped=True,
                 message='Fichier vide : rien à récupérer.' if kind == 'empty' else 'Fichier sain : rien à réparer.')
            continue
        emit(event='start', path=f)
        t0 = time.time()

        def progress(step, pct=None, msg=None, f=f):
            emit(event='progress', path=f, step=step, percent=pct, message=msg)
        try:
            res = Repairer(f, lib, progress).run(force=args.force)
            ok += 1
            emit(event='result', path=f, ok=True, seconds=round(time.time() - t0, 1), **res)
        except RepairError as e:
            emit(event='result', path=f, ok=False, message=str(e))
        except Exception as e:  # erreur inattendue : on continue avec les autres fichiers
            emit(event='result', path=f, ok=False, message=f'Erreur inattendue : {e}',
                 detail=traceback.format_exc(limit=5))
    emit(event='done', repaired=ok)


def main(argv=None):
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser(prog='reparvideo-engine')
    ap.add_argument('--version', action='version', version=__version__)
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('scan')
    s.add_argument('paths', nargs='+')
    r = sub.add_parser('repair')
    r.add_argument('paths', nargs='+')
    r.add_argument('--library', action='append')
    r.add_argument('--cache')
    r.add_argument('--force', action='store_true')
    args = ap.parse_args(argv)
    {'scan': cmd_scan, 'repair': cmd_repair}[args.cmd](args)


if __name__ == '__main__':
    main()
