#!/usr/bin/env python3
"""Capture an explicit source lock, or fetch one archive against that lock."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile
from urllib.request import urlopen

TOOLS = {
    '3.3.2': {
        'root_v6.24.02.Linux-ubuntu20-x86_64-gcc9.3.tar.gz': 'https://root.cern/download/root_v6.24.02.Linux-ubuntu20-x86_64-gcc9.3.tar.gz',
        'MG5_aMC_v3.3.2.tar.gz': 'https://launchpad.net/mg5amcnlo/3.0/3.3.x/+download/MG5_aMC_v3.3.2.tar.gz',
        'HepMC-HEPMC_02_06_09.tar.gz': 'https://gitlab.cern.ch/hepmc/HepMC/-/archive/HEPMC_02_06_09/HepMC-HEPMC_02_06_09.tar.gz',
        'fastjet-3.3.4.tar.gz': 'https://fastjet.fr/repo/fastjet-3.3.4.tar.gz',
        'LHAPDF-6.3.0.tar.gz': 'https://lhapdf.hepforge.org/downloads/?f=LHAPDF-6.3.0.tar.gz',
        'pythia8306.tgz': 'https://gitlab.com/Pythia8/releases/-/archive/pythia8306/releases-pythia8306.tar.gz',
        'Delphes-3.5.0.tar.gz': 'https://github.com/delphes/delphes/archive/refs/tags/3.5.0.tar.gz',
        'MG5aMC_PY8_interface_V1.3.tar.gz': 'https://madgraph.mi.infn.it/Downloads/MG5aMC_PY8_interface/MG5aMC_PY8_interface_V1.3.tar.gz',
    },

    '3.5.6': {
        'root_v6.30.06.Linux-ubuntu20.04-x86_64-gcc9.4.tar.gz':'https://root.cern/download/root_v6.30.06.Linux-ubuntu20.04-x86_64-gcc9.4.tar.gz',
        'MG5_aMC_v3.5.6.tar.gz': 'https://launchpad.net/mg5amcnlo/3.0/3.5.x/+download/MG5_aMC_v3.5.6.tar.gz',
        'HepMC-HEPMC_02_06_09.tar.gz': 'https://gitlab.cern.ch/hepmc/HepMC/-/archive/HEPMC_02_06_09/HepMC-HEPMC_02_06_09.tar.gz',
        'fastjet-3.4.2.tar.gz': 'https://fastjet.fr/repo/fastjet-3.4.2.tar.gz',
        'LHAPDF-6.5.1.tar.gz': 'https://lhapdf.hepforge.org/downloads/?f=LHAPDF-6.5.1.tar.gz',
        'pythia8306.tgz': 'https://gitlab.com/Pythia8/releases/-/archive/pythia8306/releases-pythia8306.tar.gz',
        'Delphes-3.5.0.tar.gz': 'https://github.com/delphes/delphes/archive/refs/tags/3.5.0.tar.gz',
        'MG5aMC_PY8_interface_V1.3.tar.gz': 'https://madgraph.mi.infn.it/Downloads/MG5aMC_PY8_interface/MG5aMC_PY8_interface_V1.3.tar.gz',
        'TAUOLA.1.1.9-LHC.tar.gz': 'https://tauolapp.web.cern.ch/resources/TAUOLA.1.1.9/TAUOLA.1.1.9-LHC.tar.gz',
    },

    # Ubuntu 22.04 for its Python 3.10, which needs LHAPDF 6.5.5; other tools as in 3.5.6.
    '3.8.1': {
        'root_v6.30.06.Linux-ubuntu22.04-x86_64-gcc11.4.tar.gz': 'https://root.cern/download/root_v6.30.06.Linux-ubuntu22.04-x86_64-gcc11.4.tar.gz',
        'MG5_aMC_v3.8.1.tar.gz': 'https://launchpad.net/mg5amcnlo/3.0/3.8.x/+download/MG5_aMC_v3.8.1.tar.gz',
        'HepMC-HEPMC_02_06_09.tar.gz': 'https://gitlab.cern.ch/hepmc/HepMC/-/archive/HEPMC_02_06_09/HepMC-HEPMC_02_06_09.tar.gz',
        'fastjet-3.4.2.tar.gz': 'https://fastjet.fr/repo/fastjet-3.4.2.tar.gz',
        # CERN mirror: lhapdf.hepforge.org answers scripts with an anti-bot page.
        'LHAPDF-6.5.5.tar.gz': 'https://lcgpackages.web.cern.ch/tarFiles/sources/MCGeneratorsTarFiles/LHAPDF-6.5.5.tar.gz',
        'pythia8306.tgz': 'https://gitlab.com/Pythia8/releases/-/archive/pythia8306/releases-pythia8306.tar.gz',
        'Delphes-3.5.0.tar.gz': 'https://github.com/delphes/delphes/archive/refs/tags/3.5.0.tar.gz',
        'MG5aMC_PY8_interface_V1.3.tar.gz': 'https://madgraph.mi.infn.it/Downloads/MG5aMC_PY8_interface/MG5aMC_PY8_interface_V1.3.tar.gz',
        'TAUOLA.1.1.9-LHC.tar.gz': 'https://tauolapp.web.cern.ch/resources/TAUOLA.1.1.9/TAUOLA.1.1.9-LHC.tar.gz',
    },

    # Same tools as 3.8.1. MadGraph from its release tag: no Launchpad package yet.
    '3.5.18': {
        'root_v6.30.06.Linux-ubuntu22.04-x86_64-gcc11.4.tar.gz': 'https://root.cern/download/root_v6.30.06.Linux-ubuntu22.04-x86_64-gcc11.4.tar.gz',
        'MG5_aMC_v3.5.18.tar.gz': 'https://github.com/mg5amcnlo/mg5amcnlo/archive/refs/tags/v3.5.18.tar.gz',
        'HepMC-HEPMC_02_06_09.tar.gz': 'https://gitlab.cern.ch/hepmc/HepMC/-/archive/HEPMC_02_06_09/HepMC-HEPMC_02_06_09.tar.gz',
        'fastjet-3.4.2.tar.gz': 'https://fastjet.fr/repo/fastjet-3.4.2.tar.gz',
        # CERN mirror: lhapdf.hepforge.org answers scripts with an anti-bot page.
        'LHAPDF-6.5.5.tar.gz': 'https://lcgpackages.web.cern.ch/tarFiles/sources/MCGeneratorsTarFiles/LHAPDF-6.5.5.tar.gz',
        'pythia8306.tgz': 'https://gitlab.com/Pythia8/releases/-/archive/pythia8306/releases-pythia8306.tar.gz',
        'Delphes-3.5.0.tar.gz': 'https://github.com/delphes/delphes/archive/refs/tags/3.5.0.tar.gz',
        'MG5aMC_PY8_interface_V1.3.tar.gz': 'https://madgraph.mi.infn.it/Downloads/MG5aMC_PY8_interface/MG5aMC_PY8_interface_V1.3.tar.gz',
        'TAUOLA.1.1.9-LHC.tar.gz': 'https://tauolapp.web.cern.ch/resources/TAUOLA.1.1.9/TAUOLA.1.1.9-LHC.tar.gz',
    },
}

PDFS = [
    'NNPDF23_nlo_as_0119',
    'NNPDF23_lo_as_0130_qed',
    'NNPDF30_nlo_as_0118',
    'NNPDF30_nlo_as_0118_hessian',
    'PDF4LHC15_nnlo_mc',
    'PDF4LHC21_mc',
]


def catalog(version):

    if version not in TOOLS:
        raise ValueError('Unsupported MadGraph version')

    files = TOOLS[version].copy()

    files.update({name + '.tar.gz': f'https://lhapdfsets.web.cern.ch/lhapdfsets/current/{name}.tar.gz' for name in PDFS })

    return files


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


def download(url, output, expected=None):
    if not url.startswith('https://'):
        raise ValueError('Source downloads require HTTPS')
    if output.exists():
        if expected is None or digest(output) == expected:
            with tarfile.open(output):
                pass
            return digest(output)
        raise ValueError(f'Cached source checksum mismatch: {output}')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix='.source-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            with urlopen(url, timeout=120) as response:
                if not response.geturl().startswith('https://'):
                    raise ValueError('Source redirected to an insecure URL')
                for chunk in iter(lambda: response.read(1024 * 1024), b''):
                    stream.write(chunk)
            stream.close()
            checksum = digest(temporary)
            if expected is not None and checksum != expected:
                raise ValueError(f'Source checksum mismatch: {url}')
            with tarfile.open(temporary):
                pass  # Reject HTML/error pages before any extraction.
            temporary.replace(output)
            return checksum
        finally:
            temporary.unlink(missing_ok=True)


def lock_entries(lock_path):
    lock = json.loads(lock_path.read_text())
    if not isinstance(lock, dict) or lock.get('schema_version') != 1 or not isinstance(lock.get('files'), dict):
        raise ValueError(f'Unsupported source lock: {lock_path}')
    return lock['files']


def checked_entry(entries, filename, url):
    if filename not in entries:
        raise ValueError(f'Source lock is missing entry: {filename}')
    entry = entries[filename]
    if not isinstance(entry, dict):
        raise ValueError(f'Invalid source lock entry: {filename}; expected url and sha256')
    if entry.get('url') != url:
        raise ValueError(f'Source lock URL mismatch for {filename}: requested {url!r}; lock contains {entry.get("url")!r}')
    checksum = entry.get('sha256')
    if not isinstance(checksum, str) or not re.fullmatch('[a-f0-9]{64}', checksum):
        raise ValueError(f'Invalid SHA256 in source lock for {filename}; expected 64 lowercase hexadecimal characters')
    return checksum


def check_lock(lock_path, versions, cache_dir=None):
    entries = lock_entries(lock_path)
    for version in versions:
        for filename, url in catalog(version).items():
            checksum = checked_entry(entries, filename, url)
            if cache_dir is not None:
                cached = cache_dir / filename
                if not cached.is_file():
                    raise FileNotFoundError(f'Source cache is missing {cached}; populate it before building')
                if digest(cached) != checksum:
                    raise ValueError(f'Cached source checksum mismatch: {cached}')


def fetch(lock_path, filename, url, output, cache_dir=None, offline=False):
    if Path(filename).name != filename or filename in ('.', '..'):
        raise ValueError('Source filename must be a basename')
    checksum = checked_entry(lock_entries(lock_path), filename, url)
    cached = cache_dir / filename if cache_dir is not None else None
    if cached is not None and cached.is_file():
        if digest(cached) != checksum:
            raise ValueError(f'Cached source checksum mismatch: {cached}')
        with tarfile.open(cached):
            pass
        if cached.resolve() == output.resolve():
            return checksum
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=output.parent, prefix='.source-', delete=False) as stream:
            temporary = Path(stream.name)
            try:
                with cached.open('rb') as source:
                    shutil.copyfileobj(source, stream)
                stream.close()
                if digest(temporary) != checksum:
                    raise ValueError(f'Source cache changed while copying: {cached}')
                temporary.replace(output)
            finally:
                temporary.unlink(missing_ok=True)
        return checksum
    if offline:
        raise FileNotFoundError(f'Source cache is missing {filename}; downloads are disabled during the image build')
    return download(url, output, checksum)


def main(argv=None):

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)

    lock = commands.add_parser('lock', help='Capture hashes from HTTPS sources/cache; review before trusting')
    lock.add_argument('--version', choices=tuple(TOOLS), action='append', required=True)
    lock.add_argument('--output', type=Path, required=True)
    lock.add_argument('--cache', type=Path, required=True)

    checker = commands.add_parser('check', help='Validate the complete lock offline before building')
    checker.add_argument('--version', choices=tuple(TOOLS), action='append', required=True)
    checker.add_argument('--lock', type=Path, required=True)
    checker.add_argument('--cache', type=Path, help='Also verify local cached archives')

    cacher = commands.add_parser('cache', help='Populate host cache from an existing reviewed lock')
    cacher.add_argument('--version', choices=tuple(TOOLS), action='append', required=True)
    cacher.add_argument('--lock', type=Path, required=True)
    cacher.add_argument('--cache', type=Path, required=True)

    fetcher = commands.add_parser('fetch')
    fetcher.add_argument('--lock', type=Path, required=True)
    fetcher.add_argument('--file', required=True)
    fetcher.add_argument('--url', required=True)
    fetcher.add_argument('--output', type=Path, required=True)
    fetcher.add_argument('--cache-dir', type=Path)
    fetcher.add_argument('--offline', action='store_true', help='Refuse downloads if the cached archive is absent')

    args = parser.parse_args(argv)

    try:
        if args.command == 'check':
            check_lock(args.lock, args.version, args.cache)
            print('Source lock matches the requested versions')
        elif args.command == 'cache':
            check_lock(args.lock, args.version)
            entries = lock_entries(args.lock)
            for version in args.version:
                for filename, url in catalog(version).items():
                    print(f'Caching {filename}', flush=True)
                    download(url, args.cache / filename, checked_entry(entries, filename, url))
        elif args.command == 'fetch':
            fetch(args.lock, args.file, args.url, args.output, args.cache_dir, args.offline)
        else:
            if args.output.exists():
                raise FileExistsError('Source lock already exists; use a new output to review an update')
            files = {}
            for version in args.version:
                files.update(catalog(version))
            entries = {}
            for filename, url in files.items():
                print(f'Capturing {filename}', flush=True)
                entries[filename] = {'url': url, 'sha256': download(url, args.cache / filename)}
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open('x') as stream:
                json.dump({'schema_version': 1, 'files': entries}, stream, indent=2)
                stream.write('\n')
    except (OSError, ValueError, KeyError, tarfile.TarError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 1

    return 0


if __name__ == '__main__':
    sys.exit(main())
