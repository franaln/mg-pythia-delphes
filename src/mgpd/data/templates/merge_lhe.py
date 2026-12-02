"""Merge the unweighted LHE files of the parallel gridruns of one gridpack job.

Usage: python3 merge_lhe.py OUTPUT.lhe.gz NEVENTS MERGE_PL INPUT.lhe.gz [INPUT.lhe.gz ...]

The inputs come from the same gridpack with different seeds. Each gridrun
reports its own cross-section estimate from its events, so the files are
combined by MadGraph's merge.pl (MERGE_PL, shipped in the gridpack; also used
by mgpd merge): cross section averaged with event-count weights, uncertainties
combined, every event given the new unit weight (keeping its sign), header of
the first input (whose seed is the job seed). That is only the right
normalization for event_norm 'average', the MadGraph default, so other
conventions are rejected before merging. The output is checked (complete file,
exactly NEVENTS events) and published atomically. Runs inside the image
(Python 3 standard library and perl).
"""
import gzip
import os
import re
import subprocess
import sys

EVENT_NORM = re.compile(r'^\s*(\S+)\s*=\s*event_norm\b')
EVENT_START = re.compile(r'^\s*<event(\s[^>]*)?>\s*$')


class MergeError(Exception):
    pass


def event_norms(path):
    """event_norm values in the header, read up to the <init> block."""
    norms = set()
    with gzip.open(path, 'rt', encoding='utf-8', errors='surrogateescape') as source:
        for line in source:
            match = EVENT_NORM.match(line)
            if match:
                norms.add(match.group(1).lower())
            if re.match(r'^\s*<init(\s[^>]*)?>', line) or EVENT_START.match(line):
                return norms
    raise MergeError('%s: no <init> block' % path)


def check_merged(path, nevents):
    """The merged file must be complete and hold exactly nevents events."""
    opened = closed = 0
    init = end = False
    with gzip.open(path, 'rt', encoding='utf-8', errors='surrogateescape') as source:
        for line in source:
            stripped = line.strip()
            if EVENT_START.match(line):
                opened += 1
            elif stripped == '</event>':
                closed += 1
            elif stripped == '</init>':
                init = True
            elif stripped == '</LesHouchesEvents>':
                end = True
    if not init or not end or opened != closed:
        raise MergeError('merge.pl wrote an incomplete LHE file')
    if opened != nevents:
        raise MergeError('merged %d events, expected %d' % (opened, nevents))


def merge(output, nevents, merge_pl, inputs):
    if len(inputs) < 2:
        raise MergeError('at least two input files are needed')
    for path in inputs:
        norms = event_norms(path)
        if norms != {'average'}:
            raise MergeError("%s: event_norm must be 'average' to merge gridruns, found %s"
                             % (path, ', '.join(sorted(norms)) or 'none'))
    pending, banner = output + '.pending.lhe.gz', output + '.banner.txt'
    try:
        result = subprocess.run(['perl', merge_pl] + list(inputs) + [pending, banner],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        print(result.stdout, end='')
        if result.returncode != 0:
            raise MergeError('merge.pl failed with exit status %d' % result.returncode)
        check_merged(pending, nevents)
        os.replace(pending, output)
    finally:
        for path in (pending, banner):
            if os.path.exists(path):
                os.remove(path)


def main(argv):
    if len(argv) < 5 or not re.fullmatch(r'[1-9][0-9]*', argv[2]):
        print('usage: merge_lhe.py OUTPUT.lhe.gz NEVENTS MERGE_PL INPUT.lhe.gz [INPUT.lhe.gz ...]',
              file=sys.stderr)
        return 2
    try:
        merge(argv[1], int(argv[2]), argv[3], argv[4:])
    except (MergeError, OSError, EOFError) as exc:  # gzip.BadGzipFile is an OSError
        print('ERROR: could not merge gridrun LHE files: %s' % exc, file=sys.stderr)
        return 1
    print('Merged %s events from %d gridruns into %s' % (argv[2], len(argv) - 4, argv[1]))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
