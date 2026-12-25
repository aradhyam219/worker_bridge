import argparse
import sys


def select(lines, needle, ignore_case=False, invert_match=False):
    return [line for line in lines if needle in line]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('needle')
    parser.add_argument('--ignore-case', action='store_true')
    parser.add_argument('--invert-match', action='store_true')
    args = parser.parse_args()
    sys.stdout.writelines(select(sys.stdin, args.needle, args.ignore_case, args.invert_match))


if __name__ == '__main__':
    main()
